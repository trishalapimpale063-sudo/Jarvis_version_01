"""Gmail with an app password (integrations/connectors/gmail_app_password.py). IMAP and SMTP are faked: nothing is sent."""
from __future__ import annotations

import pytest

from integrations import base_connector as bc
from integrations.connectors import gmail_app_password as gap
from integrations.credential_vault import CredentialVault
from integrations.integration_registry import IntegrationRegistry

RAW = (b"From: Bob <bob@example.com>\r\nTo: me@gmail.com\r\nSubject: Lunch\r\nDate: Wed, 19 Nov 2026 10:00:00 +0530\r\n"
       b"Content-Type: text/plain; charset=utf-8\r\n\r\nSee you at 1.\r\n")


class FakeIMAP:
    def __init__(self, ok=True):
        self.ok, self.flags_changed = ok, False

    def login(self, user, pw):
        if not self.ok:
            raise Exception("b'[AUTHENTICATIONFAILED] Invalid credentials (Failure)'")

    def select(self, box, readonly=False):
        assert readonly                                                  # never changes read/unread state
        return "OK", [b"42"]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b"7 9"]
        assert "PEEK" in args[1]                                         # reading never marks mail as read
        return "OK", [(b"x", RAW)]

    def logout(self):
        pass


class FakeSMTP:
    sent: list = []

    def login(self, u, p):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)
        return {}

    def quit(self):
        pass


@pytest.fixture
def reg(tmp_path):
    return IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"), connector_classes=[gap.GmailAppPasswordConnector],
                               reserved=lambda: set(), log=lambda m: None)


def test_wrong_password_is_explained_and_never_connected(reg, monkeypatch):
    monkeypatch.setattr(gap.GmailAppPasswordConnector, "_imap", lambda self: (_ for _ in ()).throw(
        Exception("[AUTHENTICATIONFAILED] Invalid credentials")))
    ok, msg = reg.connect("gmail_app_password", {"address": "me@gmail.com", "app_password": "abcd efgh ijkl mnop"})
    assert not ok and "rejected" in msg and reg.status("gmail_app_password") == bc.ERROR and reg.names() == set()
    assert "abcd" not in msg


def test_connects_reads_without_marking_and_send_waits_for_a_yes(reg, monkeypatch):
    from core import confirm
    shown = []
    monkeypatch.setattr(confirm, "asks", lambda: False)
    confirm.bind(lambda t, d: shown.append(t), lambda: None)
    try:
        monkeypatch.setattr(gap.GmailAppPasswordConnector, "_imap", lambda self: FakeIMAP())
        monkeypatch.setattr(gap.GmailAppPasswordConnector, "_smtp", lambda self: FakeSMTP())
        ok, msg = reg.connect("gmail_app_password", {"address": "me@gmail.com", "app_password": "abcdefghijklmnop"})
        assert ok and "me…@gmail.com" in msg and "42 messages" in msg
        assert reg.names() == {"gmail_app_search", "gmail_app_read"}                  # sending is off until allowed
        assert "Lunch" in reg.run("gmail_app_search", {"query": "from:bob"})
        assert "See you at 1." in reg.run("gmail_app_read", {"message_id": "9"})
        reg.connectors["gmail_app_password"].enable_feature("send")
        out = reg.run("gmail_app_send", {"to": "friend@example.com", "subject": "Hi", "body": "test"})
        assert "[CONFIRMATION_PENDING]" in out and shown and FakeSMTP.sent == []       # nothing sent without a yes
        assert "not one full e-mail address" in reg.connectors["gmail_app_password"].send({"to": "bob", "body": "x"})
    finally:
        confirm.bind(None, None)
        confirm._pending = None
        confirm._waiting.clear()


def test_the_password_is_stored_encrypted_not_in_settings(reg, tmp_path, monkeypatch):
    monkeypatch.setattr(gap.GmailAppPasswordConnector, "_imap", lambda self: FakeIMAP())
    reg.connect("gmail_app_password", {"address": "me@gmail.com", "app_password": "abcdefghijklmnop"})
    assert "abcdefghijklmnop" not in (tmp_path / "i.json").read_text(encoding="utf-8")
    assert b"abcdefghijklmnop" not in (tmp_path / "v" / "gmail_app_password.bin").read_bytes()


def test_outlook_desktop_check_never_starts_outlook(tmp_path, monkeypatch):
    """19 Nov 2026: starting Outlook to check it opened its 2010 setup wizard and the check hung."""
    from integrations.connectors import outlook
    reg = IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"), connector_classes=[outlook.OutlookDesktopConnector],
                              reserved=lambda: set(), log=lambda m: None)
    c = reg.connectors["outlook_desktop"]
    monkeypatch.setattr(c, "_registered", lambda: True)
    import win32com.client
    monkeypatch.setattr(win32com.client, "Dispatch", lambda *a: (_ for _ in ()).throw(AssertionError("must not start Outlook")))
    monkeypatch.setattr(win32com.client, "GetActiveObject", lambda *a: (_ for _ in ()).throw(Exception("not running")))
    ok, msg = reg.test("outlook_desktop")
    assert not ok and "not running" in msg and "does not start it" in msg
