"""
integrations/connectors/whatsapp_desktop.py — the user's own WhatsApp on this PC (the desktop app), as a connector.

This does NOT re-implement anything. Sending stays in the existing send_message tool (actions/send_message.py +
core/app_driver.py: finds the chat, checks the header name, types, verifies the box, presses Enter once, confirms the
box cleared). This connector only reports, honestly, whether that path can work right now:

    installed?   the installed-app index (Start menu / Store apps) knows WhatsApp
    running?     a WhatsApp window is open
    signed in?   read from the open window's own text: the chat list / "Search or start a new chat" means signed in;
                 "Link with phone", "Scan the QR code" or "Log in" means not. When the window is closed or unreadable,
                 the signed-in state is reported as unknown, never guessed.

No credentials: personal WhatsApp has no API. For the separate business API see whatsapp_business.py.
"""
from __future__ import annotations

import re
import time

from integrations.base_connector import BaseConnector, ToolSpec, params, CONNECTED, UNVERIFIED

_SIGNED_IN = re.compile(r"search or start (?:a )?new chat|\bchats\b|archived|unread|new chat|communities|status", re.I)
_SIGNED_OUT = re.compile(r"link with phone|scan (?:the )?qr|log ?in with phone|use whatsapp on your computer|"
                         r"link (?:a )?device|get started|log in", re.I)


class WhatsAppDesktopConnector(BaseConnector):
    id = "whatsapp_desktop"
    name = "WhatsApp (desktop app)"
    category = "Communication"
    icon = "💬"
    description = "Your personal WhatsApp through the desktop app on this PC. Sending uses JARVIS's existing send_message tool."
    auth_kind = "app"
    fields = []
    native_tools = ["send_message"]
    docs = "Install WhatsApp from the Microsoft Store and link it to your phone once."

    # hooks the tests replace
    def _installed(self) -> bool:
        try:
            from core import app_index
            hits = app_index.INDEX.find("WhatsApp", limit=3)
            return any("whatsapp" in str(getattr(e, "name", e)).lower() and score >= 80 for score, e in hits)
        except Exception:
            return False

    def _window(self):
        try:
            from core import computer_observer as co
            return next((w for w in co.list_windows(visible_only=True, skip_system=False)
                         if "whatsapp" in w.process_name.lower() and w.title), None)
        except Exception:
            return None

    def _screen_text(self, w) -> str:
        try:
            from core import computer_observer as co, screen_reader as sr
            if getattr(co.get_active_window(), "hwnd", None) != w.hwnd:
                return "\n".join(c.name for c in sr.window_controls(w.hwnd) if c.name)
            view = sr.perceive(w.hwnd, with_ocr=True, with_controls=True)
            labels = [c.name for c in view.controls if c.name]
            if getattr(co.get_active_window(), "hwnd", None) == w.hwnd:
                labels.extend(line.text for line in view.lines)
            return "\n".join(labels)
        except Exception:
            return ""

    def configured(self) -> bool:
        return True

    def signed_in(self) -> tuple[str, str]:
        """-> ('yes' | 'no' | 'unknown', reason)."""
        w = self._window()
        if w is None:
            return "unknown", "WhatsApp is not open, so whether it is signed in cannot be seen"
        if getattr(w, "is_minimized", False):
            return "unknown", "WhatsApp is minimised, so its screen cannot be read"
        text = self._screen_text(w)
        for _ in range(4):                       # still on the "end-to-end encrypted" loading screen: give it a few seconds
            if _SIGNED_IN.search(text) or _SIGNED_OUT.search(text) or not re.search(r"encrypted|loading", text, re.I):
                break
            time.sleep(2.0)
            text = self._screen_text(w)
        if _SIGNED_OUT.search(text) and not re.search(r"search or start (?:a )?new chat", text, re.I):
            return "no", "WhatsApp is open but shows its sign-in / link-your-phone screen"
        if _SIGNED_IN.search(text):
            return "yes", "WhatsApp is open and shows the chat list"
        return "unknown", "bring WhatsApp to the front and check again so its chat list can be verified"

    def test_connection(self) -> tuple[bool, str]:
        w = self._window()
        if w is None and not self._installed():
            return False, "WhatsApp desktop is not installed on this PC (install it from the Microsoft Store)."
        state, why = self.signed_in()
        self.connection_status = CONNECTED if state == "yes" else UNVERIFIED
        if state == "no":
            return False, why + ". Link it with your phone, then test again."
        running = "running" if w is not None else "installed, not open"
        return True, f"WhatsApp desktop is {running}; signed in: {state} ({why}). Messages go through send_message."

    def _tools(self) -> list[ToolSpec]:
        def status(_args: dict) -> str:
            ok, msg = self.test_connection()
            return msg if ok else f"Not ready: {msg}"
        return [ToolSpec("whatsapp_desktop_status", "Check whether WhatsApp desktop is installed, open and signed in on this PC. "
                         "To SEND a WhatsApp message use send_message, not this.", params({}), status, level=1, timeout=30)]

    def disconnect(self) -> str:
        return "WhatsApp desktop is no longer used as a connector. Nothing was stored for it, and the app itself is untouched."


CONNECTORS = [WhatsAppDesktopConnector]
