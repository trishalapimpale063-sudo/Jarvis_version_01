"""WP-008: input that arrives from the phone can never answer a confirmation that is waiting on this PC.

core/confirm.py: only the on-screen CONFIRM button, or a yes typed into the desktop chat (source="chat"), resolves a
waiting action. The phone relay hands text to the brain as source="popup" (main.py, _process_dashboard_commands) or
injects it into the live voice session, which has no tool that resolves confirmations. These tests pin that contract
so a later refactor cannot quietly widen it."""
import asyncio
from types import SimpleNamespace
from unittest import mock

import pytest

from core import brain as brain_mod
from core import confirm


class _PastTheGate(Exception):
    """Raised by the first step after the confirmation check, so no model is ever called."""


@pytest.fixture
def waiting(monkeypatch):
    ran = []
    monkeypatch.setattr(confirm, "asks", lambda: True)                  # confirmations on, as the owner can choose
    confirm.bind(show=lambda title, detail: None, hide=lambda: None)
    confirm.request("wp008", "Delete the report folder?", "synthetic", lambda: ran.append("ran") or "deleted")
    assert confirm.pending_title() == "Delete the report folder?"
    yield ran
    if confirm.pending_title():
        confirm.resolve(False)


def _brain(monkeypatch):
    b = brain_mod.Brain(bus=mock.MagicMock(), ui=mock.MagicMock())
    monkeypatch.setattr(brain_mod.emotion, "detect_user_mood", mock.Mock(side_effect=_PastTheGate))
    return b


@pytest.mark.parametrize("reply", ["yes", "Yes please", "confirm", "go ahead", "haan", "no", "cancel"])
def test_a_phone_reply_leaves_the_confirmation_waiting(monkeypatch, waiting, reply):
    b = _brain(monkeypatch)
    with pytest.raises(_PastTheGate):                 # treated as an ordinary request, not as an answer
        b.handle(reply, source="popup")
    assert confirm.pending_title() == "Delete the report folder?" and waiting == []


def test_a_typed_yes_on_this_pc_still_confirms(monkeypatch, waiting):
    b = _brain(monkeypatch)
    assert b.handle("yes", source="chat").startswith("Confirmed")
    for _ in range(200):
        if waiting:
            break
        import time; time.sleep(0.01)
    assert waiting == ["ran"] and not confirm.pending_title()


def test_only_the_desktop_banner_and_typed_chat_can_resolve_a_confirmation():
    """Structural guard for the live-voice path: phone text injected into the voice session can only reach tools, so no
    tool, action, plugin or connector may call confirm.resolve. Allowed: core/brain.py (typed chat, source='chat') and
    ui.py (the CONFIRM/CANCEL banner)."""
    import re
    from pathlib import Path
    root = Path(brain_mod.__file__).resolve().parents[1]
    skip = {"tests", "backups", ".test-deps", "reports", "graphify-out", ".venv", "__pycache__"}
    pattern = re.compile(r"confirm\.resolve\(|from core\.confirm import[^\n]*\bresolve\b")
    callers = sorted(str(p.relative_to(root)).replace("\\", "/") for p in root.rglob("*.py")
                     if not skip.intersection(p.relative_to(root).parts) and pattern.search(p.read_text(encoding="utf-8", errors="ignore")))
    assert callers == ["core/brain.py", "ui.py"], callers


def test_the_phone_relay_uses_the_popup_source_when_voice_is_down(monkeypatch):
    import main
    j = main.JarvisLive.__new__(main.JarvisLive)
    calls = []

    class Queue:
        def __init__(self):
            self.items = ["yes"]

        async def get(self):
            if self.items:
                return self.items.pop()
            raise asyncio.CancelledError

    async def broadcast(_msg):
        return None

    j._dashboard = SimpleNamespace(_command_queue=Queue(), broadcast=broadcast)
    j.session = None
    j.ui = SimpleNamespace(write_log=lambda *_: None)
    j._brain = SimpleNamespace(handle=lambda text, source: calls.append((text, source)) or "ok")
    monkeypatch.setattr(main.asyncio, "sleep", mock.AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(j._process_dashboard_commands())
    assert calls == [("yes", "popup")]
