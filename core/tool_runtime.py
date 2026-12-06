"""
core/tool_runtime.py — the one doorway every tool call goes through.

Voice, typed chat, the task engine and the screen agent used to reach tools by different routes, so a rule added on
one route did not exist on another. ActionRegistry, PluginRegistry and ToolBus now all call ``invoke`` here:

    arguments checked → level decided → duplicates refused → person asked if needed → run → result read → recorded
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable

from core import audit, confirm, permissions
from core.permissions import Level
from core.tool_schema import validate
from core.tool_result import ErrorKind, Status, ToolResult

DUPLICATE_WINDOW = 60.0
_lock = threading.Lock()
_done_recently: dict[str, float] = {}
_single_attempt = ContextVar("single_tool_attempt", default=False)


@contextmanager
def single_attempt():
    """Keep permission checks while restricting execution to the authorized attempt."""
    token = _single_attempt.set(True)
    try:
        yield
    finally:
        _single_attempt.reset(token)

_TIMEOUTS = {
    "task_executor": 600.0, "dev_agent": 600.0, "code_helper": 300.0, "code_workspace": 300.0, "file_processor": 300.0,
    "flight_finder": 240.0, "game_updater": 600.0, "screen_process": 90.0, "system_status": 30.0, "ui_task": 300.0,
    "play_media": 150.0, "search_files": 150.0, "open_found_file": 40.0, "answer_question": 240.0, "browser_control": 180.0,
    "desktop_skill": 300.0,
}
DEFAULT_TIMEOUT = 120.0

# Reads with no mouse, keyboard or window involved. Only these may run side by side.
PARALLEL_SAFE = {"web_search", "weather_report", "flight_finder", "search_files", "find_file", "find_folder", "recall_memory",
                 "system_status", "search_email", "youtube_video"}
# Tools that use the screen, so a step using one is followed by a look at the desktop.
UI_TOOLS = {"open_app", "open_application", "switch_window", "ui_task", "computer_control", "windows_control", "click_element", "type_text",
            "press_key", "scroll", "play_media", "send_message", "browser_control", "navigate_browser", "click_browser_element",
            "fill_browser_field", "open_file", "open_found_file", "desktop_control", "desktop_skill"}


def teach_gate(name: str, params: dict | None = None) -> str | None:
    """core/skills: what to answer instead of running a tool while Teach Mode records. None = run it. Never raises."""
    try:
        from core.skills.engine import teach_gate as gate
        return gate(name, params)
    except Exception:
        return None


def timeout_for(tool: str) -> float:
    if tool in _TIMEOUTS:
        return _TIMEOUTS[tool]
    try:
        from integrations.integration_registry import existing
        reg = existing()
        t = reg.timeout_for(tool) if reg is not None else None
        if t:
            return float(t)
    except Exception:
        pass
    return DEFAULT_TIMEOUT


def _is_duplicate(fp: str) -> bool:
    now = time.monotonic()
    with _lock:
        for k in [k for k, t in _done_recently.items() if now - t > DUPLICATE_WINDOW]:
            del _done_recently[k]
        return fp in _done_recently


def _mark_done(fp: str) -> None:
    with _lock:
        _done_recently[fp] = time.monotonic()


def reset() -> None:
    with _lock:
        _done_recently.clear()


_TRUE, _FALSE = {"true", "yes", "1"}, {"false", "no", "0"}


def coerce_args(decl: dict | None, args: dict) -> dict:
    """Voice models send numbers and booleans as strings. Only values that convert cleanly are converted."""
    props = ((decl or {}).get("parameters") or {}).get("properties") or {}
    out = dict(args)
    for k, spec in props.items():
        if k not in out or not isinstance(spec, dict) or not isinstance(out[k], str):
            continue
        t, v = str(spec.get("type", "")).upper(), out[k].strip()
        try:
            if t == "INTEGER":
                out[k] = int(v)
            elif t == "NUMBER":
                out[k] = float(v)
            elif t == "BOOLEAN" and v.lower() in _TRUE | _FALSE:
                out[k] = v.lower() in _TRUE
        except ValueError:
            pass
    return out


def invoke(name: str, args: dict | None, call: Callable[[dict], object], decl: dict | None = None) -> ToolResult:
    if not isinstance(name, str) or not name.strip() or (decl and decl.get("name", name) != name):
        return ToolResult.failure(str(name), "Unknown or mismatched tool name.", ErrorKind.VALIDATION)
    if args is not None and not isinstance(args, dict):
        return ToolResult.failure(name, "Tool arguments must be an object.", ErrorKind.VALIDATION)
    from core import egress
    refusal = egress.tool_refusal(name)          # local_only: tools that need the internet do not run (WP-007)
    if refusal:
        return ToolResult.failure(name, refusal, ErrorKind.PERMISSION)
    params = coerce_args(decl, args or {})
    schema = (decl or {}).get("parameters", {})
    # The permissions module also knows alternative argument forms for legacy tools.
    required = schema.get("required", [])
    error = validate(params, {**schema, "required": permissions.missing_required(name, required, params)})
    if error:
        return ToolResult.failure(name, f"I did not run {name}: {error} Please specify valid arguments.", ErrorKind.VALIDATION)
    level, reason = permissions.classify(name, params)
    held = teach_gate(name, params)
    if held:                                     # Teach Mode is recording the user's own demonstration: watch, do not act
        return ToolResult(tool=name, status=Status.NEEDS_INPUT, output=held, error_kind=ErrorKind.PERMISSION, level=int(level))
    required = ((decl or {}).get("parameters") or {}).get("required")
    missing = permissions.missing_required(name, required, params)
    if missing:
        res = ToolResult.failure(name, f"I did not run {name} because it needs {', '.join(missing)}. Please specify that.", ErrorKind.VALIDATION, level=int(level))
        audit.record(name, level, res.status.value, 0.0, params, "missing arguments")
        return res

    fp = audit.fingerprint(name, params)
    if permissions.needs_runtime_gate(name, params):
        if _is_duplicate(fp):
            res = ToolResult.failure(name, f"Not done again: this exact {name} action already ran moments ago. [ASK_USER] Ask whether it should really be repeated.",
                                     ErrorKind.DUPLICATE, status=Status.NEEDS_INPUT, level=int(level))
            audit.record(name, level, res.status.value, 0.0, params, "duplicate refused")
            return res

        def confirmed() -> str:
            started = time.monotonic()
            done = _run_checked(name, params, call, level, fp)
            done.duration = time.monotonic() - started
            audit.record(name, level, done.status.value, done.duration, params, "after confirmation")
            if done.ok:
                _mark_done(fp)
            return done.output

        if not confirm.asks():                   # the user's choice: commands run straight away
            started = time.monotonic()
            res = _run_checked(name, params, call, level, fp)
            res.duration = time.monotonic() - started
            audit.record(name, level, res.status.value, res.duration, params, "run straight away")
            if res.ok:
                _mark_done(fp)
            return res
        msg = confirm.request(key=f"{name}:{fp}", title=_title(name, params), detail=f"This {reason}.\n\n{_detail(params)}", run=confirmed)
        res = ToolResult.from_output(name, msg, level=int(level))
        audit.record(name, level, res.status.value, 0.0, params, "asked for confirmation")
        return res

    started = time.monotonic()
    res = _run_checked(name, params, call, level, fp)
    res.duration = time.monotonic() - started
    if level >= Level.MODIFY or not res.ok:
        audit.record(name, level, res.status.value, res.duration, params)
    return res


def _run_checked(name: str, params: dict, call, level, fp: str) -> ToolResult:
    """_run, plus the optional Self-Healing Agent (core/self_healing): with its mode "off" this IS _run, unchanged."""
    try:
        from core.self_healing.recovery_manager import manager, _local as _sh_local
        mgr = manager()
        on = mgr.active()
    except Exception:
        on = False
    if not on:
        return _run(name, params, call, level)
    blocked = mgr.before(name, params, int(level), fp)
    if blocked is not None:
        audit.record(name, level, blocked.status.value, 0.0, params, "self-healing: unknown earlier outcome")
        return blocked
    if _single_attempt.get():
        return _run(name, params, call, level)
    if not getattr(_sh_local, "nested", False):
        mgr.begin_call()
    attempt = mgr.ledger.begin(name, int(level), fp, params, getattr(_sh_local, "task", ""), getattr(_sh_local, "step", ""))
    mgr.ledger.set(attempt, "RUNNING")
    try:
        res = _run(name, params, call, level)
        try:
            return mgr.after(name, params, lambda p: _run(name, p, call, level), res, int(level), attempt)
        except Exception as e:                   # recovery must never turn a real result into a crash
            print(f"[SelfHealing] skipped for {name}: {type(e).__name__}: {e}")
            return res
    finally:
        if not getattr(_sh_local, "nested", False):
            mgr.end_call()


def _run(name: str, params: dict, call, level) -> ToolResult:
    try:
        from core.operation_guard import exclusive, cancelled
        with exclusive(name in UI_TOOLS or (name != "task_executor" and level >= Level.MODIFY)):
            if cancelled():
                return ToolResult.failure(name, "Cancelled before dispatch.", ErrorKind.CANCELLED, Status.CANCELLED)
            return ToolResult.from_output(name, call(params), level=int(level))
    except BlockingIOError as exc:
        return ToolResult.failure(name, str(exc), ErrorKind.LOCKED, Status.VERIFICATION_REQUIRED)
    except Exception as e:
        print(f"[ToolRuntime] {name} crashed: {type(e).__name__}: {e}")
        return ToolResult.failure(name, f"Tool '{name}' failed: {e}", ErrorKind.CRASH, level=int(level))


def _title(name: str, params: dict) -> str:
    label = params.get("description") or params.get("text") or params.get("goal") or params.get("action") or ""
    return f"Allow {name.replace('_', ' ')}: {str(label)[:70]}?" if label else f"Allow {name.replace('_', ' ')}?"


def _detail(params: dict) -> str:
    return "\n".join(f"{k}: {str(v)[:400]}" for k, v in params.items() if v not in (None, ""))
