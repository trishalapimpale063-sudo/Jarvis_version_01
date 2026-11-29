"""
integrations/connectors/outlook.py — Outlook, two separate ways:

    OutlookDesktopConnector   the Outlook app on this PC through COM. This is what JARVIS's existing email tools
                              (search_email, open_email, compose_email, send_email in actions/email_control.py) already
                              use; nothing is duplicated, the connector only checks that Outlook is really available.
    OutlookGraphConnector     Microsoft Graph (OAuth 2.0 + PKCE, delegated permissions only, no tenant-wide admin rights).
                              Works without the Outlook app, for Outlook.com and Microsoft 365 mailboxes.

Graph set-up once (portal.azure.com → App registrations → New): "Accounts in any organizational directory and personal
Microsoft accounts"; Authentication → add platform "Mobile and desktop applications" with redirect URI http://localhost;
"Allow public client flows" = Yes. Paste the Application (client) ID here. No client secret is needed or stored.

Permissions, smallest first:  connect: User.Read Mail.Read offline_access  ·  "drafts": + Mail.ReadWrite
"send": + Mail.Send (asks every time)  ·  "organize": + Mail.ReadWrite (move to Deleted Items, asks every time)
"""
from __future__ import annotations

import requests

from integrations import oauth_manager as oauth
from integrations.base_connector import BaseConnector, Field, ToolSpec, params

GRAPH = "https://graph.microsoft.com/v1.0/me"
BASE_SCOPES = ["offline_access", "User.Read", "Mail.Read"]
FEATURE_SCOPES = {"drafts": ["Mail.ReadWrite"], "send": ["Mail.Send"], "organize": ["Mail.ReadWrite"]}


class OutlookDesktopConnector(BaseConnector):
    id = "outlook_desktop"
    name = "Outlook (desktop app)"
    category = "Email and Productivity"
    icon = "📨"
    description = "The Outlook app on this PC, used by JARVIS's existing e-mail tools through COM."
    auth_kind = "app"
    native_tools = ["search_email", "open_email", "compose_email", "send_email"]
    docs = "Needs classic Outlook installed and signed in."

    def configured(self) -> bool:
        return True

    def _registered(self) -> bool:
        try:
            import winreg
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"Outlook.Application\CLSID"))
            return True
        except OSError:
            return False

    def _profile(self) -> str:
        """Ask an Outlook that is ALREADY RUNNING for its default store. Never starts Outlook: on this PC (19 Nov 2026)
        starting it opened the 'Outlook 2010 Startup' wizard and the COM call hung until it was closed by hand."""
        import threading
        box: dict = {}

        def work():
            import pythoncom
            pythoncom.CoInitialize()
            try:
                import win32com.client
                app = win32com.client.GetActiveObject("Outlook.Application")
                box["v"] = str(app.GetNamespace("MAPI").DefaultStore.DisplayName or "")
            except Exception as e:
                box["e"] = e
            finally:
                pythoncom.CoUninitialize()
        t = threading.Thread(target=work, daemon=True, name="outlook-check")
        t.start()
        t.join(10.0)
        if t.is_alive():
            raise TimeoutError("Outlook did not answer within 10 s (a dialog may be open in it)")
        if "e" in box:
            raise RuntimeError("not running")
        return box.get("v", "")

    def test_connection(self) -> tuple[bool, str]:
        if not self._registered():
            return False, "Classic Outlook is not installed (the new Outlook has no COM; use Outlook via Microsoft Graph instead)."
        try:
            store = self._profile()
        except TimeoutError as e:
            return False, f"{e}. Finish or close that dialog in Outlook, then test again."
        except Exception:
            return False, ("Outlook is not running, so it was not checked (JARVIS does not start it by itself). Open Outlook with "
                           "an e-mail account set up, then test again. On this PC Outlook asked to set up an account first.")
        shown = (store[:2] + "…@" + store.split("@")[-1]) if "@" in store else (store or "default profile")
        return True, f"Outlook is available ({shown}). E-mail tools: search_email, open_email, compose_email, send_email."

    def disconnect(self) -> str:
        return "Outlook desktop is no longer used as a connector. Nothing was stored for it, and Outlook itself is untouched."


class OutlookGraphConnector(BaseConnector):
    id = "outlook_graph"
    name = "Outlook (Microsoft Graph)"
    category = "Email and Productivity"
    icon = "☁"
    description = "Outlook.com / Microsoft 365 mail through Microsoft Graph: read, search, drafts; send and delete only when you allow it."
    auth_kind = "oauth"
    fields = [Field("client_id", "Application (client) ID"),
              Field("tenant", "Tenant (common, consumers, organizations or your tenant ID)", required=False, default="common")]
    features = {"drafts": "Create drafts", "send": "Send e-mail (asks you every time)",
                "organize": "Move mail to Deleted Items (asks you every time)"}
    docs = "portal.azure.com → App registrations → public client, redirect http://localhost"

    def _provider(self):
        return oauth.microsoft(self.settings.get("tenant") or "common")

    def _scopes(self, extra: list[str] | None = None) -> list[str]:
        s = list(BASE_SCOPES)
        for f in sorted(self.enabled_features()):
            s += FEATURE_SCOPES.get(f, [])
        return list(dict.fromkeys(s + list(extra or [])))

    def _authorize(self, scopes: list[str]) -> dict:
        tok = oauth.authorize(self._provider(), self.settings.get("client_id", ""), scopes)
        tok["scope"] = " ".join(dict.fromkeys(tok.get("scope", "").split() + scopes))
        self.save_secrets(token=tok)
        return tok

    def _token(self) -> dict:
        tok = self.secrets().get("token") or {}
        if not tok:
            raise oauth.OAuthError("not signed in: press Connect")
        return oauth.fresh(self._provider(), self.settings.get("client_id", ""), tok, save=lambda t: self.save_secrets(token=t))

    @staticmethod
    def _granted(tok: dict, needed: list[str]) -> bool:
        have = {s.lower().rsplit("/", 1)[-1] for s in str(tok.get("scope", "")).split()}
        return all(n.lower() in have for n in needed if n != "offline_access")

    def connect(self, interactive: bool = True) -> tuple[bool, str]:
        if not self.configured():
            return False, "Paste the Application (client) ID first."
        tok = self.secrets().get("token") or {}
        if not tok or not self._granted(tok, self._scopes()):
            if not interactive:
                return False, "Microsoft sign-in is needed: press Connect."
            self._authorize(self._scopes())
        return self.test_connection()

    def enable_feature(self, feature: str) -> tuple[bool, str]:
        if feature not in self.features:
            return False, f"Outlook has no permission called {feature}."
        need = self._scopes(FEATURE_SCOPES[feature])
        if not self._granted(self.secrets().get("token") or {}, need):
            self._authorize(need)
        return super().enable_feature(feature)

    def _req(self, method: str, path: str, **kw):
        tok = self._token()
        return requests.request(method, f"{GRAPH}{path}", headers={"Authorization": f"Bearer {tok['access_token']}"},
                                timeout=(8, 30), **kw)

    def test_connection(self) -> tuple[bool, str]:
        try:
            r = self._req("GET", "", params={"$select": "displayName,userPrincipalName"})
        except oauth.OAuthError as e:
            return False, f"Outlook (Graph): {e}."
        except requests.RequestException as e:
            return False, f"Could not reach Microsoft Graph ({type(e).__name__})."
        if r.status_code != 200:
            return False, self.http_error("Microsoft Graph", r)
        upn = r.json().get("userPrincipalName", "")
        shown = (upn[:2] + "…@" + upn.split("@")[-1]) if "@" in upn else "your account"
        return True, f"Signed in to Microsoft Graph as {shown}."

    @staticmethod
    def _row(i: int, m: dict) -> str:
        frm = ((m.get("from") or {}).get("emailAddress") or {}).get("address", "")
        return f"{i}. [{m.get('id', '')[:120]}] {frm[:60]} — {m.get('subject', '')[:90]} ({str(m.get('receivedDateTime', ''))[:16]})"

    def search(self, a: dict) -> str:
        n = max(1, min(20, int(a.get("max_results") or 8)))
        q = str(a.get("query") or "").replace('"', "")
        p = {"$top": n, "$select": "id,subject,from,receivedDateTime"}
        if q:
            p["$search"] = f'"{q}"'
        else:
            p["$orderby"] = "receivedDateTime desc"
        r = self._req("GET", "/messages", params=p)
        if r.status_code != 200:
            return "Could not search Outlook: " + self.http_error("Microsoft Graph", r)
        items = r.json().get("value") or []
        if not items:
            return f"No Outlook messages match '{q}'." if q else "The mailbox is empty."
        return "Outlook messages:\n" + "\n".join(self._row(i, m) for i, m in enumerate(items, 1))

    def read(self, a: dict) -> str:
        r = self._req("GET", f"/messages/{a['message_id']}", params={"$select": "subject,from,toRecipients,receivedDateTime,body"})
        if r.status_code != 200:
            return "Could not open that message: " + self.http_error("Microsoft Graph", r)
        m = r.json()
        frm = ((m.get("from") or {}).get("emailAddress") or {}).get("address", "")
        body = (m.get("body") or {}).get("content", "")
        if (m.get("body") or {}).get("contentType") == "html":
            import re as _re
            body = _re.sub(r"<[^>]+>", " ", body)
        return f"From: {frm}\nDate: {m.get('receivedDateTime', '')}\nSubject: {m.get('subject', '')}\n\n{' '.join(body.split())[:6000]}"

    @staticmethod
    def _message(a: dict) -> dict:
        return {"subject": a.get("subject", ""), "body": {"contentType": "Text", "content": a.get("body", "")},
                "toRecipients": [{"emailAddress": {"address": x.strip()}} for x in str(a["to"]).split(",") if x.strip()]}

    def draft(self, a: dict) -> str:
        r = self._req("POST", "/messages", json=self._message(a))
        if r.status_code not in (200, 201):
            return "Could not create the draft: " + self.http_error("Microsoft Graph", r)
        return "Draft saved in Outlook's Drafts folder. Nothing was sent."

    def send(self, a: dict) -> str:
        r = self._req("POST", "/sendMail", json={"message": self._message(a), "saveToSentItems": True})
        if r.status_code != 202:
            return "Not sent: " + self.http_error("Microsoft Graph", r)
        return f"Sent through Outlook to {a['to']} (Microsoft accepted it; a copy is in Sent Items)."

    def delete(self, a: dict) -> str:
        r = self._req("POST", f"/messages/{a['message_id']}/move", json={"destinationId": "deleteditems"})
        return "Moved to Deleted Items." if r.status_code in (200, 201) else "Not moved: " + self.http_error("Microsoft Graph", r)

    def disconnect(self) -> str:
        super().disconnect()
        return ("Outlook (Graph) disconnected; its tokens were deleted from this PC. To remove the app's access entirely, "
                "visit account.microsoft.com → Privacy → Apps and services.")

    def _tools(self) -> list[ToolSpec]:
        mid = {"message_id": ("STRING", "Message id from outlook_mail_search")}
        mail = {"to": ("STRING", "Recipient address(es), comma separated"), "subject": ("STRING", "Subject"), "body": ("STRING", "Plain-text body")}
        return [
            ToolSpec("outlook_mail_search", "Search Outlook.com / Microsoft 365 mail through Microsoft Graph (empty query = newest).",
                     params({"query": ("STRING", "Words to search for"), "max_results": ("INTEGER", "1-20, default 8")}), self.search, 1),
            ToolSpec("outlook_mail_read", "Read one Outlook (Graph) message by id.", params(mid, ["message_id"]), self.read, 1),
            ToolSpec("outlook_mail_create_draft", "Create an Outlook draft through Graph (does not send).", params(mail, ["to", "body"]),
                     self.draft, 2, feature="drafts"),
            ToolSpec("outlook_mail_send", "Send an e-mail through Outlook (Graph). Shows a confirmation first.", params(mail, ["to", "body"]),
                     self.send, 3, confirm=True, feature="send"),
            ToolSpec("outlook_mail_delete", "Move an Outlook (Graph) message to Deleted Items. Asks first.", params(mid, ["message_id"]),
                     self.delete, 3, confirm=True, feature="organize"),
        ]


CONNECTORS = [OutlookDesktopConnector, OutlookGraphConnector]
