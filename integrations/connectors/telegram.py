"""
integrations/connectors/telegram.py — a Telegram bot through the official Bot API.

A bot is not your personal Telegram account: it sends as the bot, and only to people or groups that have started a chat
with it. (Messages from your own account keep going through the existing send_message tool and the Telegram app.)
Create a bot with @BotFather, paste its token here, then send your bot any message so it can find your chat id.
"""
from __future__ import annotations

import requests

from integrations.base_connector import BaseConnector, Field, ToolSpec, params


class TelegramBotConnector(BaseConnector):
    id = "telegram_bot"
    name = "Telegram (bot)"
    category = "Communication"
    icon = "✈"
    description = "A Telegram bot you created with @BotFather: read what people send it, send replies (asks you first)."
    auth_kind = "token"
    fields = [Field("bot_token", "Bot token from @BotFather", secret=True)]
    native_tools = ["send_message (personal Telegram app)"]
    docs = "t.me/BotFather → /newbot"

    def _call(self, method: str, **payload):
        tok = self.secrets().get("bot_token", "")
        return requests.post(f"https://api.telegram.org/bot{tok}/{method}", json=payload or None, timeout=(8, 25))

    def test_connection(self) -> tuple[bool, str]:
        try:
            r = self._call("getMe")
        except requests.RequestException as e:
            return False, f"Could not reach Telegram ({type(e).__name__})."
        d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or not d.get("ok"):
            return False, self.http_error("Telegram", r)
        bot = d.get("result") or {}
        return True, f"Connected as bot @{bot.get('username', '?')}."

    def updates(self, a: dict) -> str:
        r = self._call("getUpdates", limit=max(1, min(50, int(a.get("limit") or 10))), timeout=0)
        if r.status_code != 200 or not r.json().get("ok"):
            return "Could not read the bot's messages: " + self.http_error("Telegram", r)
        rows = []
        for u in r.json().get("result") or []:
            m = u.get("message") or u.get("channel_post") or {}
            chat = m.get("chat") or {}
            who = chat.get("title") or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or "?"
            rows.append(f"chat {chat.get('id')} ({who}): {str(m.get('text', ''))[:200]}")
        return "Recent messages to the bot:\n" + "\n".join(rows[-20:]) if rows else "Nobody has written to the bot recently."

    def send(self, a: dict) -> str:
        r = self._call("sendMessage", chat_id=a["chat_id"], text=str(a["text"])[:4096])
        if r.status_code != 200 or not r.json().get("ok"):
            return "Not sent: " + self.http_error("Telegram", r)
        return f"Sent by the bot to chat {a['chat_id']}."

    def _tools(self) -> list[ToolSpec]:
        return [
            ToolSpec("telegram_bot_updates", "Read recent messages people sent to the user's Telegram BOT (with their chat ids).",
                     params({"limit": ("INTEGER", "How many, default 10")}), self.updates, 1),
            ToolSpec("telegram_bot_send", "Send a message AS THE TELEGRAM BOT to a chat id (not from the user's own account). Asks first.",
                     params({"chat_id": ("STRING", "Chat id from telegram_bot_updates"), "text": ("STRING", "Message")}, ["chat_id", "text"]),
                     self.send, 3, confirm=True),
        ]


CONNECTORS = [TelegramBotConnector]
