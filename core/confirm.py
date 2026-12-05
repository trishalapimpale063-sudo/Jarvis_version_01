"""
core/confirm.py — a confirmation the model cannot forge.

THE PROBLEM WITH THE OLD GATE
    computer_settings guarded shutdown and restart like this:

        confirmed = str(params.get("confirmed", "")).lower()
        if confirmed not in ("yes", "true", "1", "confirm"):
            return "Please confirm by calling again with confirmed=yes."

    `confirmed` is a tool parameter, which means the *model* writes it. Nothing
    stops it from sending confirmed=yes on the first call, and nothing checks
    that a human was ever involved. It is a convention, not a gate — and its
    coverage was two actions, so deleting files and switching off the WiFi the
    assistant is talking over went through with no gate at all.

THE DESIGN HERE
    The confirmation token is issued by the *interface*, never by the model:

      1. An action calls `request(...)` with a callable that does the real work.
      2. This module hands the UI a banner with CONFIRM / CANCEL and returns
         IMMEDIATELY with a sentence for the model to say out loud.
      3. If — and only if — the user presses CONFIRM (or types a yes into the
         chat box), `resolve()` runs the stored callable off the Qt thread.

    Nothing blocks. The model keeps talking while the banner is up.

    Requests wait their turn: a second one never replaces the first. The person
    is told what happened afterwards, and anything waiting on the outcome (a
    multi-step task parked at this step) is told too.

WHAT BELONGS HERE AND WHAT DOES NOT
    Only genuinely irreversible things. Anything that can be reversed should be
    done at once and pushed onto core/undo.py instead — undo is faster than a
    question, and an assistant that asks before every action is one nobody uses.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

# A pending confirmation is abandoned after this long. Chosen to outlast a
# normal "hang on, let me look at the screen" pause without leaving a live
# shutdown button sitting on the HUD for the rest of the day.
TIMEOUT_SECONDS = 90.0
MAX_WAITING = 5

OnDone = Callable[[bool, str], None]


@dataclass
class _Pending:
    key:     str
    title:   str
    detail:  str
    run:     Callable[[], str]
    at:      float
    on_done: Optional[OnDone] = None
    timer:   Optional[threading.Timer] = None
    cancelled: Optional[Callable[[], bool]] = None


_pending: Optional[_Pending] = None
_waiting: list[_Pending] = []
_lock = threading.Lock()
_local = threading.local()

# Set once at startup by main.py. Signature: (title, detail) -> None for show,
# and () -> None for hide. Both are marshalled onto the Qt thread by the UI.
_show_cb: Optional[Callable[[str, str], None]] = None
_hide_cb: Optional[Callable[[], None]] = None
_log_cb:  Optional[Callable[[str], None]] = None
_result_cb: Optional[Callable[[str, bool, str], None]] = None      # (title, carried out?, what happened)


def bind(show, hide, log=None, result=None) -> None:
    """Wire this module to the HUD. Called once from main.py at startup."""
    global _show_cb, _hide_cb, _log_cb, _result_cb
    _show_cb, _hide_cb, _log_cb, _result_cb = show, hide, log, result


def _log(msg: str) -> None:
    if _log_cb:
        try:
            _log_cb(msg)
        except Exception:
            pass


def set_continuation(fn: Optional[OnDone], cancelled: Optional[Callable[[], bool]] = None) -> None:
    """Whatever this thread parks next also calls `fn(carried_out, result)` when it is answered."""
    _local.on_done = fn
    _local.cancelled = cancelled


def report(title: str, accepted: bool, text: str) -> None:
    """Tell the person how something they were asked about turned out."""
    if _result_cb:
        try:
            _result_cb(title, accepted, text)
        except Exception as e:
            print(f"[Confirm] could not report the result: {e}")


def _message(title: str, queued: bool = False) -> str:
    return (
        f"[CONFIRMATION_PENDING] I have put a confirmation on screen for: {title}. "
        + ("It is waiting behind another one that must be answered first. " if queued else "")
        + "Say ONE short sentence in the user's own language telling them you need "
        "them to confirm it on the HUD before you do it. Do not claim it is done."
    )


def _arm(p: _Pending) -> None:
    p.at = time.monotonic()
    p.timer = threading.Timer(TIMEOUT_SECONDS, _expire, args=(p,))
    p.timer.daemon = True
    p.timer.start()


def asks() -> bool:
    """Whether actions wait for a click at all.

    Off by default since 12 Nov 2026: the user asked for commands (messages, shutdown, playing, running things)
    to be carried out straight away, with no card. "confirm_actions": true in config/api_keys.json brings the
    cards back. Checks that are not questions stay on either way: the chat header must show the right name
    before a message is typed, a whole drive is never deleted, and the same send is not repeated within a minute."""
    try:
        from memory.config_manager import get_pref
        return bool(get_pref("confirm_actions", False))
    except Exception:
        return False


def request(key: str, title: str, detail: str, run: Callable[[], str], on_done: Optional[OnDone] = None,
            always: bool = False, cancelled: Optional[Callable[[], bool]] = None) -> str:
    """Park an irreversible action behind the on-screen gate.

    Returns the sentence the tool should hand back to the model — phrased as an
    instruction so the assistant asks the user out loud in their own language,
    rather than reading an English string verbatim.

    When confirmations are off (the default), the action runs here and now and its own result is returned.
    always=True asks even then: used by learned desktop skills (core/skills), whose irreversible steps were inferred from a
    demonstration rather than written by hand, so the user explicitly asked for a yes before those run."""
    global _pending
    cancelled = cancelled or getattr(_local, "cancelled", None)
    if cancelled and cancelled():
        return "Cancelled. Nothing was done."

    if not asks() and not always:
        _log(f"SYS: {title.rstrip('?')} — doing it now")
        try:
            from core.tool_result import ToolResult
            return ToolResult.from_output("confirmation", run()).as_text()
        except Exception as e:
            print(f"[Confirm] {title} failed: {type(e).__name__}: {e}")
            return f"Could not finish it: {e}"

    if _show_cb is None:
        # No interface bound (headless, or a very early call). Refuse rather
        # than silently performing something irreversible.
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    on_done = on_done or getattr(_local, "on_done", None)
    item = _Pending(key=key, title=title, detail=detail, run=run, at=time.monotonic(), on_done=on_done,
                    cancelled=cancelled)
    queued = False
    with _lock:
        if _pending is not None and _pending.key == key:          # the same thing asked twice: one banner, one action
            if _pending.timer:
                _pending.timer.cancel()
            if on_done is None:
                item.on_done = _pending.on_done
            _pending = item
            _arm(item)
        elif _pending is None:
            _pending = item
            _arm(item)
        else:
            for i, w in enumerate(_waiting):
                if w.key == key:
                    _waiting[i] = item
                    return _message(title, queued=True)
            if len(_waiting) >= MAX_WAITING:
                return f"Too many confirmations are waiting, so I have not done '{title}'."
            _waiting.append(item)
            queued = True

    if queued:
        _log(f"SYS: Waiting behind another confirmation — {title}")
        return _message(title, queued=True)

    try:
        _show_cb(title, detail)
    except Exception as e:
        with _lock:
            if _pending is item:
                if item.timer:
                    item.timer.cancel()
                _pending = None
        return f"Could not ask for confirmation: {e}. Nothing was done."

    _log(f"SYS: Awaiting confirmation — {title}")
    return _message(title)


def _show_next() -> None:
    global _pending
    with _lock:
        if _pending is not None or not _waiting:
            return
        item = _waiting.pop(0)
        _pending = item
        _arm(item)
    if _show_cb:
        try:
            _show_cb(item.title, item.detail)
            _log(f"SYS: Awaiting confirmation — {item.title}")
        except Exception as e:
            print(f"[Confirm] could not show the next confirmation: {e}")


def _finish(p: _Pending, accepted: bool, text: str) -> None:
    if p.on_done is not None:
        try:
            p.on_done(accepted, text)
            return                       # whoever parked this reports the outcome of the whole job
        except Exception as e:
            print(f"[Confirm] continuation failed: {e}")
    report(p.title, accepted, text)


def _expire(p: _Pending) -> None:
    global _pending
    with _lock:
        if _pending is not p:
            return
        _pending = None
    if _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass
    _log(f"SYS: Confirmation expired — {p.title}")
    _finish(p, False, "Nobody confirmed it in time, so it was not done.")
    _show_next()


def resolve(accepted: bool) -> None:
    """Called by the UI when the user presses CONFIRM or CANCEL.

    Runs the stored callable on a worker thread — this is invoked from the Qt
    thread, and shutting the machine down from inside a button handler would
    freeze the interface on its way out."""
    global _pending

    with _lock:
        p, _pending = _pending, None
    if p is not None and p.timer:
        p.timer.cancel()

    if _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass

    if p is None:
        _show_next()
        return

    if time.monotonic() - p.at > TIMEOUT_SECONDS:
        _log(f"SYS: Confirmation expired — {p.title}")
        _finish(p, False, "Nobody confirmed it in time, so it was not done.")
        _show_next()
        return

    if not accepted:
        _log(f"SYS: Cancelled — {p.title}")
        _finish(p, False, "Cancelled. Nothing was done.")
        _show_next()
        return

    def _worker():
        try:
            if p.cancelled is not None and p.cancelled():
                _finish(p, False, "The task was stopped. Nothing was done.")
                return
            from core.tool_result import ToolResult
            result = ToolResult.from_output("confirmation", p.run()).as_text()
            _log(f"SYS: Confirmed — {p.title}. {result}")
            _finish(p, True, result)
        except Exception as e:
            _log(f"ERR: {p.title} failed — {e}")
            _finish(p, True, f"Could not finish it: {e}")
        finally:
            _show_next()

    threading.Thread(target=_worker, daemon=True,
                     name=f"confirm-{p.key}").start()


def ask_and_wait(key: str, title: str, detail: str, timeout: float = TIMEOUT_SECONDS + 5, always: bool = False) -> bool:
    """For a worker thread that cannot continue without an answer. Never call this from the Qt thread or the voice loop."""
    if not asks() and not always:
        _log(f"SYS: {title.rstrip('?')} — doing it now")
        return True
    answered = threading.Event()
    outcome = {"yes": False}

    def done(accepted: bool, _text: str) -> None:
        outcome["yes"] = accepted
        answered.set()

    msg = request(key, title, detail, run=lambda: "Allowed.", on_done=done, always=always)
    if "[CONFIRMATION_PENDING]" not in msg:
        return False
    return outcome["yes"] if answered.wait(timeout) else False


def pending_title() -> str:
    """'' when nothing is waiting. Lets an action avoid stacking two banners."""
    with _lock:
        if _pending is None:
            return ""
        if time.monotonic() - _pending.at > TIMEOUT_SECONDS:
            return ""
        return _pending.title
