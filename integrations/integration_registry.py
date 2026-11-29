"""
integrations/integration_registry.py — every service connector JARVIS has, and which of their tools the models may use.

    REGISTRY.get_tool_declarations()   ONLY tools of connectors that are enabled AND passed their last connection test
    REGISTRY.has(name) / execute(...)  run one through core/tool_runtime.invoke (permissions, audit, Teach Mode gate)
    REGISTRY.connect / disconnect / test(id)   record status, time of the last check, last success and the error
    REGISTRY.list_for_ui()             what Settings → Integrations shows

Connectors are discovered from integrations/connectors/*.py (each module has CONNECTORS = [classes]) plus one connector
per configured MCP server. A tool name that collides with a built-in tool or another connector is refused.
State (non-secret) lives in config/integrations.json; secrets in the DPAPI vault. JARVIS_INTEGRATIONS_FILE moves the file.
"""
from __future__ import annotations

import importlib
import json
import os
import pkgutil
import re
import sys
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Optional

from integrations import base_connector as bc
from integrations.credential_vault import VAULT, CredentialVault, redact

_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")


def _base() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _valid(d) -> bool:
    return isinstance(d, dict)


def _serialized(fn):
    @wraps(fn)
    def wrapped(self, cid, *args, **kwargs):
        with self.operation_lock(cid):
            return fn(self, cid, *args, **kwargs)
    return wrapped


class IntegrationRegistry:
    def __init__(self, path: Path | None = None, vault: CredentialVault | None = None, connector_classes=None,
                 reserved=None, log=print):
        self.path = Path(path) if path else Path(os.environ.get("JARVIS_INTEGRATIONS_FILE") or _base() / "config" / "integrations.json")
        self.vault = vault or VAULT
        self._log = log
        self._lock = threading.RLock()
        self._operations = {}
        self._data: Optional[dict] = None
        self._classes = connector_classes
        self._reserved_fn = reserved
        self.connectors: dict[str, bc.BaseConnector] = {}
        self.rejected: list[str] = []
        self._tool_owner: dict[str, str] = {}
        self._listeners: list = []
        self.revision = 0
        self.reload()

    # ── state file ─────────────────────────────────────────────────────────────────────────────────────────────
    def operation_lock(self, cid):
        with self._lock:
            return self._operations.setdefault(cid, threading.RLock())

    def _load(self) -> dict:
        if self._data is None:
            from memory import safe_store
            data, _ = safe_store.load(self.path, valid=_valid, log=lambda m: self._log(f"[Integrations] {m}"))
            self._data = data if isinstance(data, dict) else {}
            self._data.setdefault("connectors", {})
            self._data.setdefault("mcp_servers", {})
        return self._data

    def _save(self) -> None:
        from memory import safe_store
        safe_store.save(self.path, self._load(), valid=_valid)

    def state_of(self, cid: str) -> dict:
        with self._lock:
            return dict(self._load()["connectors"].get(cid) or {})

    def update_state(self, cid: str, **fields) -> None:
        with self._lock:
            st = self._load()["connectors"].setdefault(cid, {})
            st.update(fields)
            self._save()
        self._emit()

    def mcp_servers(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._load()["mcp_servers"]))

    def save_mcp_server(self, sid: str, cfg: dict | None) -> None:
        with self._lock:
            servers = self._load()["mcp_servers"]
            if cfg is None:
                servers.pop(sid, None)
                self._load()["connectors"].pop(f"mcp_{sid}", None)
            else:
                servers[sid] = cfg
            self._save()
        self.reload()
        self._emit()

    # ── discovery ──────────────────────────────────────────────────────────────────────────────────────────────
    def _discover_classes(self) -> list:
        if self._classes is not None:
            return list(self._classes)
        out = []
        import integrations.connectors as pkg
        for mod in pkgutil.iter_modules(pkg.__path__):
            if mod.name.startswith("_"):
                continue
            try:
                m = importlib.import_module(f"integrations.connectors.{mod.name}")
                out += list(getattr(m, "CONNECTORS", []))
            except Exception as e:
                self.rejected.append(f"{mod.name}: {type(e).__name__}: {e}")
                self._log(f"[Integrations] connector module {mod.name} not loaded: {e}")
        return out

    def _reserved(self) -> set:
        if self._reserved_fn is not None:
            return set(self._reserved_fn())
        try:
            from core.tool_bus import BUS
            names = {d["name"] for d in BUS.inline_decls}
            if BUS.action_registry is not None:
                names |= BUS.action_registry.names()
            if BUS.plugin_registry is not None:
                names |= {d["name"] for d in BUS.plugin_registry.get_tool_declarations()}
            return names
        except Exception:
            return set()

    def reload(self) -> None:
        with self._lock:
            conns: dict[str, bc.BaseConnector] = {}
            for cls in self._discover_classes():
                try:
                    c = cls(self)
                    conns[c.id] = c
                except Exception as e:
                    self.rejected.append(f"{getattr(cls, '__name__', cls)}: {e}")
            try:
                from integrations import mcp_client
                old = {k: v for k, v in self.connectors.items() if isinstance(v, mcp_client.MCPServerConnector)}
                for sid, cfg in self._load()["mcp_servers"].items():
                    c = old.pop(f"mcp_{mcp_client.slug(sid, 24)}", None)
                    if c is not None:                     # keep the live connection (and its server process)
                        c.cfg = dict(cfg)
                        c._tool_cache = list(cfg.get("tools_seen") or c._tool_cache)
                    else:
                        c = mcp_client.MCPServerConnector(self, sid, cfg)
                    conns[c.id] = c
                for gone in old.values():                 # a removed server: stop its process
                    try:
                        gone.disconnect()
                    except Exception:
                        pass
            except Exception as e:
                self.rejected.append(f"mcp: {type(e).__name__}: {e}")
            self.connectors = conns
            self._tool_owner = {}
            reserved = self._reserved()
            for c in conns.values():
                for t in c.all_tools():
                    if not _NAME_RE.match(t.name) or t.name in reserved or t.name in self._tool_owner:
                        self.rejected.append(f"{c.id}: tool name {t.name} is invalid or already used — refused")
                        continue
                    self._tool_owner[t.name] = c.id

    # ── status ─────────────────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _status(c, st: dict) -> tuple[str, str]:
        try:
            if c.auth_kind != "app" and not c.configured():
                return bc.NOT_CONFIGURED, st.get("error", "")
        except Exception as e:
            return bc.ERROR, redact(str(e))
        if (c.auth_kind == "app" and st.get("status") == bc.CONNECTED
                and "unknown" in st.get("detail", "").lower()):
            return bc.UNVERIFIED, ""
        return st.get("status") or bc.DISCONNECTED, st.get("error", "")

    def status(self, cid: str) -> str:
        c = self.connectors.get(cid)
        return self._status(c, self.state_of(cid))[0] if c else bc.UNAVAILABLE

    def is_live(self, cid: str) -> bool:
        st = self.state_of(cid)
        live = (bc.CONNECTED, bc.UNVERIFIED)
        c = self.connectors.get(cid)
        return bool(c and st.get("enabled", True) and st.get("status") in live and self._status(c, st)[0] in live)

    def _record(self, cid: str, ok: bool, msg: str, connected_status: str = bc.CONNECTED, *, enable=False) -> tuple[bool, str]:
        msg = redact(msg)
        t = time.time()
        fields = {"last_check": t, "status": connected_status if ok else bc.ERROR, "error": "" if ok else msg}
        if ok:
            if enable:
                fields["enabled"] = True
            if connected_status == bc.CONNECTED:
                fields["last_ok"] = t
            fields["detail"] = msg
        self.update_state(cid, **fields)
        return ok, msg

    @_serialized
    def connect(self, cid: str, values: dict | None = None, interactive: bool = True) -> tuple[bool, str]:
        c = self.connectors.get(cid)
        if c is None:
            return False, f"No connector called {cid}."
        try:
            if values:
                c.configure(values)
            ok, msg = c.connect(interactive=interactive)
        except Exception as e:
            ok, msg = False, f"{type(e).__name__}: {e}"
        return self._record(cid, ok, msg, c.connection_status, enable=True)

    @_serialized
    def test(self, cid: str) -> tuple[bool, str]:
        c = self.connectors.get(cid)
        if c is None:
            return False, f"No connector called {cid}."
        try:
            if not c.configured() and c.auth_kind != "app":
                return self._record(cid, False, f"{c.name} is not set up yet.")
            ok, msg = c.test_connection()
        except Exception as e:
            ok, msg = False, f"{type(e).__name__}: {e}"
        return self._record(cid, ok, msg, c.connection_status)

    @_serialized
    def disconnect(self, cid: str) -> str:
        c = self.connectors.get(cid)
        if c is None:
            return f"No connector called {cid}."
        try:
            msg = c.disconnect()
        except Exception as e:
            msg = f"{c.name} disconnected, but cleaning up failed: {type(e).__name__}: {e}"
        self.update_state(cid, status=bc.DISCONNECTED, enabled=False, error="", features=[], detail="")
        return redact(msg)

    def set_enabled(self, cid: str, on: bool) -> None:
        self.update_state(cid, enabled=bool(on))

    # ── tools for the models ───────────────────────────────────────────────────────────────────────────────────
    def _live_spec(self, name: str):
        cid = self._tool_owner.get(name)
        if not cid or not self.is_live(cid):
            return None, None
        c = self.connectors[cid]
        return c, next((t for t in c.get_available_tools() if t.name == name), None)

    def get_tool_declarations(self) -> list[dict]:
        with self._lock:
            return [spec.declaration() for cid, c in self.connectors.items() if self.is_live(cid)
                    for spec in c.get_available_tools() if self._tool_owner.get(spec.name) == cid]

    def names(self) -> set:
        return {d["name"] for d in self.get_tool_declarations()}

    def has(self, name: str) -> bool:
        return self._live_spec(name)[1] is not None

    def level_of(self, name: str) -> Optional[int]:
        cid = self._tool_owner.get(name)
        if not cid:
            return None
        spec = next((t for t in self.connectors[cid].all_tools() if t.name == name), None)
        return spec.level if spec else None

    def self_gated(self, name: str) -> bool:
        return name in self._tool_owner

    def timeout_for(self, name: str) -> Optional[float]:
        c, spec = self._live_spec(name)
        return spec.timeout if spec else None

    def execute(self, name: str, args: dict | None = None):
        from core.tool_result import ErrorKind, ToolResult
        from core.tool_runtime import invoke
        c, spec = self._live_spec(name)
        if spec is None:
            return ToolResult.failure(name, f"{name} is not available: its connector is not connected.", ErrorKind.NOT_FOUND)

        def call(p: dict) -> str:
            try:
                return redact(c.execute_tool(name, p))
            except Exception as e:
                return redact(f"{c.name} failed: {type(e).__name__}: {e}")
        return invoke(name, args or {}, call, {"parameters": spec.parameters})

    def run(self, name: str, args: dict | None = None) -> str:
        return self.execute(name, args).output

    # ── UI ─────────────────────────────────────────────────────────────────────────────────────────────────────
    def provider_check(self, name: str) -> dict:
        from core.llm_router import key_fingerprint
        from memory.config_manager import get_api_key
        key = get_api_key(name)
        with self._lock:
            saved = self._load().get("provider_checks", {}).get(name, {})
            return dict(saved) if key and saved.get("key_id") == key_fingerprint(key) else {}

    def test_provider(self, name: str) -> tuple[bool, str]:
        from core import llm_router, providers
        from memory.config_manager import get_api_key
        if name not in providers.NAMES:
            return False, "Unknown AI provider."
        key = get_api_key(name)
        if not key:
            return False, "No API key saved."
        ok, msg = llm_router.verify_saved_key(name, key)
        with self._lock:
            self._load().setdefault("provider_checks", {})[name] = {
                "key_id": llm_router.key_fingerprint(key), "ok": ok, "last_check": time.time(),
            }
            self._save()
        self._emit()
        return ok, msg

    def on_change(self, fn):
        self._listeners.append(fn)
        return lambda: self._listeners.remove(fn) if fn in self._listeners else None

    def _emit(self) -> None:
        with self._lock:
            self.revision += 1
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:
                pass

    def list_for_ui(self) -> list[dict]:
        rows = []
        for cid, c in self.connectors.items():
            st = self.state_of(cid)
            status, error = self._status(c, st)
            rows.append({"id": cid, "name": c.name, "icon": c.icon, "category": c.category, "description": c.description,
                         "status": status, "enabled": bool(st.get("enabled", True)), "auth": c.auth_kind,
                         "fields": [vars(f) for f in c.fields], "settings": c.settings,
                         "features": {k: (k in c.enabled_features(), v) for k, v in c.features.items()},
                         "capabilities": c.capabilities() if status == bc.CONNECTED else [t.description.split(".")[0] for t in c.all_tools()],
                         "last_check": st.get("last_check"), "last_ok": st.get("last_ok"), "error": error,
                         "detail": st.get("detail", ""), "docs": c.docs})
        return rows


_REG: Optional[IntegrationRegistry] = None
_reg_lock = threading.Lock()


def registry() -> IntegrationRegistry:
    global _REG
    with _reg_lock:
        if _REG is None:
            _REG = IntegrationRegistry()
        return _REG


def existing() -> Optional[IntegrationRegistry]:
    return _REG
