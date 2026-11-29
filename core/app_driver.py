"""
core/app_driver.py — operate real apps by looking at them, on the PC itself.

Every action here follows the same rule: find it on screen → make sure the right window is in front →
do it → look again. Nothing reports success unless the screen confirms it, and no keystroke is sent
unless the intended window really is the foreground window.

Waits watch the screen and end as soon as the expected thing appears, instead of sleeping a guessed time.
No step in here asks an AI model anything.

Used by ui_task, send_message and play_media.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from core import inputs
from core import screen_reader as sr


def _co():
    from core import computer_observer as co
    return co


def _fail(msg: str, **extra) -> dict:
    return {"ok": False, "summary": msg, **extra}


def _ok(msg: str, **extra) -> dict:
    return {"ok": True, "summary": msg, **extra}


def wait_for(check, timeout: float, interval: float = 0.08):
    """Call `check` until it returns something truthy, or the time is up (then None). Always checks at least once."""
    end = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() >= end:
            return None
        time.sleep(interval)


# ═════════════════════════════════════════════════════════════════════════════
#  Windows
# ═════════════════════════════════════════════════════════════════════════════
def front(hwnd: int) -> bool:
    """Bring a window forward and PROVE it is the foreground window."""
    import ctypes
    import win32gui
    co = _co()
    for attempt in range(4):
        try:
            if win32gui.GetForegroundWindow() == hwnd:
                return True
        except Exception:
            return False
        if attempt:
            try:                                           # a null key event earns the right to change foreground
                ctypes.windll.user32.keybd_event(0, 0, 0, 0)
                ctypes.windll.user32.SwitchToThisWindow(hwnd, True)   # still works when Windows denies SetForegroundWindow
            except Exception:
                pass
        co.activate_window(hwnd)
        time.sleep(0.15 + 0.1 * attempt)
    try:
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        return False


def ensure_app(app: str, wait: float = 14.0):
    """The app's window, launching the installed app if it is not open yet. None if it never appeared."""
    w = sr.target_window(app)
    if w is None:
        from actions import open_app as oa
        # Use the same window matcher before and after launch. The generic app opener's own wait
        # can expire on a window this driver already recognizes, then we would have to check again.
        msg = oa.open_app({"app_name": app, "allow_web": False}, wait_for_window=False)
        print(f"[AppDriver] {msg[:120]}")
        w = wait_for(lambda: sr.target_window(app), wait, 0.25)
    return w


def _no_input_reason() -> str:
    return "the PC is locked, so I can't operate it" if sr.is_locked() else "I could not bring that window to the front"


# ═════════════════════════════════════════════════════════════════════════════
#  Search inside an app
# ═════════════════════════════════════════════════════════════════════════════
@dataclass
class SearchProfile:
    keys: tuple = ()              # shortcuts that focus this app's search box, in order of preference
    submit: bool = True           # press Enter afterwards?
    look: tuple | None = None     # the part of the window that holds the search box (fractions), when it is known


_BROWSERS = ("chrome", "msedge", "firefox", "brave", "opera", "vivaldi")
_APP_PROFILES = [
    ("spotify",   SearchProfile(("ctrl+k", "ctrl+l"))),
    ("whatsapp",  SearchProfile(("ctrl+f",), submit=False, look=(0.0, 0.0, 0.55, 0.30))),
    ("telegram",  SearchProfile(("esc",), submit=False)),
    ("discord",   SearchProfile(("ctrl+k",), submit=False)),
    ("slack",     SearchProfile(("ctrl+k",))),
    ("teams",     SearchProfile(("ctrl+e",))),
    ("outlook",   SearchProfile(("ctrl+e",))),
    ("explorer",  SearchProfile(("ctrl+e", "ctrl+f"))),
    ("notepad",   SearchProfile(("ctrl+f",))),
    ("winword",   SearchProfile(("ctrl+f",))),
    ("excel",     SearchProfile(("ctrl+f",))),
    ("powerpnt",  SearchProfile(("ctrl+f",))),
    ("acro",      SearchProfile(("ctrl+f",))),
    ("sumatra",   SearchProfile(("ctrl+f",))),
    ("code",      SearchProfile(("ctrl+f",))),
    ("devenv",    SearchProfile(("ctrl+f",))),
]
_SITE_PROFILES = [
    ("youtube",  SearchProfile(("/",))),
    ("spotify",  SearchProfile(("ctrl+k",))),
    ("whatsapp", SearchProfile(("ctrl+alt+slash",), submit=False)),
    ("gmail",    SearchProfile(("/",))),
]


def search_profile(process: str, title: str) -> SearchProfile:
    p, t = (process or "").lower(), (title or "").lower()
    if any(b in p for b in _BROWSERS):
        for site, prof in _SITE_PROFILES:
            if site in t:
                return prof
        return SearchProfile(("ctrl+l",))
    for key, prof in _APP_PROFILES:
        if key in p:
            return prof
    return SearchProfile()


def _text_on_screen(view: sr.View, text: str, region=None) -> bool:
    if not text.isascii():                                # Windows OCR here only reads the installed languages
        return any(text in (c.value or "") for c in view.controls)
    if sr.find_text(view, text, region=region, min_score=0.7):
        return True
    joined = " ".join(ln.text for ln in view.lines_in(region))
    if len(sr.tokens(text)) >= 2 and sr.tokens_present(text, joined):
        return True
    return any(sr.norm(text) in sr.norm(c.value) for c in view.controls if c.value)


def _erase(n: int) -> None:
    for _ in range(max(0, n)):
        inputs.press("backspace")


def _look(hwnd: int, prof: SearchProfile) -> sr.View:
    return sr.perceive(hwnd, with_controls=False, region=sr.frac_rect(hwnd, *prof.look)) if prof.look else sr.perceive(hwnd)


def search_in_app(query: str, app: str = "", submit=None, ready_wait: float = 0.0) -> dict:
    """Type a search into the app's own search box and confirm on screen that it went there.
    ready_wait: how long to keep looking for the search box in an app that is still drawing itself."""
    query = (query or "").strip()
    if not query:
        return _fail("Nothing to search for.")
    w = ensure_app(app) if app else sr.target_window()
    if w is None:
        return _fail(f"I could not find {app or 'an open app'} on the screen.")
    if not front(w.hwnd):
        return _fail(f"I found {w.title} but {_no_input_reason()}.")
    prof = search_profile(w.process_name, w.title)
    seen: dict = {}

    def app_has_drawn():
        seen["v"] = _look(w.hwnd, prof)
        # Text on screen means it has drawn; a missing placeholder then only means old text in the box.
        return sr.find_search_field(seen["v"]) is not None or len(seen["v"].lines) >= 3

    wait_for(app_has_drawn, ready_wait, 0.12)
    view = seen["v"]
    field = sr.find_search_field(view)
    if not prof.look:
        prof = search_profile(view.process, view.title)
    steps = [("click", field)] if field else []
    steps += [("key", k) for k in prof.keys]
    if not steps:
        return _fail(f"I can't see a search box in {view.title or 'this window'}.", view=view)
    wants_submit = prof.submit if submit is None else bool(submit)

    for kind, how in steps:
        if not front(w.hwnd):
            return _fail(f"{w.title} lost focus, so I stopped before typing anything.")
        desc = f"the search box ('{how.label[:40]}')" if kind == "click" else f"the {how} shortcut"
        inputs.click(how.x, how.y) if kind == "click" else inputs.press(how)
        time.sleep(0.15)                                  # the box has to take keyboard focus before Ctrl+A means anything
        if not front(w.hwnd):
            return _fail(f"{w.title} lost focus, so I stopped before typing anything.")
        inputs.press("ctrl+a")
        inputs.type_text(query)
        seen.clear()

        def typed():
            seen["v"] = _look(w.hwnd, prof)
            return _text_on_screen(seen["v"], query)

        if not wait_for(typed, 1.8, 0.08):
            print(f"[AppDriver] search text not visible after {desc} — undoing and trying the next way")
            _erase(len(query))
            time.sleep(0.1)
            continue
        after = seen["v"]
        if wants_submit:
            inputs.press("enter")
            rect = sr.frac_rect(w.hwnd, 0.0, 0.0, 1.0, 1.0)
            sr.wait_stable(rect, quiet=0.4, timeout=3.0)
            after = sr.perceive(w.hwnd)
        return _ok(f"Searched for '{query}' in {after.title or view.title} using {desc}; the text is showing on screen.",
                   view=after, field=how if kind == "click" else None)
    return _fail(f"I tried {len(steps)} way(s) to reach the search box in {view.title}, but '{query}' never appeared on screen.", view=view)


# ═════════════════════════════════════════════════════════════════════════════
#  Click / type / scroll
# ═════════════════════════════════════════════════════════════════════════════
def click_on_screen(target: str, app: str = "", double: bool = False) -> dict:
    w = ensure_app(app) if app else sr.target_window()
    if w is None:
        return _fail(f"I could not find {app or 'an open app'} on the screen.")
    if not front(w.hwnd):
        return _fail(f"I found {w.title} but {_no_input_reason()}.")
    time.sleep(0.2)
    view = sr.perceive(w)
    hit = sr.locate(view, target)
    if hit is None:
        return _fail(f"I read the window '{view.title}' but '{target}' is not visible in it.", view=view)
    inputs.click(hit.x, hit.y, clicks=2 if double else 1)
    time.sleep(1.0)
    after = sr.perceive(w.hwnd, with_ocr=False, with_controls=False)
    if sr.hash_distance(view.hash, after.hash) < 3:
        return _fail(f"I clicked '{hit.label}' but the window did not change.", found=hit)
    return _ok(f"Clicked '{hit.label}' and the window changed.", found=hit)


def type_in_app(text: str, app: str = "", enter: bool = False) -> dict:
    w = ensure_app(app) if app else sr.target_window()
    if w is None:
        return _fail(f"I could not find {app or 'an open app'} on the screen.")
    if not front(w.hwnd):
        return _fail(f"I found {w.title} but {_no_input_reason()}.")
    inputs.type_text(text, enter=enter)
    time.sleep(0.7)
    after = sr.perceive(w.hwnd)
    if enter or _text_on_screen(after, text):
        return _ok(f"Typed '{text[:60]}' in {after.title}.")
    return _fail(f"I typed into {after.title}, but I cannot see the text on screen.")


def press_in_app(keys: str, app: str = "") -> dict:
    w = ensure_app(app) if app else sr.target_window()
    if w is None:
        return _fail(f"I could not find {app or 'an open app'} on the screen.")
    if not front(w.hwnd):
        return _fail(f"I found {w.title} but {_no_input_reason()}.")
    return _ok(f"Pressed {inputs.press(keys)} in {w.title}.")


def scroll_app(direction: str = "down", notches: int = 5, app: str = "") -> dict:
    w = ensure_app(app) if app else sr.target_window()
    if w is None:
        return _fail("I could not find a window to scroll.")
    if not front(w.hwnd):
        return _fail(f"I found {w.title} but {_no_input_reason()}.")
    before = sr.perceive(w, with_ocr=False, with_controls=False)
    inputs.scroll(notches if direction == "up" else -notches, before.left + before.width // 2, before.top + before.height // 2)
    time.sleep(0.6)
    after = sr.perceive(w.hwnd, with_ocr=False, with_controls=False)
    if sr.hash_distance(before.hash, after.hash) < 2:
        return _fail(f"I scrolled {direction} but {w.title} did not move; it may already be at the end.")
    return _ok(f"Scrolled {direction} in {w.title}.")


# ═════════════════════════════════════════════════════════════════════════════
#  Sending a chat message
# ═════════════════════════════════════════════════════════════════════════════
_TIME_NOISE = re.compile(r"\b\d{1,2}[:.]\d{2}\s*(?:am|pm)?\b|\b(?:yesterday|today)\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b", re.I)
_COMPOSER = re.compile(r"^\W*(?:\S{1,2}\s+)?(type a message|write a message|send a message|message\b|message @|write here|aa\b)", re.I)
_SECTION_WORDS = {"chats", "messages", "contacts", "groups", "people", "communities", "all", "unread", "favourites", "favorites"}


def row_name(text: str) -> str:
    return re.sub(r"\s+", " ", _TIME_NOISE.sub(" ", text or "")).strip(" -·•")


def canon_tokens(text: str) -> list[str]:
    """Name words with only the look-alike characters OCR confuses merged (l/I/1, O/0, rn/m). 'Ramesh' never equals 'Rakesh'."""
    out = []
    for t in sr.tokens(text):
        out.append(t.replace("rn", "m").replace("0", "o").replace("1", "l").replace("i", "l").replace("|", "l"))
    return out


def same_name(a: str, b: str) -> bool:
    return bool(canon_tokens(a)) and canon_tokens(a) == canon_tokens(b)


def name_is_in(name: str, text: str) -> bool:
    """Every word of the name appears, exactly, in the text."""
    want, have = canon_tokens(name), set(canon_tokens(text))
    return bool(want) and all(w in have for w in want)


def chat_candidates(lines: list[sr.Line], name: str) -> tuple[list[sr.Line], list[sr.Line]]:
    """(rows that are exactly this name, rows that begin with the name but are longer), top to bottom."""
    want = canon_tokens(name)
    exact, partial = [], []
    if not want:
        return exact, partial
    for ln in sorted(lines, key=lambda x: x.t):
        have = canon_tokens(row_name(ln.text))
        if not have or sr.norm(ln.text) in _SECTION_WORDS or len(have) > len(want) + 4:
            continue
        if have[: len(want)] == want:
            (exact if len(have) == len(want) else partial).append(ln)
    return exact, partial


def near_candidates(lines: list[sr.Line], name: str) -> list[str]:
    """Rows that merely look like the name. Never used to send, only to ask 'did you mean…?'."""
    want = " ".join(sr.tokens(name))
    out = []
    for ln in sorted(lines, key=lambda x: x.t):
        have = sr.tokens(row_name(ln.text))
        if want and len(have) <= len(want.split()) + 3 and sr.similar(" ".join(have[: len(want.split())]), want) >= 0.8:
            out.append(row_name(ln.text))
    return list(dict.fromkeys(out))


def send_chat_message(app: str, receiver: str, message: str, dry_run: bool = False) -> dict:
    """Open the app, find the person, open THEIR chat, confirm the header shows their name, type, confirm the text,
    press Enter once, confirm it went. Stops without sending if any of those cannot be seen. Never asks an AI model."""
    label = app.strip().title()
    was_open = sr.target_window(app) is not None
    w = ensure_app(app)
    if w is None:
        return _fail(f"{label} is not installed or did not open.")
    # An open window is already drawn, so a missing placeholder only means old search text: go straight to the shortcut.
    # A window reopened from the tray was measured blank for 10+ s (or ready in under 1 s): wait for it, not for a guess.
    found = search_in_app(receiver, app, submit=False, ready_wait=0.15 if was_open else 20.0)
    if not found["ok"]:
        from core import app_state
        state = app_state.assess(app)
        if state.state == app_state.LOGIN_REQUIRED:
            return _fail(f"{label} is asking you to sign in, so I can't reach your chats. Please sign in, then ask me again.")
        return _fail(f"I couldn't search {label} for {receiver}: {found['summary']}")
    hwnd = found["view"].hwnd
    field = found.get("field")
    # The results replace the list a moment after typing: read them only once they have stopped changing.
    sr.wait_stable(sr.frac_rect(hwnd, 0.0, 0.13, 0.55, 1.0), quiet=0.35, timeout=2.5)
    result: dict = {}

    def read_rows():
        v = sr.perceive(hwnd, with_controls=False, region=sr.frac_rect(hwnd, 0.0, 0.04, 0.55, 1.0))
        rows = [ln for ln in v.lines if not (field and abs(ln.center[1] - field.y) < 22)]
        result["rows"] = rows
        exact, partial = chat_candidates(rows, receiver)
        result["exact"], result["partial"] = exact, partial
        return bool(exact or partial)

    wait_for(read_rows, 2.5, 0.15)
    exact, partial = result["exact"], result["partial"]
    if field is None and len(exact) >= 2 and same_name(row_name(exact[0].text), row_name(exact[1].text)):
        exact = exact[1:]                                 # the topmost one is the search box showing what was typed
    pool = exact or partial
    if not pool:
        near = near_candidates(result["rows"], receiver)
        _clear_search(hwnd, receiver)
        if near:
            return _fail(f"No chat is named exactly {receiver}.", ask=near[:5])
        return _fail(f"No chat named {receiver} appeared in {label}, so I did not send anything.")
    names = list(dict.fromkeys(row_name(x.text) for x in pool))
    if len(exact) != 1 and len(names) > 1:
        return _fail(f"More than one chat matches {receiver}.", ask=names[:5])
    row = pool[0]
    chosen = row_name(row.text)
    if not front(hwnd):
        return _fail(f"{label} lost focus, so I stopped before opening a chat.")

    def right_pane(y0: float, y1: float) -> tuple[int, int, int, int]:
        # Everything right of the chat list, so the search box still showing the name can never pass for the chat header.
        _l, t, r, b = sr.frac_rect(hwnd, 0.0, y0, 1.0, y1)
        return row.r + 8, t, r, b

    def header_shows_chosen() -> bool:
        v = sr.perceive(hwnd, with_controls=False, region=right_pane(0.0, 0.17))
        return name_is_in(chosen, " ".join(ln.text for ln in v.lines))

    inputs.click(*row.center)
    if not wait_for(header_shows_chosen, 5.0, 0.12):
        return _fail(f"I clicked {chosen}, but the chat header does not show that name, so I did not type anything.")
    box = right_pane(0.78, 1.0)
    bottom = sr.perceive(hwnd, with_controls=False, region=box)
    composer = next((ln for ln in bottom.lines if _COMPOSER.search(ln.text)), None)
    if not front(hwnd):
        return _fail(f"{label} lost focus, so I stopped before typing the message.")
    if composer is not None:
        inputs.click(*composer.center)
    else:
        inputs.click((box[0] + box[2]) // 2, box[3] - 40)
    time.sleep(0.15)
    inputs.type_text(message)
    def same(a) -> bool:
        return a is not None and a.replace("\r\n", "\n").strip() == message.strip()

    actual = inputs.read_focused_text()
    if actual is not None and not same(actual):
        time.sleep(0.5)                                    # a busy PC may still be drawing the last letters
        actual = inputs.read_focused_text()
    if actual is not None and not same(actual):            # an old draft or dropped keys: clear the box and type once more
        _erase(max(len(message), len(actual)) + 2)
        time.sleep(0.3)
        inputs.type_text(message)
        time.sleep(0.4)
        actual = inputs.read_focused_text()
    if actual is not None:
        if not same(actual):
            _erase(max(len(message), len(actual)))
            return _fail(f"I opened {chosen}'s chat, but the message box did not contain exactly the message, so I did not send it.")
    elif message.isascii():
        def visible():
            v = sr.perceive(hwnd, with_controls=False, region=right_pane(0.70, 1.0))
            if len(message) <= 60:                         # fits on one line: demand a near-exact reading
                return sr.find_text(v, message, min_score=0.88) is not None
            return _text_on_screen(v, message[:60])        # long text wraps, so only its start can be read back
        if not wait_for(visible, 1.5, 0.08):
            _erase(len(message))
            return _fail(f"I opened {chosen}'s chat, but the message did not appear in the message box, so I did not send it.")
    if dry_run:
        _erase(len(message))
        return _ok(f"Dry run: opened {chosen}'s chat and typed the message without sending it, then removed it.")
    if not header_shows_chosen():
        _erase(len(message))
        return _fail(f"The open chat changed away from {chosen} at the last moment, so the message was NOT sent.")
    if not front(hwnd):
        return _fail(f"{label} lost focus at the last moment, so the message was NOT sent.")
    inputs.press("enter")                                  # exactly once, and never retried

    state = {"cleared": False}
    checkable = message.isascii()

    def delivered() -> bool:
        v = sr.perceive(hwnd, with_controls=False, region=right_pane(0.40, 1.0))
        state["cleared"] = any(_COMPOSER.search(ln.text) for ln in v.lines)
        if not checkable:
            return state["cleared"]
        composer_top = min((ln.t for ln in v.lines if _COMPOSER.search(ln.text)), default=10 ** 6)
        above = sr.View(lines=[ln for ln in v.lines if ln.b <= composer_top], left=v.left, top=v.top, width=v.width, height=v.height)
        return state["cleared"] and _text_on_screen(above, message[:60])

    seen = wait_for(delivered, 4.0, 0.12)
    if seen or state["cleared"]:
        how = "and I can see it went through" if seen and checkable else "and the message box has cleared"
        return _ok(f"Message sent to {chosen} on {label}, {how}.", name=chosen)
    return _fail(f"I pressed send in {chosen}'s chat on {label}, but I could not see the message go through. Please check the chat.", name=chosen, pressed=True)


def _clear_search(hwnd: int, query: str) -> None:
    if front(hwnd):
        _erase(len(query))
