"""
core/tool_bus.py — one place that knows every tool JARVIS has.

The Gemini Live session dispatches tools inside main.py. The typed-chat brain, the multi-step
task runner and the screen agent need to call the same tools from plain worker threads, so
main.py registers the registries here once and everybody calls ``BUS.run(name, args)``.
"""
from __future__ import annotations

import threading
from typing import Callable, Optional

_TYPE_MAP = {"OBJECT": "object", "STRING": "string", "INTEGER": "integer",
             "NUMBER": "number", "BOOLEAN": "boolean", "ARRAY": "array"}


def to_json_schema(node):
    """Gemini-style schema (uppercase types) -> standard JSON schema (OpenAI / DeepSeek)."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "type" and isinstance(v, str):
                out[k] = _TYPE_MAP.get(v.upper(), v.lower())
            elif k == "properties" and isinstance(v, dict):
                out[k] = {pk: to_json_schema(pv) for pk, pv in v.items()}
            elif k in ("behavior", "nullable"):
                continue
            elif isinstance(v, (dict, list)):
                out[k] = to_json_schema(v)
            else:
                out[k] = v
        if out.get("type") == "object" and "properties" not in out:
            out["properties"] = {}
        return out
    if isinstance(node, list):
        return [to_json_schema(x) for x in node]
    return node


def to_openai_tools(decls: list[dict] | None, max_desc: int = 420) -> list[dict]:
    tools = []
    for d in decls or []:
        params = to_json_schema(d.get("parameters") or {"type": "OBJECT", "properties": {}})
        if params.get("type") != "object":
            params = {"type": "object", "properties": {}}
        tools.append({"type": "function", "function": {
            "name": d["name"], "description": (d.get("description") or "")[:max_desc], "parameters": params}})
    return tools


class ToolBus:
    def __init__(self):
        self.action_registry = None
        self.plugin_registry = None
        self.inline_decls: list[dict] = []
        self.inline_handler: Optional[Callable[[str, dict], Optional[str]]] = None
        self.ctx_factory: Callable[[], dict] = lambda: {}
        self.brain = None                       # set by main.py; used by answer_question
        self.mirror_hook: Optional[Callable[[str, str], None]] = None   # set by main.py
        self.voice_busy_fn: Optional[Callable[[], bool]] = None         # set by main.py
        self.integration_registry = None        # integrations/integration_registry.py (service connectors, MCP servers)
        self._lock = threading.Lock()

    def busy_with_voice_tool(self) -> bool:
        """True while the voice model is waiting on a tool result."""
        return bool(self.voice_busy_fn and self.voice_busy_fn())

    def mirror_next_reply(self, title: str, question: str) -> None:
        """The next thing the voice model says is also written into the floating answer box."""
        if self.mirror_hook is not None:
            self.mirror_hook(title, question)

    def configure(self, *, action_registry=None, plugin_registry=None, inline_decls=None,
                  inline_handler=None, ctx_factory=None) -> None:
        with self._lock:
            self.action_registry = action_registry
            self.plugin_registry = plugin_registry
            self.inline_decls = list(inline_decls or [])
            self.inline_handler = inline_handler
            if ctx_factory:
                self.ctx_factory = ctx_factory

    # ── introspection ───────────────────────────────────────────────────────
    def declarations(self, exclude=()) -> list[dict]:
        decls = list(self.inline_decls)
        if self.action_registry is not None:
            decls += self.action_registry.get_tool_declarations()
        if self.plugin_registry is not None:
            decls += self.plugin_registry.get_tool_declarations()
        if self.integration_registry is not None:      # only tools of connected, enabled connectors
            try:
                taken = {d["name"] for d in decls}
                decls += [d for d in self.integration_registry.get_tool_declarations() if d["name"] not in taken]
            except Exception as e:
                print(f"[ToolBus] connector tools unavailable: {e}")
        ex = set(exclude)
        return [d for d in decls if d.get("name") not in ex]

    def names(self) -> set[str]:
        return {d["name"] for d in self.declarations()}

    def has(self, name: str) -> bool:
        return name in self.names()

    # ── execution (synchronous — call from worker threads) ──────────────────
    def run(self, name: str, args: dict | None = None, ctx: dict | None = None) -> str:
        return self.execute(name, args, ctx).as_text()

    def execute(self, name: str, args: dict | None = None, ctx: dict | None = None):
        """Run one tool and say what really happened (core/tool_result.py)."""
        from core.tool_result import ErrorKind, ToolResult
        from core.tool_runtime import invoke
        if args is not None and not isinstance(args, dict):
            return ToolResult.failure(name, "Tool arguments must be an object.", ErrorKind.VALIDATION)
        args = args or {}
        merged = {**self.ctx_factory(), **(ctx or {})}
        try:
            decl = next((d for d in self.inline_decls if d["name"] == name), None)
            if self.inline_handler is not None and decl is not None:
                res = invoke(name, args, lambda p: self.inline_handler(name, p), decl)
                if not res.data.get("empty_result"):                    # the handler returned None: not one of its synchronous tools
                    return res
            if self.action_registry is not None and self.action_registry.has(name):
                if hasattr(self.action_registry, "execute"):
                    return self.action_registry.execute(name, args, merged)
                return ToolResult.from_output(name, self.action_registry.run(name, args, merged))
            if self.integration_registry is not None and self.integration_registry.has(name):
                return self.integration_registry.execute(name, args)
            if self.plugin_registry is not None and self.plugin_registry.has(name):
                if hasattr(self.plugin_registry, "execute"):
                    return self.plugin_registry.execute(name, args, player=merged.get("player"), session_memory=None)
                return ToolResult.from_output(name, self.plugin_registry.run(name, args, player=merged.get("player"), session_memory=None))
        except Exception as e:                               # a tool crash must never kill the caller
            return ToolResult.failure(name, f"Tool '{name}' failed: {type(e).__name__}: {e}", ErrorKind.CRASH)
        return ToolResult.failure(name, f"Unknown tool: {name}", ErrorKind.NOT_FOUND)


BUS = ToolBus()
