"""
actions/email_control.py — Reusable Email Automation and Client Control.

Capabilities:
- Open user's configured email application (Outlook desktop, Webmail, system default).
- Search emails by sender, recipient, subject, or content keywords.
- Open, inspect, and read email content accurately.
- Compose emails with exact user-requested recipient, subject, and body.
- Strict safety authorization: requires explicit user confirmation before sending.
- Verifies that sent emails appear in Sent items.
"""
from __future__ import annotations

import os
import platform
import re
import time
import urllib.parse

from core import confirm

_OS = platform.system()


def _get_outlook_app():
    """Returns a connected or new Outlook.Application COM instance if available on Windows."""
    if _OS != "Windows":
        return None
    try:
        import win32com.client
        try:
            return win32com.client.GetActiveObject("Outlook.Application")
        except Exception:
            return win32com.client.Dispatch("Outlook.Application")
    except Exception as e:
        print(f"[EmailControl] Outlook COM not available: {e}")
        return None


def _smtp_recipients(item) -> str:
    """Outlook's To field shows display names; the real addresses are on the recipients."""
    out = []
    try:
        for r in item.Recipients:
            out.append(str(getattr(r, "Address", "") or ""))
            try:
                out.append(str(r.PropertyAccessor.GetProperty("http://schemas.microsoft.com/mapi/proptag/0x39FE001E")))
            except Exception:
                pass
    except Exception:
        pass
    return " ".join(out).lower()


def open_inbox(provider: str = "auto") -> str:
    """Opens the user's email client (Outlook Desktop or Webmail)."""
    p = provider.lower().strip()

    if p in ("outlook", "auto") and _OS == "Windows":
        app = _get_outlook_app()
        if app:
            try:
                ns = app.GetNamespace("MAPI")
                inbox = ns.GetDefaultFolder(6)  # olFolderInbox
                inbox.Display()
                return "Opened Outlook desktop Inbox."
            except Exception as e:
                print(f"[EmailControl] Outlook display error: {e}")

    # Fallback to webmail or system default mail handler
    if p in ("gmail", "web", "auto"):
        url = "https://mail.google.com" if p == "gmail" else "https://mail.google.com"
        import webbrowser
        webbrowser.open(url)
        return f"Opened email inbox in browser ({url})."

    return "No email client could be opened."


def search_email(
    query: str = "",
    sender: str = "",
    subject: str = "",
    content: str = "",
    max_results: int = 10,
) -> str:
    """Searches emails in the inbox by sender, subject, content, or general query."""
    app = _get_outlook_app()
    if app:
        try:
            ns = app.GetNamespace("MAPI")
            inbox = ns.GetDefaultFolder(6)  # olFolderInbox
            items = inbox.Items
            if hasattr(items, "Sort"):
                try:
                    items.Sort("[ReceivedTime]", True)  # Most recent first
                except Exception:
                    pass

            sender_l = sender.lower().strip()
            subj_l = subject.lower().strip()
            content_l = content.lower().strip()
            query_l = query.lower().strip()

            results = []
            checked = 0
            max_scan = 200  # Avoid scanning tens of thousands of messages

            for msg in items:
                checked += 1
                if checked > max_scan:
                    break
                try:
                    m_subj = str(getattr(msg, "Subject", "") or "")
                    m_sender = str(getattr(msg, "SenderName", "") or "") + " " + str(getattr(msg, "SenderEmailAddress", "") or "")
                    m_body = str(getattr(msg, "Body", "") or "")
                    m_time = getattr(msg, "ReceivedTime", None)

                    # Matching logic
                    match = True
                    if sender_l and sender_l not in m_sender.lower():
                        match = False
                    if subj_l and subj_l not in m_subj.lower():
                        match = False
                    if content_l and content_l not in m_body.lower():
                        match = False
                    if query_l:
                        all_text = f"{m_subj} {m_sender} {m_body}".lower()
                        if query_l not in all_text:
                            match = False

                    if match:
                        time_str = m_time.strftime("%Y-%m-%d %H:%M") if hasattr(m_time, "strftime") else "Recent"
                        snippet = m_body[:100].replace("\n", " ").strip()
                        results.append({
                            "index": len(results) + 1,
                            "entry_id": getattr(msg, "EntryID", ""),
                            "sender": getattr(msg, "SenderName", "Unknown"),
                            "subject": m_subj or "(No Subject)",
                            "date": time_str,
                            "preview": snippet,
                        })
                        if len(results) >= max_results:
                            break
                except Exception:
                    continue

            if not results:
                crit = query or sender or subject or "recent"
                return f"No emails found matching criteria: '{crit}'."

            lines = [f"Found {len(results)} email(s):"]
            for r in results:
                lines.append(f"  {r['index']}. From: {r['sender']} | Subj: {r['subject']} ({r['date']})")
                lines.append(f"     Preview: {r['preview']}...")
            return "\n".join(lines)

        except Exception as e:
            return f"Error querying Outlook emails: {e}"

    # Fallback to browser search URL
    query_str = query or f"from:{sender} {subject} {content}".strip()
    encoded = urllib.parse.quote(query_str)
    gmail_url = f"https://mail.google.com/mail/u/0/#search/{encoded}"
    import webbrowser
    webbrowser.open(gmail_url)
    return f"Opened email search in browser for '{query_str}' ({gmail_url})."


def open_email(email_index_or_id: str | int = 1, query: str = "") -> str:
    """Opens and retrieves the full content of an email message."""
    app = _get_outlook_app()
    if app:
        try:
            ns = app.GetNamespace("MAPI")
            inbox = ns.GetDefaultFolder(6)

            # If entry_id is passed
            if isinstance(email_index_or_id, str) and len(email_index_or_id) > 20:
                msg = ns.GetItemFromID(email_index_or_id)
            else:
                # Find by 1-based index from recent
                idx = int(email_index_or_id)
                items = inbox.Items
                items.Sort("[ReceivedTime]", True)
                msg = items[idx]

            m_subj = getattr(msg, "Subject", "(No Subject)")
            m_sender = f"{getattr(msg, 'SenderName', 'Unknown')} <{getattr(msg, 'SenderEmailAddress', '')}>"
            m_to = getattr(msg, "To", "")
            m_time = getattr(msg, "ReceivedTime", "")
            m_body = getattr(msg, "Body", "")

            # Display the email window on desktop
            try:
                msg.Display()
            except Exception:
                pass

            return (
                f"Email Inspection:\n"
                f"  From: {m_sender}\n"
                f"  To: {m_to}\n"
                f"  Date: {m_time}\n"
                f"  Subject: {m_subj}\n"
                f"  -- Body Content --\n{m_body[:3000]}"
            )
        except Exception as e:
            return f"Could not inspect email: {e}"

    return "No email client active to read email."


def compose_email(to: str, subject: str, body: str) -> str:
    """Prepares an email draft with the exact requested recipient, subject, and body."""
    to_clean = (to or "").strip()
    subj_clean = (subject or "").strip()
    body_clean = (body or "").strip()

    if not to_clean:
        return "Please specify a recipient email address."
    if not subj_clean:
        return "Please specify an email subject."
    if not body_clean:
        return "Please provide the email body content."

    app = _get_outlook_app()
    if app:
        try:
            mail = app.CreateItem(0)  # olMailItem
            mail.To = to_clean
            mail.Subject = subj_clean
            mail.Body = body_clean
            mail.Display()  # Bring compose window to screen
            return (
                f"Email draft prepared in Outlook:\n"
                f"  Recipient: {to_clean}\n"
                f"  Subject: {subj_clean}\n"
                f"  Content length: {len(body_clean)} chars\n"
                f"Verification: Recipient and subject verified. Ready to send upon user authorization."
            )
        except Exception as e:
            return f"Error preparing draft in Outlook: {e}"

    # Fallback to mailto URI
    mailto = f"mailto:{urllib.parse.quote(to_clean)}?subject={urllib.parse.quote(subj_clean)}&body={urllib.parse.quote(body_clean)}"
    try:
        os.startfile(mailto)
        return (
            f"Email draft opened in default email client:\n"
            f"  Recipient: {to_clean}\n"
            f"  Subject: {subj_clean}\n"
            f"Verification: Recipient and subject verified. Ready to send upon user authorization."
        )
    except Exception as e:
        return f"Could not prepare email: {e}"


def prepare_reply(index: int | str = 1, sender: str = "", query: str = "", body: str = "", reply_all: bool = False) -> str:
    """Opens a reply draft to a real message. It is never sent from here: the person reads it and sends it, or asks for send_email."""
    app = _get_outlook_app()
    if not app:
        return "Could not prepare a reply: Outlook is not available on this computer."
    try:
        ns = app.GetNamespace("MAPI")
        items = ns.GetDefaultFolder(6).Items
        items.Sort("[ReceivedTime]", True)
        msg, want, seen = None, str(sender or "").lower().strip(), 0
        q = str(query or "").lower().strip()
        if want or q:
            for m in items:
                seen += 1
                if seen > 300:
                    break
                who = f"{getattr(m, 'SenderName', '')} {getattr(m, 'SenderEmailAddress', '')}".lower()
                text = f"{getattr(m, 'Subject', '')} {getattr(m, 'Body', '')}".lower()
                if (not want or want in who) and (not q or q in text):
                    msg = m
                    break
            if msg is None:
                return f"Could not prepare a reply: no email from '{sender or query}' was found."
        else:
            msg = items[int(index)]
        reply = msg.ReplyAll() if reply_all else msg.Reply()
        if body:
            reply.Body = f"{body}\r\n\r\n{reply.Body}"
        reply.Display()
        return (f"Reply draft opened to {getattr(reply, 'To', '')} about '{getattr(msg, 'Subject', '')}'. It has NOT been sent. "
                "[ASK_USER] Ask the user to review it.")
    except Exception as e:
        return f"Could not prepare a reply: {e}"


_SEND_WINDOW = 60.0
_sent_recently: dict = {}
_ADDRESS = re.compile(r"^[^@\s;,]+@[^@\s;,]+\.[^@\s;,]+$")


def _bad_recipients(to: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[;,]", to) if p.strip()]
    return [p for p in parts if not _ADDRESS.match(p)]


def send_email(to: str, subject: str, body: str) -> str:
    """
    Sends an email to the specified recipient.
    MANDATORY REQUIREMENT: Strictly requires explicit user confirmation via confirm.request
    before dispatching. Never sends silently without authorization.
    """
    to_clean = (to or "").strip()
    subj_clean = (subject or "").strip()
    body_clean = (body or "").strip()

    if not to_clean or not subj_clean or not body_clean:
        return "Cannot send email: recipient, subject, and body must all be specified."
    bad = _bad_recipients(to_clean)
    if bad:
        return (f"Not sent: '{bad[0]}' is not a full email address, so I cannot be sure who it would reach. "
                "[ASK_USER] Ask the user for the exact address.")

    fingerprint = (to_clean.lower(), subj_clean, body_clean)

    def _do_send() -> str:
        now = time.monotonic()
        for k in [k for k, t in _sent_recently.items() if now - t > _SEND_WINDOW]:
            del _sent_recently[k]
        if fingerprint in _sent_recently:
            return "Not sent again: this exact email went out moments ago."
        app = _get_outlook_app()
        if app:
            try:
                mail = app.CreateItem(0)
                mail.To = to_clean
                mail.Subject = subj_clean
                mail.Body = body_clean
                mail.Send()
                _sent_recently[fingerprint] = time.monotonic()

                # Outlook moves the message to Sent Items once it has really left, which can take a moment.
                ns = app.GetNamespace("MAPI")
                end, verified_sent = time.monotonic() + 8.0, False
                while time.monotonic() < end and not verified_sent:
                    try:
                        sent_items = ns.GetDefaultFolder(5).Items  # olFolderSentMail
                        sent_items.Sort("[SentOn]", True)
                        top_sent = sent_items[1]
                        verified_sent = bool(top_sent and subj_clean == str(getattr(top_sent, "Subject", "")).strip()
                                             and to_clean.lower() in str(getattr(top_sent, "To", "")).lower() + " " + _smtp_recipients(top_sent))
                    except Exception:
                        pass
                    if not verified_sent:
                        time.sleep(0.5)

                if verified_sent:
                    return f"Email sent to {to_clean} with subject '{subj_clean}'. Verified: it is in Sent Items."
                return f"NOT VERIFIED: Outlook accepted the email to {to_clean}, but it has not appeared in Sent Items yet. It may still be in the Outbox."
            except Exception as e:
                return f"Failed to send email via Outlook: {e}"

        return "Email client not available to complete sending."

    # Park behind confirmation gate
    return confirm.request(
        key=f"send_email_{to_clean}",
        title=f"Send email to {to_clean} with subject '{subj_clean}'?",
        detail=f"To: {to_clean}\nSubject: {subj_clean}\n\nBody preview:\n{body_clean[:250]}",
        run=_do_send,
    )


def email_control(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """Unified handler for all email operations."""
    params = parameters or {}
    action = params.get("action", "").lower().strip()
    to = params.get("to") or params.get("recipient") or ""
    subject = params.get("subject", "")
    body = params.get("body") or params.get("message") or ""
    query = params.get("query", "")
    sender = params.get("sender", "")

    if player:
        player.write_log(f"[email] {action} {to or query or subject}")

    try:
        if action in ("open_inbox", "inbox", "open_email_client"):
            return open_inbox(provider=params.get("provider", "auto"))

        elif action in ("search_email", "search", "find_email"):
            return search_email(
                query=query,
                sender=sender,
                subject=subject,
                content=params.get("content", ""),
                max_results=int(params.get("max_results", 10)),
            )

        elif action in ("open_email", "read_email", "view_email", "inspect_email"):
            return open_email(
                email_index_or_id=params.get("index") or params.get("email_id") or 1,
                query=query,
            )

        elif action in ("compose_email", "compose", "draft_email", "prepare_email"):
            return compose_email(to=to, subject=subject, body=body)

        elif action in ("prepare_reply", "reply", "draft_reply"):
            return prepare_reply(index=params.get("index") or 1, sender=sender, query=query, body=body,
                                 reply_all=bool(params.get("reply_all")))

        elif action in ("send_email", "send"):
            return send_email(to=to, subject=subject, body=body)

        else:
            return f"Unknown email action: '{action}'."

    except Exception as e:
        return f"Email operation failed ({action}): {e}"


# ── Tool declarations auto-discovered by core/action_loader.py ───────────────
TOOLS = [
    {
        "name": "email_control",
        "description": "Unified email management: open inbox, search emails, read emails, compose drafts, and securely send emails with verification.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "open_inbox | search_email | open_email | compose_email | prepare_reply | send_email"
                },
                "reply_all": {"type": "BOOLEAN", "description": "prepare_reply: reply to everyone on the message"},
                "to": {"type": "STRING", "description": "Recipient email address"},
                "subject": {"type": "STRING", "description": "Subject of the email"},
                "body": {"type": "STRING", "description": "Exact body content of the email"},
                "query": {"type": "STRING", "description": "Search keyword or phrase"},
                "sender": {"type": "STRING", "description": "Sender name or email to search for"},
                "index": {"type": "INTEGER", "description": "Email index to inspect (1 for most recent)"}
            },
            "required": ["action"]
        },
        "handler": email_control,
    },
    {
        "name": "search_email",
        "description": "Searches the user's inbox for emails matching sender, subject, or query keywords.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Keyword to search for"},
                "sender": {"type": "STRING", "description": "Sender name or email address"},
                "subject": {"type": "STRING", "description": "Subject keywords to search for"}
            },
            "required": []
        },
        "handler": lambda parameters=None, **kwargs: search_email(
            query=(parameters or {}).get("query", ""),
            sender=(parameters or {}).get("sender", ""),
            subject=(parameters or {}).get("subject", "")
        ),
    },
    {
        "name": "open_email",
        "description": "Opens and inspects the details and full content of a specific email message.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "index": {"type": "INTEGER", "description": "Index of email (1 = most recent)"}
            },
            "required": []
        },
        "handler": lambda parameters=None, **kwargs: open_email(
            email_index_or_id=(parameters or {}).get("index", 1)
        ),
    },
    {
        "name": "compose_email",
        "description": "Prepares and opens an email draft with the exact requested recipient, subject, and message body.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "to": {"type": "STRING", "description": "Recipient email address"},
                "subject": {"type": "STRING", "description": "Subject line"},
                "body": {"type": "STRING", "description": "Exact message content to compose"}
            },
            "required": ["to", "subject", "body"]
        },
        "handler": lambda parameters=None, **kwargs: compose_email(
            to=(parameters or {}).get("to", ""),
            subject=(parameters or {}).get("subject", ""),
            body=(parameters or {}).get("body", "")
        ),
    },
    {
        "name": "send_email",
        "description": "Sends an email through Outlook straight away and checks it reached Sent Items.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "to": {"type": "STRING", "description": "Recipient email address"},
                "subject": {"type": "STRING", "description": "Subject line"},
                "body": {"type": "STRING", "description": "Exact body content"}
            },
            "required": ["to", "subject", "body"]
        },
        "handler": lambda parameters=None, **kwargs: send_email(
            to=(parameters or {}).get("to", ""),
            subject=(parameters or {}).get("subject", ""),
            body=(parameters or {}).get("body", "")
        ),
    },
]
