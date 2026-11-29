"""
core/app_state.py — is this app actually ready to be used?

Launching an app, navigating inside it, reading it and changing it are different things, and the first failure of most
automation is doing the third while the app is still doing the first. This answers one question from what is on screen.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from core import screen_reader as sr

_LOADING = re.compile(r"\b(loading|please wait|starting|connecting|syncing|updating|one moment|getting things ready)\b", re.I)
_LOGIN = re.compile(r"\b(sign in|log in|login|enter your password|scan (?:the )?qr code|link (?:a )?device|use whatsapp on your computer)\b", re.I)

NOT_RUNNING, MINIMIZED, LOCKED, LOADING, DIALOG, LOGIN_REQUIRED, READY = ("not_running", "minimized", "locked", "loading", "dialog", "login_required", "ready")


@dataclass
class AppState:
    state: str
    title: str = ""
    process: str = ""
    hwnd: int = 0
    detail: str = ""

    @property
    def ready(self) -> bool:
        return self.state == READY


def read_state(view: sr.View) -> tuple[str, str]:
    """Judge a window from one look at it (no input is sent)."""
    text = view.text(2500)
    lines = [ln.text for ln in view.lines]
    if len(lines) < 3 and not view.controls:
        return LOADING, "the window has almost nothing drawn yet"
    head = "\n".join(lines[:30])
    if len(lines) <= 12 and _LOADING.search(head):
        return LOADING, _LOADING.search(head).group(0)
    if len(lines) <= 45 and _LOGIN.search(text):
        return LOGIN_REQUIRED, _LOGIN.search(text).group(0)
    return READY, ""


def assess(app: str = "") -> AppState:
    """The state of an app (or of the user's current window) right now."""
    if sr.is_locked():
        return AppState(LOCKED, detail="the PC is locked")
    w = sr.target_window(app)
    if w is None:
        return AppState(NOT_RUNNING, detail=f"{app or 'no app'} is not open")
    if getattr(w, "is_minimized", False):
        return AppState(MINIMIZED, w.title, w.process_name, w.hwnd)
    try:
        from core import computer_observer as co
        dialog = co.detect_dialog_or_error(w.hwnd)
    except Exception:
        dialog = None
    if dialog:
        return AppState(DIALOG, w.title, w.process_name, w.hwnd, str(dialog.get("title") or dialog.get("message") or "")[:120])
    view = sr.perceive(w, with_controls=False)
    state, detail = read_state(view)
    return AppState(state, view.title or w.title, view.process or w.process_name, w.hwnd, detail)

