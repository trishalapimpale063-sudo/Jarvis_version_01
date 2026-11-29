"""
integrations/connectors/gmail.py — Gmail through the Gmail API (OAuth 2.0, desktop app). Not browser navigation.

Set up once (Google Cloud Console): create a project, enable the Gmail API, OAuth consent screen (External, add yourself
as a test user), Credentials → Create OAuth client ID → "Desktop app". Paste its client ID and client secret here.
(Google's desktop clients carry a client secret that is not truly secret; it is still kept in the vault.)

Permissions are asked for step by step, smallest first:
    connect      gmail.readonly          read, search, labels, message details
    "drafts"     + gmail.compose         create drafts; sending asks you on screen every time ("send" also needs this)
    "send"       + gmail.compose
    "organize"   + gmail.modify          archive and move to trash (asks you every time)
"""
from __future__ import annotations

import base64
from email.message import EmailMessage

import requests

from integrations import oauth_manager as oauth
from integrations.base_connector import BaseConnector, Field, ToolSpec, params

API = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE_READ = "https://www.googleapis.com/auth/gmail.readonly"
SCOPE_COMPOSE = "https://www.googleapis.com/auth/gmail.compose"
SCOPE_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
FEATURE_SCOPES = {"drafts": [SCOPE_COMPOSE], "send": [SCOPE_COMPOSE], "organize": [SCOPE_MODIFY]}


def _header(msg: dict, name: str) -> str:
    for h in (msg.get("payload") or {}).get("headers") or []:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _body_text(part: dict) -> str:
    if part.get("mimeType") == "text/plain" and (part.get("body") or {}).get("data"):
        return base64.urlsafe_b64decode(part["body"]["data"] + "==").decode("utf-8", "replace")
    for p in part.get("parts") or []:
        t = _body_text(p)
        if t:
            return t
    return ""


class GmailConnector(BaseConnector):
    id = "gmail"
    name = "Gmail"
    category = "Email and Productivity"
    icon = "📧"
    description = "Your Gmail through Google's official Gmail API: read, search, drafts; sending and deleting only when you allow it."
    auth_kind = "oauth"
    fields = [Field("client_id", "OAuth client ID (Desktop app)"),
              Field("client_secret", "OAuth client secret", secret=True)]
    features = {"drafts": "Create drafts", "send": "Send e-mail (asks you every time)",
                "organize": "Archive and move to trash (asks you every time)"}
    docs = "console.cloud.google.com → APIs & Services → Credentials → OAuth client ID → Desktop app"

    # ── auth ──────────────────────────────────────────────────────────────────────────────────────────────────
    def _scopes(self, extra: list[str] | None = None) -> list[str]:
        s = [SCOPE_READ]
        for f in sorted(self.enabled_features()):
            s += FEATURE_SCOPES.get(f, [])
        return list(dict.fromkeys(s + list(extra or [])))

    def _authorize(self, scopes: list[str]) -> dict:
        sec = self.secrets()
        tok = oauth.authorize(oauth.GOOGLE, self.settings.get("client_id", ""), scopes, client_secret=sec.get("client_secret", ""))
        self.save_secrets(token=tok)
        return tok

    def _token(self) -> dict:
        sec = self.secrets()
        tok = sec.get("token") or {}
        if not tok:
            raise oauth.OAuthError("not signed in: press Connect")
        return oauth.fresh(oauth.GOOGLE, self.settings.get("client_id", ""), tok, client_secret=sec.get("client_secret", ""),
                           save=lambda t: self.save_secrets(token=t))

    def connect(self, interactive: bool = True) -> tuple[bool, str]:
        if not self.configured():
            return False, "Paste the OAuth client ID and client secret first."
        tok = self.secrets().get("token") or {}
        if not tok or not oauth.has_scopes(tok, self._scopes()):
            if not interactive:
                return False, "Google sign-in is needed: press Connect."
            self._authorize(self._scopes())
        return self.test_connection()

    def enable_feature(self, feature: str) -> tuple[bool, str]:
        if feature not in self.features:
            return False, f"Gmail has no permission called {feature}."
        need = self._scopes(FEATURE_SCOPES[feature])
        tok = self.secrets().get("token") or {}
        if not oauth.has_scopes(tok, need):
            self._authorize(need)                       # Google shows only the new permission (include_granted_scopes)
        return super().enable_feature(feature)

    def disconnect(self) -> str:
        tok = self.secrets().get("token") or {}
        revoked = oauth.revoke(oauth.GOOGLE, tok) if tok else False
        super().disconnect()
        return "Gmail disconnected" + (": Google revoked JARVIS's access" if revoked else "") + "; its tokens were deleted from this PC."

    # ── API ───────────────────────────────────────────────────────────────────────────────────────────────────
    def _req(self, method: str, path: str, **kw):
        tok = self._token()
        return requests.request(method, f"{API}/{path}", headers={"Authorization": f"Bearer {tok['access_token']}"},
                                timeout=(8, 30), **kw)

    def test_connection(self) -> tuple[bool, str]:
        try:
            r = self._req("GET", "profile")
        except oauth.OAuthError as e:
            return False, f"Gmail: {e}."
        except requests.RequestException as e:
            return False, f"Could not reach Gmail ({type(e).__name__})."
        if r.status_code != 200:
            return False, self.http_error("Gmail", r)
        p = r.json()
        addr = p.get("emailAddress", "")
        shown = (addr[:2] + "…@" + addr.split("@")[-1]) if "@" in addr else "your account"
        return True, f"Signed in to Gmail as {shown} ({p.get('messagesTotal', '?')} messages)."

    def search(self, a: dict) -> str:
        q, n = str(a.get("query") or "in:inbox"), max(1, min(20, int(a.get("max_results") or 8)))
        r = self._req("GET", "messages", params={"q": q, "maxResults": n})
        if r.status_code != 200:
            return "Could not search Gmail: " + self.http_error("Gmail", r)
        ids = [m["id"] for m in r.json().get("messages") or []]
        if not ids:
            return f"No Gmail messages match '{q}'."
        rows = []
        for i, mid in enumerate(ids, 1):
            m = self._req("GET", f"messages/{mid}", params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]})
            if m.status_code == 200:
                d = m.json()
                rows.append(f"{i}. [{mid}] {_header(d, 'From')[:60]} — {_header(d, 'Subject')[:90]} ({_header(d, 'Date')[:25]})")
        return f"Gmail messages for '{q}':\n" + "\n".join(rows)

    def read(self, a: dict) -> str:
        r = self._req("GET", f"messages/{a['message_id']}", params={"format": "full"})
        if r.status_code != 200:
            return "Could not open that message: " + self.http_error("Gmail", r)
        d = r.json()
        body = _body_text(d.get("payload") or {}) or d.get("snippet", "")
        return (f"From: {_header(d, 'From')}\nTo: {_header(d, 'To')}\nDate: {_header(d, 'Date')}\nSubject: {_header(d, 'Subject')}\n"
                f"Labels: {', '.join(d.get('labelIds') or [])}\n\n{body[:6000]}")

    def labels(self, _a: dict) -> str:
        r = self._req("GET", "labels")
        if r.status_code != 200:
            return "Could not list labels: " + self.http_error("Gmail", r)
        return "Gmail labels: " + ", ".join(sorted(l.get("name", "") for l in r.json().get("labels") or []))

    @staticmethod
    def _raw(a: dict) -> str:
        msg = EmailMessage()
        msg["To"], msg["Subject"] = a["to"], a.get("subject", "")
        msg.set_content(a.get("body", ""))
        return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")

    def draft(self, a: dict) -> str:
        r = self._req("POST", "drafts", json={"message": {"raw": self._raw(a)}})
        if r.status_code not in (200, 201):
            return "Could not create the draft: " + self.http_error("Gmail", r)
        return f"Draft saved in Gmail (draft id {r.json().get('id', '?')}). Nothing was sent."

    def send(self, a: dict) -> str:
        r = self._req("POST", "messages/send", json={"raw": self._raw(a)})
        if r.status_code not in (200, 201):
            return "Not sent: " + self.http_error("Gmail", r)
        return f"Sent through Gmail to {a['to']} (message id {r.json().get('id', '?')})."

    def archive(self, a: dict) -> str:
        r = self._req("POST", f"messages/{a['message_id']}/modify", json={"removeLabelIds": ["INBOX"]})
        return "Archived (removed from the inbox, still in All Mail)." if r.status_code == 200 else "Not archived: " + self.http_error("Gmail", r)

    def trash(self, a: dict) -> str:
        r = self._req("POST", f"messages/{a['message_id']}/trash")
        return "Moved to Gmail's Trash (Gmail deletes it for good after 30 days)." if r.status_code == 200 else "Not moved: " + self.http_error("Gmail", r)

    def _tools(self) -> list[ToolSpec]:
        mid = {"message_id": ("STRING", "Gmail message id from gmail_search")}
        mail = {"to": ("STRING", "Recipient e-mail address"), "subject": ("STRING", "Subject"), "body": ("STRING", "Plain-text body")}
        return [
            ToolSpec("gmail_search", "Search the user's Gmail with Gmail search syntax (e.g. 'from:bob is:unread'). Lists ids, senders, subjects.",
                     params({"query": ("STRING", "Gmail search query"), "max_results": ("INTEGER", "1-20, default 8")}), self.search, 1),
            ToolSpec("gmail_read", "Read one Gmail message in full by its id.", params(mid, ["message_id"]), self.read, 1),
            ToolSpec("gmail_list_labels", "List the user's Gmail labels.", params({}), self.labels, 1),
            ToolSpec("gmail_create_draft", "Create a Gmail draft (does not send).", params(mail, ["to", "body"]), self.draft, 2,
                     feature="drafts"),
            ToolSpec("gmail_send", "Send an e-mail from the user's Gmail. Shows a confirmation first.", params(mail, ["to", "body"]),
                     self.send, 3, confirm=True, feature="send"),
            ToolSpec("gmail_archive", "Archive a Gmail message (remove it from the inbox). Asks first.", params(mid, ["message_id"]),
                     self.archive, 2, confirm=True, feature="organize"),
            ToolSpec("gmail_trash", "Move a Gmail message to Trash. Asks first.", params(mid, ["message_id"]), self.trash, 3,
                     confirm=True, feature="organize"),
        ]


CONNECTORS = [GmailConnector]
