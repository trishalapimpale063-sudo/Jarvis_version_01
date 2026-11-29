"""
integrations/mcp_client.py — Model Context Protocol client: let MCP servers offer tools to JARVIS.

An MCP server is a program (local, over STDIO) or a web endpoint (Streamable HTTP) that lists tools and runs them.
It is NOT an API key and NOT trusted by default:
    * a newly added server is NEEDS_APPROVAL: it is not even started until the user approves it in Settings → Integrations;
    * its tools are offered to the models only after it is approved AND connected (initialize + tools/list succeeded);
    * every call to a tool the server does not mark read-only (annotations.readOnlyHint) waits for an on-screen yes,
      unless the user listed that tool under "auto_approve";
    * arguments are checked against the tool's own input schema before the call; results are size-limited; calls time out.

Protocol: JSON-RPC 2.0, protocol version 2025-06-18 — initialize → notifications/initialized → tools/list (paged) →
tools/call. STDIO: one JSON message per line on the child's stdin/stdout. HTTP: POST to the endpoint, reply as JSON or
as an SSE stream; the Mcp-Session-Id header is kept for the session.
"""
from __future__ import annotations

import itertools
import json
import os
import queue
import re
import shlex
import subprocess
import threading
import time
from typing import Optional

import requests

from integrations.base_connector import NEEDS_APPROVAL, BaseConnector, ToolSpec

PROTOCOL_VERSION = "2025-06-18"
CALL_TIMEOUT = 60.0
MAX_RESULT_CHARS = 12000
_TYPES = {"object": "OBJECT", "string": "STRING", "integer": "INTEGER", "number": "NUMBER", "boolean": "BOOLEAN", "array": "ARRAY"}


class MCPError(Exception):
    pass


# ── transports ───────────────────────────────────────────────────────────────────────────────────────────────────
class StdioTransport:
    def __init__(self, command: str, args: list[str] | None = None, env: dict | None = None, cwd: str | None = None):
        self.command, self.args, self.env, self.cwd = command, list(args or []), dict(env or {}), cwd
        self.proc: Optional[subprocess.Popen] = None
        self._pending: dict = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        full_env = {**os.environ, **self.env}
        self.proc = subprocess.Popen([self.command, *self.args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, cwd=self.cwd or None, env=full_env,
                                     creationflags=0x08000000 if os.name == "nt" else 0)
        threading.Thread(target=self._read, daemon=True, name="mcp-stdio").start()

    def _read(self) -> None:
        try:
            for raw in self.proc.stdout:
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(msg, dict) and "id" in msg and ("result" in msg or "error" in msg):
                    with self._lock:
                        q = self._pending.pop(msg["id"], None)
                    if q:
                        q.put(msg)
        except Exception:
            pass
        with self._lock:
            for q in self._pending.values():
                q.put({"error": {"message": "the server process ended"}})
            self._pending.clear()

    def _write(self, obj: dict) -> None:
        if not self.proc or self.proc.poll() is not None:
            raise MCPError("the server process is not running")
        self.proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def request(self, mid: int, method: str, params: dict | None, timeout: float) -> dict:
        q: queue.Queue = queue.Queue()
        with self._lock:
            self._pending[mid] = q
        self._write({"jsonrpc": "2.0", "id": mid, "method": method, **({"params": params} if params is not None else {})})
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(mid, None)
            raise MCPError(f"{method} did not answer within {timeout:.0f} s")

    def notify(self, method: str, params: dict | None = None) -> None:
        self._write({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})})

    def close(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.close()
            p.wait(2.0)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass


class HttpTransport:
    def __init__(self, url: str, headers: dict | None = None):
        if not re.match(r"^https?://", url or ""):
            raise MCPError("the server URL must start with http:// or https://")
        if url.startswith("http://") and not re.match(r"^http://(?:127\.0\.0\.1|localhost|\[::1\])[:/]", url):
            raise MCPError("plain http:// is only allowed for servers on this PC; use https:// for remote servers")
        self.url, self.headers, self.session_id = url, dict(headers or {}), ""

    def start(self) -> None:
        pass

    def _post(self, obj: dict, timeout: float):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "MCP-Protocol-Version": PROTOCOL_VERSION, **self.headers}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        r = requests.post(self.url, json=obj, headers=h, timeout=(8, timeout), stream=True)
        sid = r.headers.get("Mcp-Session-Id") or r.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        return r

    def request(self, mid: int, method: str, params: dict | None, timeout: float) -> dict:
        try:
            r = self._post({"jsonrpc": "2.0", "id": mid, "method": method, **({"params": params} if params is not None else {})}, timeout)
        except requests.RequestException as e:
            raise MCPError(f"could not reach the server ({type(e).__name__})") from e
        if r.status_code in (401, 403):
            raise MCPError(f"the server refused the credentials ({r.status_code})")
        if r.status_code >= 400:
            raise MCPError(f"the server answered {r.status_code}")
        ctype = r.headers.get("Content-Type", "")
        if "text/event-stream" in ctype:
            data: list[str] = []
            for line in r.iter_lines(decode_unicode=True):
                if line is None:
                    continue
                if line.startswith("data:"):
                    data.append(line[5:].strip())
                elif line == "" and data:
                    try:
                        msg = json.loads("\n".join(data))
                    except ValueError:
                        msg = None
                    data = []
                    if isinstance(msg, dict) and msg.get("id") == mid:
                        return msg
            raise MCPError(f"{method}: the event stream ended without an answer")
        try:
            return r.json()
        except ValueError as e:
            raise MCPError(f"{method}: the server's answer was not JSON") from e

    def notify(self, method: str, params: dict | None = None) -> None:
        try:
            self._post({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}, 15)
        except requests.RequestException:
            pass

    def close(self) -> None:
        if self.session_id:
            try:
                requests.delete(self.url, headers={"Mcp-Session-Id": self.session_id, **self.headers}, timeout=(5, 5))
            except requests.RequestException:
                pass
        self.session_id = ""


# ── client ───────────────────────────────────────────────────────────────────────────────────────────────────
class MCPClient:
    def __init__(self, transport):
        self.t = transport
        self._ids = itertools.count(1)
        self.server_info: dict = {}
        self.tools: list[dict] = []
        self.connected = False

    def _call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        msg = self.t.request(next(self._ids), method, params, timeout)
        if "error" in msg:
            err = msg["error"] or {}
            raise MCPError(f"{method}: {err.get('message', 'error')}")
        return msg.get("result") or {}

    def connect(self, timeout: float = 30.0) -> dict:
        self.t.start()
        res = self._call("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                        "clientInfo": {"name": "JARVIS", "version": "1.0"}}, timeout)
        self.server_info = res.get("serverInfo") or {}
        self.t.notify("notifications/initialized")
        self.tools = self.list_tools()
        self.connected = True
        return res

    def list_tools(self) -> list[dict]:
        tools, cursor = [], None
        for _ in range(20):
            res = self._call("tools/list", {"cursor": cursor} if cursor else {})
            tools += [t for t in res.get("tools") or [] if isinstance(t, dict) and t.get("name")]
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, args: dict, timeout: float = CALL_TIMEOUT) -> str:
        res = self._call("tools/call", {"name": name, "arguments": args}, timeout)
        parts = []
        for c in res.get("content") or []:
            if c.get("type") == "text":
                parts.append(str(c.get("text", "")))
            elif c.get("type") in ("image", "audio"):
                parts.append(f"[{c['type']} returned, {len(str(c.get('data', '')))} bytes base64]")
            elif c.get("type") == "resource":
                parts.append(str((c.get("resource") or {}).get("text", "[resource]")))
        if res.get("structuredContent") is not None and not parts:
            parts.append(json.dumps(res["structuredContent"], ensure_ascii=False))
        text = "\n".join(parts).strip() or "(no output)"
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f"\n…(cut: {len(text) - MAX_RESULT_CHARS} more characters)"
        return ("The MCP tool reported an error: " + text) if res.get("isError") else text

    def close(self) -> None:
        self.connected = False
        self.t.close()


# ── schemas ──────────────────────────────────────────────────────────────────────────────────────────────────
def to_gemini_schema(s: dict | None, depth: int = 0) -> dict:
    """JSON Schema (what MCP servers send) -> the tool bus's Gemini-style schema. Unsupported keywords are dropped."""
    s = s if isinstance(s, dict) else {}
    t = s.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    out: dict = {"type": _TYPES.get(str(t or ("object" if "properties" in s else "string")), "STRING")}
    if s.get("description"):
        out["description"] = str(s["description"])[:400]
    if isinstance(s.get("enum"), list) and out["type"] == "STRING":
        out["enum"] = [str(x) for x in s["enum"]][:50]
    if out["type"] == "OBJECT":
        props = s.get("properties") if isinstance(s.get("properties"), dict) else {}
        out["properties"] = {k: to_gemini_schema(v, depth + 1) for k, v in props.items() if depth < 4}
        req = [r for r in s.get("required") or [] if r in out["properties"]]
        if req:
            out["required"] = req
    if out["type"] == "ARRAY":
        out["items"] = to_gemini_schema(s.get("items") or {"type": "string"}, depth + 1)
    return out


def validate_args(schema: dict | None, args: dict) -> list[str]:
    """Problems with `args` against a JSON Schema (required keys and basic types only)."""
    schema = schema if isinstance(schema, dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    out = [f"'{k}' is required" for k in schema.get("required") or [] if args.get(k) in (None, "")]
    py = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}
    for k, v in args.items():
        want = (props.get(k) or {}).get("type")
        if isinstance(want, str) and want in py and v is not None and not isinstance(v, py[want]):
            if want == "integer" and isinstance(v, str) and v.strip().lstrip("-").isdigit():
                args[k] = int(v)
            elif want == "number" and isinstance(v, str):
                try:
                    args[k] = float(v)
                except ValueError:
                    out.append(f"'{k}' must be a number")
            elif want == "boolean" and isinstance(v, str) and v.lower() in ("true", "false"):
                args[k] = v.lower() == "true"
            else:
                out.append(f"'{k}' must be {want}")
    return out


def split_args(text: str) -> list[str]:
    """Windows-friendly argument split: keeps backslashes, removes the quotes around a quoted path."""
    out = []
    for tok in shlex.split(text or "", posix=False):
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
            tok = tok[1:-1]
        out.append(tok)
    return out


def slug(s: str, n: int = 20) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")[:n] or "server"


# ── the connector JARVIS sees for each configured server ─────────────────────────────────────────────────────
class MCPServerConnector(BaseConnector):
    category = "Custom Integrations"
    icon = "🧩"
    auth_kind = "mcp"

    def __init__(self, registry, sid: str, cfg: dict):
        super().__init__(registry)
        self.sid = slug(sid, 24)
        self.id = f"mcp_{self.sid}"
        self.cfg = dict(cfg or {})
        self.name = f"MCP: {self.cfg.get('name') or sid}"
        where = self.cfg.get("url") or " ".join([self.cfg.get("command", "")] + list(self.cfg.get("args") or []))
        self.description = f"MCP server ({self.cfg.get('transport', 'stdio')}): {where[:120]}"
        self.client: Optional[MCPClient] = None
        self._tool_cache: list[dict] = list(self.cfg.get("tools_seen") or [])
        self._lock = threading.Lock()

    @property
    def approved(self) -> bool:
        return bool(self.cfg.get("approved"))

    def configured(self) -> bool:
        return bool(self.cfg.get("url") or self.cfg.get("command"))

    def _transport(self):
        if (self.cfg.get("transport") or "stdio") == "http":
            headers = {}
            token = self.secrets().get("bearer_token")
            if token:
                headers["Authorization"] = f"Bearer {token}"
            return HttpTransport(self.cfg["url"], headers)
        cmd = self.cfg.get("command") or ""
        args = self.cfg.get("args")
        if isinstance(args, str):
            args = split_args(args)
        env = dict(self.cfg.get("env") or {})
        env.update(self.secrets().get("env") or {})
        return StdioTransport(cmd, args, env, self.cfg.get("cwd"))

    def connect(self, interactive: bool = True) -> tuple[bool, str]:
        if not self.approved:
            return False, "This MCP server has not been approved. Approve it in Settings → Integrations first."
        with self._lock:
            if self.client is not None:
                self.client.close()
            self.client = MCPClient(self._transport())
            try:
                self.client.connect()
            except Exception as e:
                self.client.close()
                self.client = None
                return False, f"Could not start or reach the MCP server: {e}"
            self._tool_cache = [{"name": t["name"], "description": str(t.get("description", ""))[:600],
                                 "inputSchema": t.get("inputSchema") or {}, "annotations": t.get("annotations") or {}}
                                for t in self.client.tools]
        cfg = dict(self.cfg, tools_seen=self._tool_cache)
        self.cfg = cfg
        self.registry.save_mcp_server(self.sid, cfg)
        info = self.client.server_info if self.client else {}
        return True, f"Connected to {info.get('name', 'the MCP server')} {info.get('version', '')}: {len(self._tool_cache)} tools."

    def test_connection(self) -> tuple[bool, str]:
        if not self.approved:
            return False, "Not approved yet."
        if self.client is None or not self.client.connected:
            return self.connect()
        try:
            n = len(self.client.list_tools())
            return True, f"The MCP server answers ({n} tools)."
        except Exception as e:
            return False, f"The MCP server stopped answering: {e}"

    def disconnect(self) -> str:
        with self._lock:
            if self.client is not None:
                self.client.close()
                self.client = None
        return f"{self.name} disconnected (the server process was stopped)."

    def _tool_name(self, raw: str) -> str:
        return f"mcp_{self.sid}_{slug(raw, 40)}"[:64]

    def _tools(self) -> list[ToolSpec]:
        if not self.approved:
            return []
        auto = set(self.cfg.get("auto_approve") or [])
        out = []
        for t in self._tool_cache:
            raw = t["name"]
            ro = bool((t.get("annotations") or {}).get("readOnlyHint"))
            schema = t.get("inputSchema") or {}

            def handler(args: dict, _raw=raw, _schema=schema) -> str:
                problems = validate_args(_schema, args)
                if problems:
                    return f"Not run: {'; '.join(problems)}."
                if self.client is None or not self.client.connected:
                    ok, msg = self.connect()
                    if not ok:
                        return msg
                return self.client.call_tool(_raw, args)
            out.append(ToolSpec(self._tool_name(raw), f"[MCP {self.cfg.get('name') or self.sid}] {t.get('description') or raw}"[:900],
                                to_gemini_schema(schema if schema else {"type": "object"}), handler,
                                level=1 if ro else 3, confirm=not ro and raw not in auto, timeout=CALL_TIMEOUT + 10))
        return out

    def list_for_ui(self) -> dict:
        return {"approved": self.approved, "transport": self.cfg.get("transport", "stdio"), "tools": [t["name"] for t in self._tool_cache]}


def add_server(registry, name: str, *, transport: str = "stdio", command: str = "", args: str = "", url: str = "",
               bearer_token: str = "", env: dict | None = None) -> str:
    """Store a new server, NOT approved. Returns its id."""
    sid = slug(name, 24)
    if not sid or (transport == "http" and not url) or (transport == "stdio" and not command):
        raise MCPError("give a name and either a command (stdio) or a URL (http)")
    if transport == "http":
        HttpTransport(url)                        # validates the URL
    cfg = {"name": name.strip()[:60], "transport": transport, "command": command.strip(),
           "args": split_args(args) if args else [], "url": url.strip(), "approved": False,
           "auto_approve": [], "added": time.time()}
    registry.save_mcp_server(sid, cfg)
    secret = {}
    if bearer_token:
        secret["bearer_token"] = bearer_token
    if env:
        secret["env"] = env
    if secret:
        registry.vault.put(f"mcp_{sid}", secret)
    registry.update_state(f"mcp_{sid}", status=NEEDS_APPROVAL, enabled=True)
    return sid


def approve_server(registry, sid: str, approved: bool = True) -> None:
    servers = registry.mcp_servers()
    if sid not in servers:
        raise MCPError(f"no MCP server {sid}")
    servers[sid]["approved"] = bool(approved)
    registry.save_mcp_server(sid, servers[sid])
    if not approved:
        c = registry.connectors.get(f"mcp_{sid}")
        if c is not None:
            c.disconnect()
        registry.update_state(f"mcp_{sid}", status=NEEDS_APPROVAL)
