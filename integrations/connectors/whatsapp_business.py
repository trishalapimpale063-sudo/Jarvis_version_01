"""
integrations/connectors/whatsapp_business.py — WhatsApp Business Platform (Cloud API). A DIFFERENT thing from the
personal WhatsApp desktop app: it sends from a business phone number registered in Meta Business, through Meta's API.

Needs (all from developers.facebook.com → your app → WhatsApp → API Setup):
    access token (secret)          a System User token with whatsapp_business_messaging permission
    phone number ID                the business number messages are sent from
    WhatsApp Business Account ID   the WABA that owns that number
    webhook verify token           only if you later receive messages through a webhook (not needed to send)

Free-form text can only be sent within 24 hours of the customer's last message; outside that window Meta requires an
approved template (whatsapp_business_send_template). Every send asks you on screen first.
"""
from __future__ import annotations

import requests

from integrations.base_connector import BaseConnector, Field, ToolSpec, params

GRAPH = "https://graph.facebook.com"


class WhatsAppBusinessConnector(BaseConnector):
    id = "whatsapp_business"
    name = "WhatsApp Business (Cloud API)"
    category = "Communication"
    icon = "🏢"
    description = "Send from a WhatsApp Business number through Meta's Cloud API. Not for your personal WhatsApp."
    auth_kind = "token"
    fields = [Field("access_token", "Access token", secret=True, help="System User token with whatsapp_business_messaging"),
              Field("phone_number_id", "Phone number ID"),
              Field("business_account_id", "WhatsApp Business Account ID"),
              Field("api_version", "Graph API version", required=False, default="v21.0"),
              Field("webhook_verify_token", "Webhook verify token (only for receiving)", secret=True, required=False)]
    docs = "developers.facebook.com/docs/whatsapp/cloud-api/get-started"

    def _get(self, path: str, **kw):
        s, sec = self.settings, self.secrets()
        return requests.get(f"{GRAPH}/{s.get('api_version') or 'v21.0'}/{path}",
                            headers={"Authorization": f"Bearer {sec.get('access_token', '')}"}, timeout=(8, 20), **kw)

    def _post(self, path: str, body: dict):
        s, sec = self.settings, self.secrets()
        return requests.post(f"{GRAPH}/{s.get('api_version') or 'v21.0'}/{path}", json=body,
                             headers={"Authorization": f"Bearer {sec.get('access_token', '')}"}, timeout=(8, 25))

    def test_connection(self) -> tuple[bool, str]:
        pid = self.settings.get("phone_number_id", "")
        try:
            r = self._get(pid, params={"fields": "display_phone_number,verified_name,quality_rating"})
        except requests.RequestException as e:
            return False, f"Could not reach Meta ({type(e).__name__})."
        if r.status_code != 200:
            return False, self.http_error("Meta", r)
        d = r.json()
        return True, f"Connected to business number {d.get('display_phone_number', '?')} ({d.get('verified_name', 'unverified name')})."

    def _send(self, to: str, payload: dict) -> str:
        to_digits = "".join(ch for ch in str(to) if ch.isdigit())
        if len(to_digits) < 8:
            return "Not sent: give the recipient's full number with country code, digits only."
        body = {"messaging_product": "whatsapp", "to": to_digits, **payload}
        try:
            r = self._post(f"{self.settings.get('phone_number_id', '')}/messages", body)
        except requests.RequestException as e:
            return f"Not sent: could not reach Meta ({type(e).__name__})."
        if r.status_code != 200:
            return "Not sent: " + self.http_error("Meta", r)
        mid = ((r.json().get("messages") or [{}])[0]).get("id", "")
        return f"Accepted by WhatsApp Business for delivery (message id {mid[:24]}). Delivery is reported later by Meta's webhook."

    def _tools(self) -> list[ToolSpec]:
        return [
            ToolSpec("whatsapp_business_send_text", "Send a text from the WhatsApp BUSINESS number (Cloud API) to a customer's "
                     "phone number. Only within 24 h of their last message. Not for the user's personal WhatsApp.",
                     params({"to": ("STRING", "Recipient number with country code, digits only"), "text": ("STRING", "Message text")},
                            ["to", "text"]),
                     lambda a: self._send(a["to"], {"type": "text", "text": {"body": str(a["text"])[:4096]}}),
                     level=3, confirm=True, timeout=40),
            ToolSpec("whatsapp_business_send_template", "Send an approved message template from the WhatsApp BUSINESS number.",
                     params({"to": ("STRING", "Recipient number with country code, digits only"),
                             "template": ("STRING", "Approved template name"), "language": ("STRING", "Language code, e.g. en_US")},
                            ["to", "template"]),
                     lambda a: self._send(a["to"], {"type": "template", "template": {
                         "name": a["template"], "language": {"code": a.get("language") or "en_US"}}}),
                     level=3, confirm=True, timeout=40),
        ]


CONNECTORS = [WhatsAppBusinessConnector]
