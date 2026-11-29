"""
core/self_healing/recovery_manager.py — observe → act → verify → (diagnose → decide → correct → verify) → resume or stop.

Called from core/tool_runtime.invoke, the one doorway every JARVIS tool call already goes through (voice, typed chat,
task engine, learned skills' tool steps). It does not re-implement any automation: corrective actions are the same
registered tools (open_app, a re-run of the original tool) or plain state reads and window focusing.

    before()   a consequential action whose previous identical attempt has an unknown outcome is NOT run again
    after()    checks the postcondition of a "successful" call; classifies a failed one; plans from a fixed table of
               strategies (ranked by what verified-worked before for this app); runs them inside the budget; verifies;
               returns an honest ToolResult: recovered (verified), stopped (with the reason), or uncertain.

Strategies (the only things recovery can ever do):
    wait_for_window   poll the real window list for the app (no blind sleep)            read-only
    focus_window      bring the intended window to the front                           harmless, asked first in supervised mode
    retry             run the original action again (risk policy decides if allowed)    asked first in supervised mode
    backoff_retry     the same, after a growing pause (network, provider, rate limit)   asked first in supervised mode
    relaunch_app      run open_app again for an app that never appeared                 asked first in supervised mode
    inspect_dialog    report the dialog that is in the way (never clicks it)            read-only
    ask_user / stop   explain and stop
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from core.self_healing import policies
from core.self_healing.failure_classifier import Code, Failure, classify
from core.self_healing.observe import ActionVerifier, StateObserver
from core.self_healing.records import ExecutionLedger, IncidentLog, RecoveryMemory

STRATEGIES = ("wait_for_window", "focus_window", "retry", "backoff_retry", "relaunch_app", "inspect_dialog", "ask_user", "stop")
_OPEN_TOOLS = {"open_app", "open_application"}
_CLICKY = {"click_element", "ui_task", "click_browser_element", "fill_browser_field", "type_text", "press_key", "scroll",
           "computer_control", "windows_control", "browser_control", "navigate_browser", "inspect_page", "play_media"}

PLAN: dict[Code, list[str]] = {
    Code.APP_NOT_READY: ["wait_for_window", "relaunch_app"],
    Code.WINDOW_NOT_FOUND: ["wait_for_window", "relaunch_app"],
    Code.POSTCONDITION_FAILED: ["wait_for_window", "focus_window", "retry"],
    Code.WRONG_ACTIVE_WINDOW: ["focus_window", "retry"],
    Code.ELEMENT_NOT_FOUND: ["focus_window", "backoff_retry"],     # give the page or app a moment to draw it (live check, 17 Nov)
    Code.ELEMENT_STALE: ["retry"],
    Code.ELEMENT_NOT_INTERACTABLE: ["focus_window", "retry"],
    Code.VISION_LOW_CONFIDENCE: ["retry"],
    Code.NAVIGATION_TIMEOUT: ["backoff_retry"],
    Code.NETWORK_ERROR: ["backoff_retry"],
    Code.PROVIDER_UNAVAILABLE: ["backoff_retry"],
    Code.RATE_LIMITED: ["backoff_retry"],
    Code.TOOL_TIMEOUT: ["backoff_retry"],
    Code.TOOL_CRASH: ["retry"],
    Code.MODAL_DIALOG: ["inspect_dialog", "ask_user"],
    Code.AUTHENTICATION_REQUIRED: ["ask_user"],
    Code.SESSION_EXPIRED: ["ask_user"],
    Code.CAPTCHA_REQUIRED: ["ask_user"],
}
_ASK_TEXT = {
    Code.AUTHENTICATION_REQUIRED: "it needs you to sign in yourself; I never handle passwords",
    Code.SESSION_EXPIRED: "the session expired; please sign in again yourself",
    Code.CAPTCHA_REQUIRED: "a human check (CAPTCHA) is shown; only you can complete it",
    Code.MODAL_DIALOG: "a dialog box is in the way and I do not click unknown dialogs",
    Code.AMBIGUOUS_TARGET: "more than one thing matches; tell me which one",
    Code.WRONG_RECIPIENT: "the right person could not be confirmed, so nothing was sent",
    Code.RESULT_UNCERTAIN: "I could not confirm whether it happened, so I will not do it again by myself",
}

_local = threading.local()


def context(task_id: str = "", step_id: str = "", cancel: threading.Event | None = None) -> None:
    """The task engine sets this on the thread that runs a step (ids for the ledger, its stop button for recovery)."""
    _local.task, _local.step, _local.cancel = task_id, str(step_id), cancel


class RecoveryManager:
    def __init__(self, observer: StateObserver | None = None, memory: RecoveryMemory | None = None, log: IncidentLog | None = None,
                 ledger: ExecutionLedger | None = None, bus_run: Callable | None = None, ask: Callable | None = None,
                 llm: Callable | None = None, notify: Callable[[str], None] | None = None, settings_fn=None, sleep=None):
        self.o = observer or StateObserver()
        self.verifier = ActionVerifier(self.o)
        self.memory = memory or RecoveryMemory()
        self.log = log or IncidentLog()
        if ledger is None:
            from core.self_healing.records import default_dir
            ledger = ExecutionLedger(path=default_dir() / "ledger.json")
        self.ledger = ledger
        self._bus_run = bus_run
        self._ask = ask
        self._llm = llm
        self.notify = notify or (lambda m: None)
        self._settings = settings_fn or policies.settings
        self._sleep = sleep or time.sleep
        self.cancel = threading.Event()          # set by stop_now() for anything not started through begin_call()
        self.breaker = policies.CircuitBreaker()
        self._calls: set = set()                 # one stop flag per running tool call (parallel steps must not clear each other's)
        self._calls_lock = threading.Lock()

    # ── switches ───────────────────────────────────────────────────────────────────────────────────────────────
    def mode(self) -> str:
        return self._settings()["mode"]

    def active(self) -> bool:
        return self.mode() != "off" and not getattr(_local, "nested", False)

    def stop_now(self) -> None:
        """Voice interruption / Stop: every call running now makes no further corrective attempt."""
        with self._calls_lock:
            for ev in self._calls:
                ev.set()
        self.cancel.set()

    def begin_call(self) -> None:
        """A new tool call starts with its own stop flag: a stop from before it does not apply, one pressed during it does."""
        ev = threading.Event()
        _local.call_cancel = ev
        with self._calls_lock:
            self._calls.add(ev)
        self.cancel.clear()

    def end_call(self) -> None:
        ev = getattr(_local, "call_cancel", None)
        if ev is not None:
            with self._calls_lock:
                self._calls.discard(ev)
            _local.call_cancel = None

    def _cancelled(self) -> bool:
        ext = getattr(_local, "cancel", None)
        mine = getattr(_local, "call_cancel", None)
        stopped = mine.is_set() if mine is not None else self.cancel.is_set()
        return stopped or bool(ext is not None and ext.is_set())

    # ── before ─────────────────────────────────────────────────────────────────────────────────────────────────
    def before(self, tool: str, args: dict, level: int, fingerprint: str):
        """None = go ahead. Otherwise a ToolResult that blocks a repeat of an unknown-outcome consequential action."""
        from core.tool_result import ErrorKind, Status, ToolResult
        if level < 3 or str(args.get("repeat", "")).lower() in ("true", "1", "yes"):
            return None
        prev = self.ledger.blocking(tool, fingerprint)
        if prev is None:
            return None
        self.log.write({"task": prev.task_id, "step": prev.step_id, "tool": tool, "code": Code.DUPLICATE_BLOCKED.value,
                        "final": "STOPPED", "strategy": "ledger", "attempts": 0, "ms": 0})
        return ToolResult(tool=tool, status=Status.NEEDS_INPUT, error_kind=ErrorKind.DUPLICATE, level=level, output=(
            f"Not done again: the same {tool.replace('_', ' ')} was attempted {int((time.time() - prev.started) // 60)} min ago and "
            "whether it went through is unknown. Please check first (for a message: look at the chat).\n[ASK_USER] Ask the user to "
            "check whether it already happened. Only if they say it did not, call it again with repeat=true."))

    # ── after ──────────────────────────────────────────────────────────────────────────────────────────────────
    def after(self, tool: str, args: dict, rerun: Callable[[dict], object], res, level: int, attempt=None):
        from core.tool_result import Status
        if res.status in (Status.CONFIRMATION_REQUIRED, Status.NEEDS_INPUT):
            if attempt is not None:
                self.ledger.set(attempt, "AWAITING_CONFIRMATION")
            return res
        t0 = time.monotonic()
        failure: Optional[Failure] = None
        if res.ok:
            ok, ev = self.verifier.verify(tool, args)
            if ok is False:
                failure = Failure(Code.POSTCONDITION_FAILED, evidence=[f"tool={tool}", "the tool reported success", ev])
            else:
                if attempt is not None:
                    self.ledger.set(attempt, "SUCCEEDED", "verified" if ok else "tool's own check")
                self.breaker.record(tool, True)
                return res
        else:
            failure = classify(res.output, tool, status=res.status.value, level=level)
        if res.status == Status.CANCELLED or failure.code == Code.USER_CANCELLED:
            if attempt is not None:
                self.ledger.set(attempt, "CANCELLED")
            return res
        self.breaker.record(tool, False)
        from core.presentation import recovery
        token = object()
        _local.nested = True
        recovery(token, True)
        try:
            out, final, info = self._recover(tool, args, rerun, res, level, failure)
        finally:
            recovery(token, False)
            _local.nested = False
        if attempt is not None:
            self.ledger.set(attempt, {"RECOVERED": "SUCCEEDED", "UNCERTAIN": "RESULT_UNCERTAIN", "CANCELLED": "CANCELLED"}.get(final, "FAILED"),
                            "verified" if final == "RECOVERED" else info.get("verification", "failed"))
        self.log.write({"task": getattr(_local, "task", "") or "-", "step": getattr(_local, "step", "") or "-", "tool": tool,
                        "level": level, "code": failure.code.value, "uncertain": failure.uncertain, "strategy": info.get("strategy", ""),
                        "attempts": info.get("actions", 0), "retries": info.get("retries", 0), "llm_calls": info.get("llm", 0),
                        "verification": info.get("verification", ""), "final": final, "ms": int((time.monotonic() - t0) * 1000)})
        return out

    # ── the recovery loop ──────────────────────────────────────────────────────────────────────────────────────
    def _recover(self, tool: str, args: dict, rerun, res, level: int, failure: Failure):
        from core.tool_result import Status, ToolResult
        s = self._settings()
        budget = policies.Budget.from_settings(s)
        info: dict = {"actions": 0, "retries": 0, "llm": 0, "strategy": ""}
        app = self._app_of(tool, args)
        if failure.uncertain or failure.code == Code.RESULT_UNCERTAIN:
            info["verification"] = "unknown"
            return self._stop(res, failure, _ASK_TEXT[Code.RESULT_UNCERTAIN], ask=level >= 3), "UNCERTAIN", info
        if self.breaker.open(tool):
            return self._stop(res, failure, f"{tool} kept failing, so it is paused for two minutes"), "STOPPED", info
        plan = list(PLAN.get(failure.code, []))
        if not plan and failure.code == Code.UNKNOWN and s.get("llm_diagnosis"):
            plan, used = self._llm_plan(tool, level, failure)
            info["llm"] = used
        if tool in _OPEN_TOOLS:
            plan = [p for p in plan if p != "retry"] + (["relaunch_app"] if "relaunch_app" not in plan and failure.code in (
                Code.POSTCONDITION_FAILED, Code.TOOL_CRASH) else [])
        else:                                    # window strategies need to know which app the action was for
            plan = [p for p in plan if not (p in ("wait_for_window", "relaunch_app", "focus_window") and not app)]
        if self._coordinates_only(args):
            plan = [p for p in plan if p not in ("retry", "backoff_retry")]        # never re-click a remembered position
        expanded = []
        for p in plan:                           # a network-type retry may be repeated up to the retry budget
            expanded += [p] * (max(1, budget.max_retries) if p == "backoff_retry" else 1)
        plan = expanded
        rank = self.memory.ranking(app, tool, failure.code.value)
        order = list(dict.fromkeys(plan))
        order.sort(key=lambda p: -rank.get(p, 0))
        plan = [p for o in order for p in plan if p == o]
        plan = [p for p in plan if rank.get(p, 0) > -3]                            # a strategy that only ever failed is dropped
        if not plan or plan[0] in ("ask_user", "stop"):
            why = _ASK_TEXT.get(failure.code, f"there is no safe way to correct {failure.code.value.lower().replace('_', ' ')}")
            if plan and plan[0] == "ask_user" or failure.code in _ASK_TEXT:
                return self._stop(res, failure, why, ask=True), "STOPPED", info
            return self._stop(res, failure, why), "STOPPED", info
        self.notify(f"Recovering: {failure.code.value.replace('_', ' ').lower()} in {tool.replace('_', ' ')}")
        last_reason = ""
        for strat in plan:
            if self._cancelled():
                return self._stop(res, failure, "you stopped it", cancelled=True), "CANCELLED", info
            kind = "retry" if strat in ("retry", "backoff_retry", "relaunch_app") else "alternative" if strat == "focus_window" else "look"
            if kind != "look":
                ok, why = budget.can(kind)
                if not ok:
                    last_reason = why
                    break
            if strat in ("retry", "backoff_retry", "relaunch_app"):
                ok, why = policies.may_repeat(tool, args, failure)
                if not ok:
                    last_reason = why
                    continue
                if strat != "backoff_retry" and self._ui_tool(tool) and budget.same_state_again(f"{strat}|{self._state_key()}"):
                    last_reason = "the screen did not change since the last attempt"
                    continue
            if strat in ("focus_window", "retry", "backoff_retry", "relaunch_app") and self.mode() == "supervised":
                if not self._approve(f"Recover {tool.replace('_', ' ')} by '{strat.replace('_', ' ')}'?",
                                     f"Problem: {failure.code.value}\nPlanned fix: {strat}"):
                    last_reason = "you did not approve the correction"
                    break
            info["strategy"] = strat
            done, new_res, ev = self._do(strat, tool, args, rerun, app, budget, failure)
            if kind != "look":
                budget.spend(kind)
                info["actions"] += 1
                info["retries"] += 1 if kind == "retry" else 0
            if done:
                vok, vev = self.verifier.verify(tool, args)
                if vok:                                  # the desktop can change right after: look again before claiming it
                    self._sleep(0.3)
                    vok, vev = self.verifier.verify(tool, args)
                if vok is None and self.verifier.expectation(tool, args):
                    vok, vev = False, f"the result could not be seen ({vev or 'no window in front'})"   # checkable, so unknown is not success
                if vok is False:
                    self.memory.record(app, tool, failure.code.value, strat, False)
                    last_reason = f"after '{strat}' the check still fails ({vev})"
                    continue
                self.memory.record(app, tool, failure.code.value, strat, True)
                info["verification"] = "verified" if vok else "tool's own check"
                base = new_res if new_res is not None else res
                note = f"(Recovered after {failure.code.value.lower().replace('_', ' ')}: {ev}.)"
                self.notify(f"Recovered: {tool.replace('_', ' ')}")
                return ToolResult(tool=tool, status=Status.SUCCESS, output=f"{self._clean(base.output)}\n{note}".strip(), level=level,
                                  data={**(base.data or {}), "recovered": True, "failure": failure.as_dict()}), "RECOVERED", info
            if strat == "inspect_dialog":
                last_reason = ev
                return self._stop(res, failure, ev, ask=True), "STOPPED", info
            self.memory.record(app, tool, failure.code.value, strat, False)
            last_reason = ev or last_reason
            if new_res is not None:
                f2 = classify(new_res.output, tool, status=new_res.status.value, level=level)
                if f2.uncertain or f2.code in policies.NEVER_AUTOMATIC:
                    info["verification"] = "unknown" if f2.uncertain else "failed"
                    return self._stop(new_res, f2, _ASK_TEXT.get(f2.code, last_reason), ask=f2.code in _ASK_TEXT), (
                        "UNCERTAIN" if f2.uncertain else "STOPPED"), info
                res = new_res
        self.notify(f"Recovery failed: {tool.replace('_', ' ')}")
        info["verification"] = "failed"
        return self._stop(res, failure, last_reason or "no correction worked"), "FAILED", info

    # ── strategies ─────────────────────────────────────────────────────────────────────────────────────────────
    def _do(self, strat: str, tool: str, args: dict, rerun, app: str, budget: policies.Budget, failure: Failure):
        """-> (worked?, new result or None, evidence sentence)"""
        cancel_evt = self._cancel_event()
        if strat == "wait_for_window":
            if not app:
                return False, None, "no app to wait for"
            w = self.o.wait_for(lambda: self.o.find_app_window(app), min(8.0, max(0.5, budget.left())), cancel=cancel_evt)
            if not w:
                return False, None, f"no {app} window appeared"
            if tool in _OPEN_TOOLS or tool == "switch_window":
                if self.mode() == "supervised" and not self._approve(
                        f"Bring {w['process']} to the front?", f"Recovering {tool.replace('_', ' ')}: the window is there but not in front."):
                    return False, None, "you did not approve bringing the window to the front"
                try:
                    self.o.activate(w["hwnd"])
                except Exception:
                    pass
                return True, None, f"{app} became ready" if tool in _OPEN_TOOLS else f"brought {w['process']} to the front"
            return self._rerun(tool, args, rerun, f"waited for {app}, then tried again", failure)
        if strat == "focus_window":
            w = self.o.find_app_window(app) if app else None
            if not w:
                return False, None, "the intended window could not be identified, so nothing was focused"
            if not self.o.activate(w["hwnd"]):
                return False, None, f"{w['process']} could not be brought to the front"
            if tool in _OPEN_TOOLS or tool == "switch_window":
                return True, None, f"brought {w['process']} to the front"
            ok, why = policies.may_repeat(tool, args, failure)
            if not ok:
                return False, None, f"brought {w['process']} to the front, but did not repeat the action: {why}"
            return self._rerun(tool, args, rerun, f"brought {w['process']} to the front and tried again", failure)
        if strat == "backoff_retry":
            pause = min(budget.backoff(), max(0.0, budget.left() - 1.0))
            end = time.monotonic() + pause
            while time.monotonic() < end:
                if self._cancelled():
                    return False, None, "stopped"
                self._sleep(0.1)
            return self._rerun(tool, args, rerun, f"tried again after {pause:.1f} s", failure)
        if strat == "retry":
            return self._rerun(tool, args, rerun, "tried once more", failure)
        if strat == "relaunch_app":
            if not app:
                return False, None, "no app to open"
            r = self._bus("open_app", {"app_name": app}) if tool not in _OPEN_TOOLS else rerun(args)
            ok = bool(getattr(r, "ok", False))
            w = self.o.wait_for(lambda: self.o.find_app_window(app), min(8.0, max(0.5, budget.left())), cancel=cancel_evt)
            return (bool(w), r if ok else None, f"opened {app} again" if w else f"{app} still did not appear after opening it again")
        if strat == "inspect_dialog":
            d = self.o.dialog()
            return False, None, (f"a dialog '{(d or {}).get('title', '')[:60]}' from {(d or {}).get('process', '?')} is in the way; "
                                 "I do not click unknown dialogs — please handle it" if d else "no dialog is visible now")
        return False, None, "stopped"

    def _rerun(self, tool: str, args: dict, rerun, ev: str, failure: Failure):
        r = rerun(args)
        return (bool(getattr(r, "ok", False)), r, ev)

    # ── helpers ────────────────────────────────────────────────────────────────────────────────────────────────
    def _cancel_event(self):
        parent = self

        class _Any:
            def is_set(self_inner):
                return parent._cancelled()
        return _Any()

    def _state_key(self) -> str:
        try:
            return self.o.state_key()
        except Exception:
            return "?"

    @staticmethod
    def _app_of(tool: str, args: dict) -> str:
        for k in ("app_name", "app", "application", "target_app", "window", "platform", "title"):
            v = args.get(k)
            if isinstance(v, str) and v.strip() and len(v) < 60:
                return v.strip()
        if tool == "send_message":
            return str(args.get("platform") or "WhatsApp")
        return ""

    @staticmethod
    def _ui_tool(tool: str) -> bool:
        try:
            from core.tool_runtime import UI_TOOLS
            return tool in UI_TOOLS or tool in _CLICKY
        except Exception:
            return tool in _CLICKY

    @staticmethod
    def _coordinates_only(args: dict) -> bool:
        has_xy = any(k in args for k in ("x", "y", "coordinate", "coordinates"))
        semantic = any(args.get(k) for k in ("description", "target", "element_name", "text", "selector", "goal", "name"))
        return has_xy and not semantic

    @staticmethod
    def _clean(text: str) -> str:
        return str(text or "").strip()

    def _stop(self, res, failure: Failure, why: str, ask: bool = False, cancelled: bool = False):
        from core.tool_result import Status, ToolResult
        status = (Status.CANCELLED if cancelled else Status.VERIFICATION_REQUIRED if failure.uncertain   # unknown stays unknown
                  else Status.NEEDS_INPUT if ask else res.status if res.status != Status.SUCCESS else Status.FAILED)
        lines = [self._clean(res.output), f"Self-healing stopped ({failure.code.value}): {why}."]
        if ask:
            lines.append("[ASK_USER] Tell the user plainly what is needed from them; do not retry this yourself.")
        return ToolResult(tool=res.tool, status=status, output="\n".join(x for x in lines if x), error_kind=res.error_kind,
                          level=res.level, duration=res.duration, data={**(res.data or {}), "failure": failure.as_dict()})

    def _approve(self, title: str, detail: str) -> bool:
        if self._ask is not None:
            return bool(self._ask(title, detail))
        from core import confirm
        return confirm.ask_and_wait(f"recovery:{title}", title, detail, always=True)

    def _bus(self, tool: str, args: dict):
        if self._bus_run is not None:
            return self._bus_run(tool, args)
        from core.tool_bus import BUS
        return BUS.execute(tool, args)

    def _llm_plan(self, tool: str, level: int, failure: Failure) -> tuple[list[str], int]:
        """Unfamiliar failure: a model may PICK one strategy from the fixed list. It sees codes, never screen text or values."""
        allowed = ["wait_for_window", "focus_window", "retry", "ask_user", "stop"]
        prompt = (f"A desktop assistant's tool failed. tool={tool} risk_level={level} failure={failure.code.value} "
                  f"evidence={failure.evidence[:4]}. Reply with exactly one of: {', '.join(allowed)}.")
        try:
            if self._llm is not None:
                raw = self._llm(prompt)
            else:
                from core import llm_router
                raw = llm_router.chat([{"role": "user", "content": prompt}], task="classify").text
        except Exception:
            return [], 1                                                     # no model: the deterministic answer is "stop"
        pick = next((a for a in allowed if a in str(raw).lower()), "stop")
        return ([pick] if pick not in ("stop",) else []), 1


_MANAGER: Optional[RecoveryManager] = None
_mlock = threading.Lock()


def manager() -> RecoveryManager:
    global _MANAGER
    with _mlock:
        if _MANAGER is None:
            _MANAGER = RecoveryManager()
        return _MANAGER


def set_manager(m: Optional[RecoveryManager]) -> None:
    global _MANAGER
    with _mlock:
        _MANAGER = m
