"""
core/skills/runner.py — carry out a learned skill, carefully.

For every step:
    stop pressed?            Ctrl+Alt+X, "stop the skill" (voice or typed), the Stop button, or the user grabbing the mouse
    right window in front?   the app is found by its process; if it is not open it is opened with the normal open_app tool
    unexpected dialog?       a dialog that was not part of the lesson stops the run
    control still there?     found again by its UI Automation name / role / id, then by its visible text; a control that had
                             a name when it was taught is NEVER clicked by position: if it is gone, the app has changed
    after the step           the window the lesson ended up in must appear (e.g. the Save dialog)
At the end the skill's verification conditions are checked and the result says honestly whether it was verified.

All contact with the desktop goes through a Driver, so the whole runner is tested with a fake desktop.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from core.skills.schema import Skill, Step, Target, fill, missing_values, resolve_values

MOUSE_TAKEOVER_PX = 60          # the real mouse moved this far from where JARVIS left it: the user took over
UI_CHANGE_MIN_OVERLAP = 0.25    # share of the lesson's control names that must still exist in the window


@dataclass
class RunResult:
    ok: bool
    status: str                 # success | failed | cancelled | needs_input | not_verified
    message: str
    steps_done: int = 0
    verified: Optional[bool] = None
    details: list = field(default_factory=list)

    def text(self) -> str:
        return self.message + ("\n" + "\n".join(self.details) if self.details else "")


class StopRequested(Exception):
    pass


class StepFailed(Exception):
    def __init__(self, msg: str, rule: str = ""):
        super().__init__(msg)
        self.rule = rule


# ═════════════════════════════════════════════════════════════════════════════
#  The real desktop
# ═════════════════════════════════════════════════════════════════════════════
class DesktopDriver:
    """Windows. Uses JARVIS's own observer, screen reader, input and tool bus."""

    def find_window(self, process: str = "", title: str = "") -> Optional[dict]:
        from core import computer_observer as co
        process = (process or "").lower()
        wins = co.list_windows(visible_only=True, skip_system=True)
        fg = co.get_active_window()
        match = [w for w in wins if (not process or w.process_name.lower() == process) and (not title or title.lower() in w.title.lower())]
        match.sort(key=lambda w: (not (fg and w.hwnd == fg.hwnd), w.is_minimized))     # the front one first, minimised last
        return self._d(match[0] if match else None)

    @staticmethod
    def _d(w) -> Optional[dict]:
        if not w:
            return None
        return {"hwnd": w.hwnd, "process": w.process_name, "title": w.title, "class": w.class_name, "rect": tuple(w.rect), "pid": w.pid}

    def foreground(self) -> Optional[dict]:
        from core import computer_observer as co
        return self._d(co.get_active_window())

    def activate(self, hwnd: int) -> bool:
        from core import app_driver
        return app_driver.front(hwnd)

    def open_app(self, label: str) -> str:
        from core.tool_bus import BUS
        if BUS.has("open_app"):
            return BUS.run("open_app", {"app_name": label})
        from core import app_driver
        return str(app_driver.ensure_app(label))

    def controls(self, hwnd: int) -> list:
        from core import screen_reader as sr
        return sr._uia_controls(hwnd, budget=2.5, limit=500)

    def locate(self, hwnd: int, target: Target) -> Optional[tuple[int, int, str]]:
        """The control by meaning: UI Automation first, then visible text. None when it is not there."""
        from core import screen_reader as sr
        roles = [target.role] if target.role else None
        if target.automation_id and not re.search(r"\d{4,}", target.automation_id):      # long numbers are generated ids
            try:
                from pywinauto import Desktop
                spec = Desktop(backend="uia").window(handle=hwnd).child_window(
                    auto_id=target.automation_id, **({"control_type": target.role} if target.role else {}))
                if spec.exists(timeout=1.0):
                    r = spec.wrapper_object().rectangle()
                    if r.width() > 2 and r.height() > 2:
                        return (r.left + r.right) // 2, (r.top + r.bottom) // 2, "uia-id"
            except Exception:
                pass
        view = sr.perceive(hwnd, with_ocr=False, with_controls=True)
        if target.name:
            f = sr.find_control(view, target.name, roles=roles) or sr.find_control(view, target.name)
            if f:
                return f.x, f.y, "uia"
        label = target.text or target.name
        if label:
            view = sr.perceive(hwnd, with_ocr=True, with_controls=False)
            f = sr.find_text(view, label)
            if f:
                return f.x, f.y, "ocr"
        return None

    def focused(self) -> dict:
        try:
            from pywinauto.uia_defines import IUIA
            from core.skills.recorder import _element_dict
            return _element_dict(IUIA().iuia.GetFocusedElement())
        except Exception:
            return {}

    def click(self, x: int, y: int, button: str = "left", double: bool = False) -> None:
        from core import inputs
        if double:
            inputs.double_click(x, y)
        elif button == "right":
            inputs.right_click(x, y)
        else:
            inputs.click(x, y, button=button)

    def type_text(self, text: str) -> None:
        from core import inputs
        inputs.type_text(text)

    def press(self, keys: str) -> None:
        from core import inputs
        inputs.press(keys)

    def scroll(self, amount: int, x: Optional[int] = None, y: Optional[int] = None) -> None:
        from core import inputs
        inputs.scroll(amount, x, y)

    def mouse_pos(self) -> tuple[int, int]:
        from core import inputs
        return inputs.position()

    def dialog(self, process: str) -> Optional[dict]:
        """A real dialog box (#32770 / TaskDialog) of this app, if one is open."""
        from core import computer_observer as co
        for w in co.list_windows(visible_only=True, skip_system=False):
            if w.class_name in ("#32770", "TaskDialog") and (not process or w.process_name.lower() == process.lower()):
                return self._d(w)
        return None

    def text_visible(self, hwnd: int, text: str) -> Optional[bool]:
        from core import screen_reader as sr
        view = sr.perceive(hwnd, with_ocr=True, with_controls=True)
        if not view.lines and not view.controls:
            return None
        return sr.find_text(view, text, min_score=0.8) is not None or sr.tokens_present(text, view.text())

    def screen_locked(self) -> bool:
        from core import screen_reader as sr
        return sr.is_locked()

    def stop_keys_down(self) -> bool:
        """Ctrl+Alt+X held right now (read directly, so it works even while Air Cursor owns the hotkey)."""
        try:
            import ctypes
            g = ctypes.windll.user32.GetAsyncKeyState
            return all(g(k) & 0x8000 for k in (0x11, 0x12, 0x58))
        except Exception:
            return False

    def sleep(self, s: float) -> None:
        time.sleep(s)


# ═════════════════════════════════════════════════════════════════════════════
#  Running
# ═════════════════════════════════════════════════════════════════════════════
class SkillRunner:
    def __init__(self, driver=None, progress=None, time_scale: float = 1.0):
        self.d = driver or DesktopDriver()
        self.progress = progress or (lambda msg: None)
        self.time_scale = time_scale            # tests run with 0: no real waiting
        self._last_mouse: Optional[tuple[int, int]] = None
        self.healed: list = []                   # (step id, taught name, name found instead) during this run
        self.heal_note = ""

    # ── stop handling ──────────────────────────────────────────────────────
    def _check_stop(self, stop: threading.Event) -> None:
        if stop.is_set() or self.d.stop_keys_down():
            stop.set()
            raise StopRequested()
        if self._last_mouse is not None:
            try:
                x, y = self.d.mouse_pos()
            except Exception:
                return
            if abs(x - self._last_mouse[0]) > MOUSE_TAKEOVER_PX or abs(y - self._last_mouse[1]) > MOUSE_TAKEOVER_PX:
                stop.set()
                raise StepFailed("You moved the mouse, so I stopped and handed control back to you.", "user_moved_mouse")

    def _wait(self, seconds: float, stop: threading.Event) -> None:
        end = time.monotonic() + max(0.0, seconds) * self.time_scale
        while True:
            self._check_stop(stop)
            left = end - time.monotonic()
            if left <= 0:
                return
            self.d.sleep(min(0.1, left))

    # ── windows ────────────────────────────────────────────────────────────
    def _window_for(self, step: Step, sk: Skill, stop: threading.Event, open_if_missing: bool) -> dict:
        proc = (step.target.window_process if step.target and step.target.window_process else "") or (sk.application if step.kind != "focus" else "")
        fg = self.d.foreground()
        if fg and proc and (fg.get("process") or "").lower() == proc.lower():
            return fg                                # already there (this also keeps a Save dialog of the same app in front)
        w = self.d.find_window(proc)
        if w is None and open_if_missing:
            label = step.app or sk.app_label
            self.progress(f"Opening {label}…")
            out = str(self.d.open_app(label) or "")
            timeout = float(step.expect.get("timeout", 15) or 15)
            end = time.monotonic() + timeout * self.time_scale
            w = self.d.find_window(proc)
            while w is None and time.monotonic() < end:
                self._wait(0.4, stop)
                w = self.d.find_window(proc)
            if w is None:
                raise StepFailed(f"I could not open {label} ({out[:120]}).", "app_missing")
        if w is None:
            raise StepFailed(f"{step.app or proc or 'The app'} is not open, and this step expects it.", "unexpected_window")
        fg = self.d.foreground()
        if not fg or fg.get("hwnd") != w["hwnd"]:
            self.d.activate(w["hwnd"])
            self._wait(0.25, stop)
            fg = self.d.foreground()
            if not fg or fg.get("hwnd") != w["hwnd"]:
                raise StepFailed(f"I could not bring {step.app or w.get('process')} to the front.", "unexpected_window")
        return w

    def _expect(self, step: Step, stop: threading.Event) -> None:
        exp = step.expect or {}
        proc, title = (exp.get("window_process") or "").lower(), exp.get("window_title_contains") or ""
        if not title:
            return                                   # the process is checked before the next step anyway
        timeout = float(exp.get("timeout", 6) or 6)
        end = time.monotonic() + timeout * self.time_scale
        while True:
            fg = self.d.foreground() or {}
            if (not proc or (fg.get("process") or "").lower() == proc) and title.lower() in (fg.get("title") or "").lower():
                return
            if time.monotonic() >= end:
                break
            self._wait(0.25, stop)
        raise StepFailed(f"After step {step.id} I expected the '{title}' window, but it did not appear.", "unexpected_window")

    def check_ui(self, sk: Skill, hwnd: int) -> Optional[str]:
        """Compare the control names in the window with the lesson's. Returns a reason when the app looks different."""
        known = {tuple(c) for c in sk.ui_signature or [] if isinstance(c, (list, tuple)) and len(c) == 2}
        if len(known) < 6:
            return None
        try:
            now = {(c.role, c.name[:60]) for c in self.d.controls(hwnd) if c.name}
        except Exception:
            return None
        if not now:
            return None
        overlap = len(known & now) / len(known)
        if overlap < UI_CHANGE_MIN_OVERLAP:
            return f"{sk.app_label} looks different from when I was taught (only {overlap:.0%} of its controls are the same)."
        return None

    def _heal(self, step: Step, w: dict):
        """Self-Healing Agent (optional): find the taught control under a new name. Never for irreversible steps."""
        self.heal_note = ""
        try:
            from core.self_healing import policies, skill_healing
            mode = policies.settings()["mode"]
        except Exception:
            return None
        if mode == "off":
            return None
        try:
            ctrls = self.d.controls(w["hwnd"])
        except Exception:
            ctrls = []
        hit, why = skill_healing.reacquire(ctrls, step.target, step.irreversible)
        self.heal_note = why
        if hit is None:
            return None
        if mode == "supervised" and not self._approve_heal(step, why):
            self.heal_note = "you did not approve using the renamed control"
            return None
        x, y, new_name = hit
        self.healed.append((step.id, step.target.name or step.target.text, new_name))
        self.progress(f"Self-healing: {why}")
        return x, y, "healed"

    def _approve_heal(self, step: Step, why: str) -> bool:
        from core import confirm
        return confirm.ask_and_wait(f"skillheal:{step.id}", "Use the renamed control?", why, always=True)

    # ── one step ───────────────────────────────────────────────────────────
    def _target_xy(self, step: Step, w: dict) -> tuple[int, int, str]:
        t = step.target
        if t is None:
            raise StepFailed(f"Step {step.id} has nothing to aim at.", "target_missing")
        if t.semantic:
            hit = self.d.locate(w["hwnd"], t)
            if hit:
                return hit
            healed = self._heal(step, w)
            if healed:
                return healed
            raise StepFailed(f"I could not find {t.describe()} in {step.app or w.get('process')}. The app may have changed, "
                             f"so I stopped instead of clicking blindly." + (f" ({self.heal_note})" if self.heal_note else ""), "target_missing")
        if t.allow_coordinates and t.rel_x >= 0:
            l, top, r, b = w["rect"]
            return int(l + (r - l) * t.rel_x), int(top + (b - top) * t.rel_y), "position"
        raise StepFailed(f"Step {step.id} has no way to find what it clicks.", "target_missing")

    def _do(self, step: Step, sk: Skill, stop: threading.Event) -> str:
        if step.kind == "specialist_reviews":
            import asyncio
            from core.prime.runtime import coordinator
            from core.prime.workflow import run_reviews
            from .schema import validate
            if sk.status != "approved" or validate(sk):
                raise StepFailed("This review workflow needs a valid approved skill.", "step_failed")
            receipt = asyncio.run(run_reviews(coordinator(), step.args["proposal"], step.args["objective"], stop))
            if receipt["status"] != "COMPLETED":
                raise StepFailed("The review workflow returned " + receipt["status"], "step_failed")
            return "Verified review receipts for task " + receipt["task_id"]
        if step.kind == "wait":
            self._wait(float(step.wait_after or 1.0), stop)
            return "waited"
        if step.kind == "tool":
            from core.tool_bus import BUS
            res = BUS.execute(step.tool, step.args)
            if not res.ok and res.finished:
                raise StepFailed(f"Step {step.id} ({step.tool}) did not work: {res.output[:160]}", "step_failed")
            return res.output[:120]
        w = self._window_for(step, sk, stop, open_if_missing=step.kind in ("launch", "focus"))
        if step.kind in ("launch", "focus"):
            return f"{w.get('process')} is in front"
        dlg = self.d.dialog(w.get("process", ""))
        if dlg and dlg.get("hwnd") != w.get("hwnd"):
            raise StepFailed(f"A dialog '{dlg.get('title', '')[:60]}' is open that was not part of the lesson, so I stopped.", "unexpected_dialog")
        if step.kind == "click":
            x, y, how = self._target_xy(step, w)
            self.d.click(x, y, button=step.button or "left", double=step.double)
            self._last_mouse = (x, y)
            return f"clicked ({how})"
        if step.kind == "type":
            if step.target and step.target.semantic:
                f = self.d.focused() or {}
                same = f and ((step.target.automation_id and f.get("automation_id") == step.target.automation_id)
                              or (step.target.name and (f.get("name") or "").lower() == step.target.name.lower()))
                if not same:
                    x, y, _how = self._target_xy(step, w)
                    self.d.click(x, y)
                    self._last_mouse = (x, y)
                    self._wait(0.2, stop)
            self.d.type_text(step.text)
            return f"typed {len(step.text)} characters"
        if step.kind == "key":
            self.d.press(step.keys)
            return f"pressed {step.keys}"
        if step.kind == "scroll":
            t = step.target
            x = y = None
            if t and t.rel_x >= 0:
                l, top, r, b = w["rect"]
                x, y = int(l + (r - l) * t.rel_x), int(top + (b - top) * t.rel_y)
                self._last_mouse = (x, y)
            self.d.scroll(int(step.amount or -3), x, y)
            return "scrolled"
        raise StepFailed(f"Step {step.id} is of an unknown kind '{step.kind}'.", "step_failed")

    # ── whole skill ────────────────────────────────────────────────────────
    def run(self, sk: Skill, values: dict, stop: Optional[threading.Event] = None, *, confirmed: bool = False) -> RunResult:
        stop = stop or threading.Event()
        self._last_mouse = None
        self.healed = []
        review_receipts = []
        missing = missing_values(sk, values or {})
        if missing:
            return RunResult(False, "needs_input", "To run '" + sk.name + "' I need: " + ", ".join(missing) + ".\n[ASK_USER] Ask the user for the missing values.")
        if sk.needs_confirmation() and not confirmed:
            return RunResult(False, "needs_input", f"'{sk.name}' has a step that cannot be undone, so it only runs after you confirm it.")
        vals = resolve_values(sk, values or {})
        try:
            if self.d.screen_locked():
                return RunResult(False, "failed", "The PC is locked, so I could not run the skill.")
        except Exception:
            pass
        done = 0
        rule_text = {r.get("when"): r.get("say") for r in sk.error_handling if isinstance(r, dict)}
        try:
            for raw in sk.steps:
                self._check_stop(stop)
                step = _filled(raw, vals)
                self.progress(f"Step {step.id}/{len(sk.steps)}: {_safe_desc(step, sk)}")
                if done == 1 and sk.ui_signature:        # the app is open now: does it still look like the lesson?
                    w = self.d.find_window(sk.application)
                    why = self.check_ui(sk, w["hwnd"]) if w else None
                    if why:
                        raise StepFailed(why + " I stopped instead of guessing.", "ui_changed")
                try:
                    outcome = self._do(step, sk, stop)
                    if step.kind == "specialist_reviews":
                        review_receipts.append(outcome)
                except StepFailed:
                    if step.optional:
                        continue
                    raise
                done += 1
                self._wait(float(step.wait_after if step.wait_after is not None else 0.4), stop)
                self._expect(step, stop)
        except StopRequested:
            return RunResult(False, "cancelled", f"Stopped on request after {done} of {len(sk.steps)} steps of '{sk.name}'.", done)
        except StepFailed as e:
            hint = rule_text.get(e.rule, "")
            msg = f"Could not finish '{sk.name}': {e}"
            if hint and hint not in msg and e.rule not in ("target_missing", "user_moved_mouse", "ui_changed"):
                msg += f" {hint}"
            if e.rule == "user_moved_mouse":
                return RunResult(False, "cancelled", f"Stopped on request: {e} ({done} of {len(sk.steps)} steps done.)", done)
            return RunResult(False, "failed", msg + f" ({done} of {len(sk.steps)} steps were done.)", done)
        if review_receipts and len(review_receipts) == len(sk.steps) and not sk.verification:
            return RunResult(True, "success", review_receipts[-1], done, True, review_receipts)
        return self._verify(sk, vals, done)

    def _verify(self, sk: Skill, vals: dict, done: int) -> RunResult:
        details, failed, unknown = [], [], []
        for cond in sk.verification:
            c = fill(cond, vals)
            typ, val = c.get("type"), str(c.get("value") or "")
            ok: Optional[bool]
            if typ == "window_process":
                w = self.d.find_window(val)
                ok = w is not None
            elif typ == "window_title_contains":
                fg = self.d.foreground() or {}
                ok = _loose_in(val, fg.get("title", ""))
            elif typ == "text_visible":
                w = self.d.find_window(sk.application)
                ok = self.d.text_visible(w["hwnd"], val) if w else None
            elif typ == "file_exists":
                from pathlib import Path
                ok = Path(val).expanduser().exists()
            else:
                ok = None
            label = f"{typ.replace('_', ' ')} {('' if typ == 'text_visible' else val)}".strip()
            if ok is True:
                details.append(f"✓ {label}")
            elif ok is False and not c.get("optional"):
                failed.append(label)
                details.append(f"✗ {label}")
            else:
                unknown.append(label)
                details.append(f"? {label} (could not check)" if ok is None else f"? {label} (not seen)")
        if failed:
            return RunResult(False, "failed", f"'{sk.name}' ran all {done} steps, but the result check failed: {', '.join(failed)}.", done, False, details)
        if not sk.verification or (unknown and not any(d.startswith("✓") for d in details)):
            return RunResult(True, "not_verified", f"Not verified: '{sk.name}' ran all {done} steps, but I could not confirm the result on screen.", done, None, details)
        return RunResult(True, "success", f"Done: '{sk.name}' ran all {done} steps and the result was checked.", done, True, details)


def _filled(step: Step, vals: dict) -> Step:
    import copy
    s = copy.deepcopy(step)
    s.text, s.keys = fill(s.text, vals), fill(s.keys, vals)
    s.args = fill(s.args, vals)
    if s.target:
        s.target.name, s.target.text = fill(s.target.name, vals), fill(s.target.text, vals)
    return s


def _safe_desc(step: Step, sk: Skill) -> str:
    """Progress lines never show secret values."""
    d = step.description
    for p in sk.parameters:
        if p.sensitive:
            d = d.replace("{" + p.name + "}", "••••")
    return d


def _loose_in(needle: str, hay: str) -> bool:
    n = re.sub(r"\.\w{1,4}$", "", (needle or "").strip().lower())
    return bool(n) and n in (hay or "").lower()
