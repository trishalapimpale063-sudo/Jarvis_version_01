"""
integrations/connectors/instagram.py — Instagram, two separate ways (like WhatsApp):

    InstagramWebConnector    your PERSONAL account, through instagram.com in your browser. Meta offers no API for personal
                             accounts, so this is the only way. Direct messages keep going through the existing
                             send_message tool (platform "Instagram"), which opens instagram.com/direct and stops unless the
                             chat header shows the right person. This connector only checks, honestly, whether that can work:
                             is instagram.com open in a browser, and is it signed in (read from the page; "unknown" when it
                             cannot be seen). No credentials are asked for or stored.

    InstagramGraphConnector  a BUSINESS or CREATOR account, through Meta's official Instagram API (Instagram Login,
                             graph.instagram.com). Personal accounts cannot use it. Set-up: developers.facebook.com → your app →
                             Instagram → API setup with Instagram login → add your account → Generate token (long-lived,
                             60 days; JARVIS refreshes it). Permissions: instagram_business_basic, and for the optional
                             features instagram_business_manage_comments, instagram_business_manage_messages,
                             instagram_business_content_publish. Posting, replying and messaging ask you on screen every time.
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

import requests

from integrations.base_connector import BaseConnector, Field, ToolSpec, params, CONNECTED, UNVERIFIED

GRAPH = "https://graph.instagram.com"
_SIGNED_OUT = re.compile(r"\blog ?in\b.*\bsign ?up\b|\bsign ?up\b.*\blog ?in\b|phone number, username,? or email|forgot password", re.I | re.S)
_SIGNED_IN = re.compile(r"\b(?:your note|edit profile)\b|(?=.*\bmessages\b)(?=.*\bnotifications\b)", re.I | re.S)


def _instagram_page(controls) -> bool:
    for c in controls:
        if c.role not in ("Edit", "ComboBox") or "address" not in c.name.lower() or not c.value:
            continue
        value = c.value.strip()
        url = urlsplit(value if "://" in value else "https://" + value)
        return url.scheme == "https" and url.hostname in {"instagram.com", "www.instagram.com"}
    return False


class InstagramWebConnector(BaseConnector):
    id = "instagram_web"
    name = "Instagram (your account, web)"
    category = "Communication"
    icon = "📷"
    description = "Your personal Instagram through instagram.com in the browser. DMs use JARVIS's existing send_message tool."
    auth_kind = "app"
    fields = []
    native_tools = ["send_message (platform Instagram)", "open_app"]
    docs = "Sign in at instagram.com in Chrome or Edge once; JARVIS never sees your password."

    def configured(self) -> bool:
        return True

    def _window(self):
        try:
            from core import computer_observer as co
            return next((w for w in co.list_windows(visible_only=True, skip_system=False)
                         if "instagram" in w.title.lower() and any(b in w.process_name.lower() for b in ("chrome", "msedge", "firefox", "brave", "opera"))), None)
        except Exception:
            return None

    def _screen_text(self, w) -> str:
        try:
            from core.screen_reader import window_controls
            controls = window_controls(w.hwnd)
            if _instagram_page(controls):
                return "\n".join(c.name for c in controls if c.name)
            return ""
        except Exception:
            return ""

    def signed_in(self) -> tuple[str, str]:
        w = self._window()
        if w is None:
            return "unknown", "instagram.com is not open in a browser, so whether you are signed in cannot be seen"
        if getattr(w, "is_minimized", False):
            return "unknown", "the Instagram tab's window is minimised, so it cannot be read"
        text = self._screen_text(w)
        if _SIGNED_OUT.search(text):
            return "no", "instagram.com is open but shows the log-in page"
        if _SIGNED_IN.search(text):
            return "yes", "instagram.com is open and signed in"
        return "unknown", "instagram.com is open but the page could not be read"

    def test_connection(self) -> tuple[bool, str]:
        state, why = self.signed_in()
        self.connection_status = CONNECTED if state == "yes" else UNVERIFIED
        if state == "no":
            return False, why + ". Sign in there yourself (JARVIS never handles your password), then test again."
        return True, f"Instagram web: signed in {state} ({why}). Direct messages go through send_message with platform Instagram."

    def _tools(self) -> list[ToolSpec]:
        def status(_a: dict) -> str:
            ok, msg = self.test_connection()
            return msg if ok else f"Not ready: {msg}"
        return [ToolSpec("instagram_web_status", "Check whether instagram.com is open and signed in in the browser. To SEND an "
                         "Instagram DM from the user's own account use send_message with platform Instagram, not this.",
                         params({}), status, level=1, timeout=40)]

    def disconnect(self) -> str:
        return "Instagram (web) is no longer used as a connector. Nothing was stored for it; your browser sign-in is untouched."


class InstagramGraphConnector(BaseConnector):
    id = "instagram_graph"
    name = "Instagram (Business / Creator API)"
    category = "Communication"
    icon = "📸"
    description = ("Meta's official Instagram API for Business or Creator accounts: profile, posts, comments; replying, "
                   "messaging and publishing only when you allow them. Not for personal accounts.")
    auth_kind = "token"
    fields = [Field("access_token", "Instagram user access token (long-lived)", secret=True,
                    help="App dashboard → Instagram → API setup with Instagram login → Generate token"),
              Field("api_version", "API version", required=False, default="v21.0")]
    features = {"comments": "Reply to comments (asks you every time)",
                "messages": "Send direct messages (asks you every time; only within 24 h of their message)",
                "publish": "Publish photo posts (asks you every time)"}
    docs = "developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login"

    def _base(self) -> str:
        return f"{GRAPH}/{self.settings.get('api_version') or 'v21.0'}"

    def _token(self) -> str:
        sec = self.secrets()
        tok = sec.get("access_token", "")
        exp = float(sec.get("expires_at") or 0)
        if tok and exp and exp - time.time() < 10 * 86400:              # long-lived tokens last 60 days: renew in time
            try:
                r = requests.get(f"{GRAPH}/refresh_access_token", params={"grant_type": "ig_refresh_token", "access_token": tok},
                                 timeout=(8, 20))
                if r.status_code == 200 and r.json().get("access_token"):
                    d = r.json()
                    tok = d["access_token"]
                    self.save_secrets(access_token=tok, expires_at=time.time() + float(d.get("expires_in") or 5_184_000))
            except requests.RequestException:
                pass
        return tok

    def _get(self, path: str, **p):
        return requests.get(f"{self._base()}/{path}", params={**p, "access_token": self._token()}, timeout=(8, 25))

    def _post(self, path: str, **data):
        return requests.post(f"{self._base()}/{path}", data={**data, "access_token": self._token()}, timeout=(8, 40))

    def _me(self) -> dict:
        r = self._get("me", fields="user_id,username,account_type,media_count,followers_count")
        if r.status_code != 200:
            raise RuntimeError(self.http_error("Instagram", r))
        return r.json()

    def configure(self, values: dict) -> None:
        super().configure(values)
        if str(values.get("access_token") or "").strip():
            self.save_secrets(expires_at=time.time() + 50 * 86400)     # a freshly generated long-lived token

    def test_connection(self) -> tuple[bool, str]:
        try:
            me = self._me()
        except requests.RequestException as e:
            return False, f"Could not reach Instagram ({type(e).__name__})."
        except RuntimeError as e:
            return False, str(e)
        kind = str(me.get("account_type") or "").upper()
        if kind and kind not in ("BUSINESS", "MEDIA_CREATOR", "CREATOR"):
            return False, f"@{me.get('username')} is a {kind.lower()} account; this API only works with Business or Creator accounts."
        self.registry.update_state(self.id, settings={**self.settings, "ig_user_id": str(me.get("user_id") or me.get("id") or "")})
        return True, f"Connected to @{me.get('username', '?')} ({kind.lower() or 'professional'}; {me.get('media_count', '?')} posts)."

    # ── tools ─────────────────────────────────────────────────────────────────────────────────────────────────
    def profile(self, _a: dict) -> str:
        me = self._me()
        return f"@{me.get('username')} · {me.get('account_type', '')} · {me.get('media_count', '?')} posts · {me.get('followers_count', '?')} followers"

    def media(self, a: dict) -> str:
        r = self._get("me/media", fields="id,caption,media_type,permalink,timestamp,like_count,comments_count",
                      limit=max(1, min(25, int(a.get("limit") or 10))))
        if r.status_code != 200:
            return "Could not list posts: " + self.http_error("Instagram", r)
        rows = [f"[{m['id']}] {str(m.get('timestamp', ''))[:10]} {m.get('media_type', '')}: {str(m.get('caption') or '')[:80]} "
                f"(♥ {m.get('like_count', '?')}, 💬 {m.get('comments_count', '?')})" for m in r.json().get("data") or []]
        return "Recent posts:\n" + "\n".join(rows) if rows else "No posts yet."

    def comments(self, a: dict) -> str:
        r = self._get(f"{a['media_id']}/comments", fields="id,text,username,timestamp")
        if r.status_code != 200:
            return "Could not read comments: " + self.http_error("Instagram", r)
        rows = [f"[{c['id']}] @{c.get('username', '?')}: {str(c.get('text', ''))[:150]}" for c in r.json().get("data") or []]
        return "Comments:\n" + "\n".join(rows) if rows else "No comments on that post."

    def conversations(self, _a: dict) -> str:
        r = self._get("me/conversations", platform="instagram", fields="id,updated_time,participants")
        if r.status_code != 200:
            return "Could not read direct messages: " + self.http_error("Instagram", r)
        rows = []
        for c in r.json().get("data") or []:
            people = ", ".join(f"@{p.get('username', '?')} (id {p.get('id')})" for p in ((c.get("participants") or {}).get("data") or []))
            rows.append(f"[{c['id']}] {str(c.get('updated_time', ''))[:16]} {people}")
        return "Conversations:\n" + "\n".join(rows) if rows else "No conversations."

    def reply(self, a: dict) -> str:
        r = self._post(f"{a['comment_id']}/replies", message=str(a["text"])[:2200])
        return "Reply posted." if r.status_code == 200 else "Not posted: " + self.http_error("Instagram", r)

    def message(self, a: dict) -> str:
        me = self.settings.get("ig_user_id") or "me"
        r = requests.post(f"{self._base()}/{me}/messages", json={"recipient": {"id": str(a["recipient_id"])},
                                                               "message": {"text": str(a["text"])[:1000]}},
                          headers={"Authorization": f"Bearer {self._token()}"}, timeout=(8, 30))
        return "Message sent." if r.status_code == 200 else "Not sent: " + self.http_error("Instagram", r)

    def publish(self, a: dict) -> str:
        me = self.settings.get("ig_user_id") or "me"
        if not re.match(r"^https://", str(a.get("image_url") or "")):
            return "Not published: the image must be at a public https:// address (Instagram fetches it from there)."
        r = self._post(f"{me}/media", image_url=a["image_url"], caption=str(a.get("caption") or "")[:2200])
        if r.status_code != 200:
            return "Not published: " + self.http_error("Instagram", r)
        cid = r.json().get("id")
        r2 = self._post(f"{me}/media_publish", creation_id=cid)
        if r2.status_code != 200:
            return "Uploaded but not published: " + self.http_error("Instagram", r2)
        return f"Published on Instagram (post id {r2.json().get('id', '?')})."

    def _tools(self) -> list[ToolSpec]:
        return [
            ToolSpec("instagram_profile", "Show the connected Instagram Business/Creator profile (username, posts, followers).",
                     params({}), self.profile, 1),
            ToolSpec("instagram_list_media", "List recent posts of the connected Instagram Business/Creator account with likes and comments.",
                     params({"limit": ("INTEGER", "How many, default 10")}), self.media, 1),
            ToolSpec("instagram_read_comments", "Read the comments on one Instagram post.",
                     params({"media_id": ("STRING", "Post id from instagram_list_media")}, ["media_id"]), self.comments, 1),
            ToolSpec("instagram_list_conversations", "List direct-message conversations of the Instagram Business/Creator account.",
                     params({}), self.conversations, 1, feature="messages"),
            ToolSpec("instagram_reply_comment", "Publicly reply to a comment on the user's Instagram post. Asks first.",
                     params({"comment_id": ("STRING", "Comment id"), "text": ("STRING", "Reply text")}, ["comment_id", "text"]),
                     self.reply, 3, confirm=True, feature="comments"),
            ToolSpec("instagram_send_dm", "Send an Instagram direct message from the Business/Creator account (only to someone who "
                     "messaged it in the last 24 h). Asks first. For the user's personal account use send_message instead.",
                     params({"recipient_id": ("STRING", "Instagram-scoped user id from instagram_list_conversations"),
                             "text": ("STRING", "Message")}, ["recipient_id", "text"]),
                     self.message, 3, confirm=True, feature="messages"),
            ToolSpec("instagram_publish_photo", "Publish a photo post on the Business/Creator account from a public https image URL. Asks first.",
                     params({"image_url": ("STRING", "Public https:// URL of a JPEG"), "caption": ("STRING", "Caption")}, ["image_url"]),
                     self.publish, 3, confirm=True, feature="publish"),
        ]


CONNECTORS = [InstagramWebConnector, InstagramGraphConnector]
