"""
integrations/connectors/gmail_app_password.py — Gmail with an APP PASSWORD (IMAP to read, SMTP to send).

The easy way in, added 19 Nov 2026: the OAuth connector (gmail.py) needs a Google Cloud project and an OAuth client,
which is why Gmail was never connected. This one needs only:
    1. 2-Step Verification switched on for the Google account (myaccount.google.com/security);
    2. an app password from myaccount.google.com/apppasswords (16 letters, shown once) — not the normal password.
The app password is kept encrypted on this PC (DPAPI vault) and can be revoked any time on that same Google page.

Reading never marks mail as read (BODY.PEEK). Sending is off until you allow it, and every send asks you on screen first.
Standard library only (imaplib, smtplib, email).
"""
from __future__ import annotations

import email
import email.header
import email.utils
import imaplib
import re
import smtplib
import ssl
from email.message import EmailMessage

from integrations.base_connector import BaseConnector, Field, ToolSpec, params

IMAP_HOST, SMTP_HOST, SMTP_PORT = "imap.gmail.com", "smtp.gmail.com", 465
TIMEOUT = 25


def _decode(v: str) -> str:
    try:
        return str(email.header.make_header(email.header.decode_header(v or "")))
    except Exception:
        return v or ""


def _text(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                try:
                    return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                except Exception:
                    continue
        return ""
    try:
        return msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", "replace")
    except Exception:
        return str(msg.get_payload())


class GmailAppPasswordConnector(BaseConnector):
    id = "gmail_app_password"
    name = "Gmail (app password)"
    category = "Email and Productivity"
    icon = "✉"
    description = ("Gmail without any developer setup: your address plus a 16-letter app password from your Google account. "
                   "Read and search; sending only when you allow it, and it asks every time.")
    auth_kind = "token"
    fields = [Field("address", "Gmail address"),
              Field("app_password", "App password (16 letters, from myaccount.google.com/apppasswords)", secret=True)]
    features = {"send": "Send e-mail (asks you every time)"}
    docs = "Turn on 2-Step Verification, then myaccount.google.com/apppasswords → create one for 'JARVIS'."

    # ── connections (hooks the tests replace) ──────────────────────────────────────────────────────────────────
    def _imap(self) -> imaplib.IMAP4_SSL:
        box = imaplib.IMAP4_SSL(IMAP_HOST, timeout=TIMEOUT, ssl_context=ssl.create_default_context())
        box.login(self.settings.get("address", ""), re.sub(r"\s+", "", self.secrets().get("app_password", "")))
        return box

    def _smtp(self) -> smtplib.SMTP_SSL:
        s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=TIMEOUT, context=ssl.create_default_context())
        s.login(self.settings.get("address", ""), re.sub(r"\s+", "", self.secrets().get("app_password", "")))
        return s

    @staticmethod
    def _why(e: Exception) -> str:
        t = str(e)
        if "Application-specific password required" in t or "InvalidSecondFactor" in t:
            return "Google wants an APP password here, not your normal password (myaccount.google.com/apppasswords)."
        if "AUTHENTICATIONFAILED" in t.upper() or "Invalid credentials" in t or "535" in t:
            return "Google rejected the address or app password. Create a new app password and paste it exactly."
        if "IMAP access is disabled" in t or "disabled" in t.lower():
            return "IMAP is switched off for this account (Gmail → Settings → Forwarding and POP/IMAP → Enable IMAP)."
        return f"{type(e).__name__}: {t[:160]}"

    def test_connection(self) -> tuple[bool, str]:
        try:
            box = self._imap()
        except Exception as e:
            return False, "Gmail sign-in failed: " + self._why(e)
        try:
            typ, data = box.select("INBOX", readonly=True)
            count = int(data[0]) if typ == "OK" and data and data[0] else 0
        finally:
            try:
                box.logout()
            except Exception:
                pass
        addr = self.settings.get("address", "")
        shown = (addr[:2] + "…@" + addr.split("@")[-1]) if "@" in addr else "your account"
        return True, f"Signed in to Gmail as {shown} ({count} messages in the inbox)."

    # ── tools ──────────────────────────────────────────────────────────────────────────────────────────────────
    def search(self, a: dict) -> str:
        q = str(a.get("query") or "in:inbox").replace('"', "")
        n = max(1, min(20, int(a.get("max_results") or 8)))
        box = self._imap()
        try:
            box.select('"[Gmail]/All Mail"', readonly=True)
            typ, data = box.uid("SEARCH", "X-GM-RAW", f'"{q}"')
            uids = (data[0] or b"").split()[-n:][::-1] if typ == "OK" else []
            rows = []
            for i, uid in enumerate(uids, 1):
                typ, msg = box.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
                if typ == "OK" and msg and isinstance(msg[0], tuple):
                    h = email.message_from_bytes(msg[0][1])
                    rows.append(f"{i}. [{uid.decode()}] {_decode(h.get('From', ''))[:60]} — {_decode(h.get('Subject', ''))[:90]} "
                                f"({str(h.get('Date', ''))[:25]})")
        finally:
            box.logout()
        return (f"Gmail messages for '{q}':\n" + "\n".join(rows)) if rows else f"No Gmail messages match '{q}'."

    def read(self, a: dict) -> str:
        box = self._imap()
        try:
            box.select('"[Gmail]/All Mail"', readonly=True)
            typ, msg = box.uid("FETCH", str(a["message_id"]), "(BODY.PEEK[])")
            if typ != "OK" or not msg or not isinstance(msg[0], tuple):
                return "Could not open that message: it was not found."
            m = email.message_from_bytes(msg[0][1])
        finally:
            box.logout()
        return (f"From: {_decode(m.get('From', ''))}\nTo: {_decode(m.get('To', ''))}\nDate: {m.get('Date', '')}\n"
                f"Subject: {_decode(m.get('Subject', ''))}\n\n{_text(m)[:6000]}")

    def send(self, a: dict) -> str:
        to = str(a["to"]).strip()
        if not re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", to):
            return f"Not sent: '{to}' is not one full e-mail address."
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.settings.get("address", ""), to, a.get("subject", "")
        msg["Date"], msg["Message-ID"] = email.utils.formatdate(localtime=True), email.utils.make_msgid()
        msg.set_content(a.get("body", ""))
        s = self._smtp()
        try:
            refused = s.send_message(msg)
        finally:
            try:
                s.quit()
            except Exception:
                pass
        if refused:
            return f"Not sent: Gmail refused {', '.join(refused)}."
        return f"Sent through Gmail to {to}. A copy is in your Sent folder."

    def _tools(self) -> list[ToolSpec]:
        mail = {"to": ("STRING", "One recipient e-mail address"), "subject": ("STRING", "Subject"), "body": ("STRING", "Plain-text body")}
        return [
            ToolSpec("gmail_app_search", "Search the user's Gmail (app-password connection) with Gmail search syntax, e.g. "
                     "'from:bob is:unread'. Lists ids, senders, subjects.",
                     params({"query": ("STRING", "Gmail search query"), "max_results": ("INTEGER", "1-20, default 8")}), self.search, 1),
            ToolSpec("gmail_app_read", "Read one Gmail message (app-password connection) by its id from gmail_app_search. Does not mark it read.",
                     params({"message_id": ("STRING", "Message id from gmail_app_search")}, ["message_id"]), self.read, 1),
            ToolSpec("gmail_app_send", "Send an e-mail from the user's Gmail (app-password connection). Shows a confirmation first.",
                     params(mail, ["to", "body"]), self.send, 3, confirm=True, feature="send"),
        ]


CONNECTORS = [GmailAppPasswordConnector]
