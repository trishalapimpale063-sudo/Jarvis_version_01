import json
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import pyautogui
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE    = 0.06
    _PYAUTOGUI = True
except ImportError:
    _PYAUTOGUI = False

try:
    import pyperclip
    _PYPERCLIP = True
except ImportError:
    _PYPERCLIP = False

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

def _get_os() -> str:
    try:
        cfg = json.loads(
            (_base_dir() / "config" / "api_keys.json").read_text(encoding="utf-8")
        )
        return cfg.get("os_system", "windows").lower()
    except Exception:
        return "windows"


def _require_pyautogui():
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")


def _paste_text(text: str) -> None:
    _require_pyautogui()

    os_name = _get_os()
    paste_hotkey = ("command", "v") if os_name == "mac" else ("ctrl", "v")

    if _PYPERCLIP:
        pyperclip.copy(text)
        time.sleep(0.15)
        pyautogui.hotkey(*paste_hotkey)
        time.sleep(0.1)
    else:
        pyautogui.write(text, interval=0.03)


def _clear_and_paste(text: str) -> None:
    _require_pyautogui()
    os_name = _get_os()
    select_all = ("command", "a") if os_name == "mac" else ("ctrl", "a")
    pyautogui.hotkey(*select_all)
    time.sleep(0.1)
    pyautogui.press("delete")
    time.sleep(0.1)
    _paste_text(text)

def _open_app(app_name: str) -> bool:
    _require_pyautogui()
    os_name = _get_os()

    try:
        if os_name == "windows":
            # Never type into the Start menu: if its search is not ready, Enter runs a Bing search in Edge.
            from actions import open_app as _oa
            return "could not" not in _oa.open_app({"app_name": app_name, "allow_web": False}).lower()

        elif os_name == "mac":
            result = subprocess.run(
                ["open", "-a", app_name],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode != 0:
                result = subprocess.run(
                    ["open", "-a", f"{app_name}.app"],
                    capture_output=True, text=True, timeout=10,
                )
            time.sleep(2.5)
            return result.returncode == 0

        else: 
            launched = False
            for launcher in [
                ["gtk-launch", app_name.lower()],
                [app_name.lower()],
            ]:
                try:
                    subprocess.Popen(
                        launcher,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    launched = True
                    break
                except FileNotFoundError:
                    continue
            time.sleep(2.5)
            return launched

    except Exception as e:
        print(f"[SendMessage] ⚠️ Could not open {app_name}: {e}")
        return False


def _open_browser_url(url: str) -> bool:
    import webbrowser
    try:
        webbrowser.open(url)
        time.sleep(4.0) 
        return True
    except Exception as e:
        print(f"[SendMessage] ⚠️ Could not open browser: {e}")
        return False

def _search_in_app(query: str) -> None:
    _require_pyautogui()
    os_name = _get_os()
    search_hotkey = ("command", "f") if os_name == "mac" else ("ctrl", "f")

    pyautogui.hotkey(*search_hotkey)
    time.sleep(0.5)
    _clear_and_paste(query)
    time.sleep(1.0)

def _desktop_send(app_name: str, receiver: str, message: str) -> str:
    if _get_os() == "windows":
        from core import app_driver
        res = app_driver.send_chat_message(app_name, receiver, message)
        if res.get("ask"):
            options = "\n".join(f"{i}. {n}" for i, n in enumerate(res["ask"], 1))
            return (f"Several {app_name} chats match '{receiver}':\n{options}\n[ASK_USER] Nothing was sent. Ask the user which "
                    "person they mean, then call send_message again with that exact name.")
        return res["summary"] if res["ok"] else f"NOT VERIFIED: {res['summary']} Tell the user honestly."

    if not _open_app(app_name):
        return f"Could not open {app_name}."

    time.sleep(1.0)
    _search_in_app(receiver)
    pyautogui.press("enter")
    time.sleep(0.8)

    _paste_text(message)
    time.sleep(0.2)
    pyautogui.press("enter")
    time.sleep(0.3)
    return f"Message sent to {receiver} via {app_name}."

def _send_whatsapp(receiver: str, message: str) -> str:
    return _desktop_send("WhatsApp", receiver, message)

def _send_telegram(receiver: str, message: str) -> str:
    return _desktop_send("Telegram", receiver, message)

def _send_signal(receiver: str, message: str) -> str:
    return _desktop_send("Signal", receiver, message)


def _send_discord(receiver: str, message: str) -> str:
    return _desktop_send("Discord", receiver, message)


def _send_in_site(app_name: str, url: str, receiver: str, message: str) -> str:
    """Instagram and Messenger have no desktop app here. The old code pressed Down, Tab and Enter blindly, which could message
    whoever came first. The site now goes through the same driver as WhatsApp: it stops unless the chat header shows the person's name."""
    if sr_window(app_name) is None and not _open_browser_url(url):
        return f"Could not open {app_name} in the browser."
    return _desktop_send(app_name, receiver, message)


def sr_window(app_name: str):
    try:
        from core import screen_reader
        return screen_reader.target_window(app_name)
    except Exception:
        return None


def _send_instagram(receiver: str, message: str) -> str:
    return _send_in_site("Instagram", "https://www.instagram.com/direct/inbox/", receiver, message)


def _send_messenger(receiver: str, message: str) -> str:
    return _send_in_site("Messenger", "https://www.messenger.com/", receiver, message)

_PLATFORM_MAP = [
    ({"whatsapp", "wp", "wapp"},              _send_whatsapp),
    ({"telegram", "tg"},                      _send_telegram),
    ({"instagram", "ig", "insta"},            _send_instagram),
    ({"signal"},                               _send_signal),
    ({"discord"},                              _send_discord),
    ({"messenger", "facebook", "fb"},         _send_messenger),
]


def _resolve_platform(platform_str: str):
    key = platform_str.lower().strip()
    for keywords, handler in _PLATFORM_MAP:
        if any(k in key for k in keywords):
            return handler
    return lambda r, m: _desktop_send(platform_str.strip().title(), r, m)


from core import confirm

_DUPLICATE_WINDOW = 60.0
_send_lock = threading.Lock()
_sending: set = set()
_recently_sent: dict = {}


def _claim_send(key, repeat: bool) -> bool:
    """False when this exact message is already on its way or has just gone."""
    with _send_lock:
        now = time.monotonic()
        for k in [k for k, t in _recently_sent.items() if now - t > _DUPLICATE_WINDOW]:
            del _recently_sent[k]
        if key in _sending or (key in _recently_sent and not repeat):
            return False
        _sending.add(key)
        return True


def _release_send(key, sent: bool) -> None:
    with _send_lock:
        _sending.discard(key)
        if sent:
            _recently_sent[key] = time.monotonic()


def send_message(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params       = parameters or {}
    receiver     = params.get("receiver", "").strip()
    message_text = params.get("message_text", "").strip()
    platform     = params.get("platform", "whatsapp").strip()

    if not receiver:
        return "Please specify a recipient."
    if not message_text:
        return "Please specify the message content."
    if not _PYAUTOGUI:
        return "PyAutoGUI is not installed — cannot control the desktop."

    preview = message_text[:50] + ("…" if len(message_text) > 50 else "")
    print(f"[SendMessage] 📨 {platform} → {receiver}: {preview}")
    if player:
        player.write_log(f"[msg] {platform} → {receiver}")

    key = (platform.lower(), receiver.lower(), message_text)

    def _do_send():
        # One request must produce one message, even if a tool call is repeated after a reconnect or a slow turn.
        if not _claim_send(key, bool(params.get("repeat"))):
            return (f"Not sent again: this exact message to {receiver} was sent or is being sent moments ago. "
                    "[ASK_USER] If the user really wants it sent twice, call send_message again with repeat=true.")
        sent = False
        try:
            handler = _resolve_platform(platform)
            result  = handler(receiver, message_text)
            low = result.lower()
            sent = "not verified" not in low or "pressed send" in low
        except Exception as e:
            result = f"Could not send message: {e}"
        finally:
            _release_send(key, sent)

        print(f"[SendMessage] {'[FAIL]' if 'not verified' in result.lower() else '[OK]'} {result}")
        if player:
            player.write_log(f"[msg] {result}")
        return result

    # Sent straight away (the user's choice, 12 Nov 2026). "confirm_before_sending": true, or "confirm_actions": true,
    # in config/api_keys.json brings back the click first. The driver's own checks (chat header shows the name, exact
    # text in the box) run either way.
    from memory.config_manager import get_pref
    if not (get_pref("confirm_before_sending", False) or confirm.asks()):
        return _do_send()

    return confirm.request(
        key=f"send_msg_{platform}_{receiver}",
        title=f"Send {platform.capitalize()} message to {receiver}?",
        detail=f"Platform: {platform.capitalize()}\nRecipient: {receiver}\n\nMessage:\n{message_text}",
        run=_do_send,
    )


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "send_message",
    "description": "Does the WHOLE job in one call: opens WhatsApp / Telegram / Discord / Signal, finds the person in chats, opens their chat, checks the header shows their name, types the message, sends it and confirms on screen. Use for every 'send X to Y' request, also 'open WhatsApp, search for Y and send X' — never chain open_app and ui_task for this. Report honestly: results starting NOT VERIFIED were not sent or not confirmed.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "receiver": {
                "type": "STRING",
                "description": "Recipient contact name"
            },
            "message_text": {
                "type": "STRING",
                "description": "The message to send"
            },
            "platform": {
                "type": "STRING",
                "description": "Platform: WhatsApp, Telegram, etc."
            },
            "repeat": {
                "type": "BOOLEAN",
                "description": "Only true if the user explicitly asked to send the same message again."
            }
        },
        "required": [
            "receiver",
            "message_text",
            "platform"
        ]
    },
    "handler": send_message,
}
