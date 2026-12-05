"""
core/inputs.py — keyboard / mouse helpers that actually work.

Fixes over plain pyautogui:
  * Unicode typing. ``pyautogui.typewrite`` silently DROPS non-ASCII characters (Hindi song names,
    accented letters). On Windows we type through SendInput with KEYEVENTF_UNICODE (no clipboard,
    every language); elsewhere non-ASCII text is pasted through the clipboard and the old
    clipboard contents restored.
  * Scrolling on Windows needs multiples of 120 per notch.
  * Blocks the few key combos that would close/lock the machine behind the user's back.
"""
from __future__ import annotations

import platform
import time

_WIN = platform.system() == "Windows"
_MAC = platform.system() == "Darwin"
_BLOCKED = {"alt+f4", "ctrl+alt+delete", "ctrl+alt+del", "win+l"}
_ALIAS = {"control": "ctrl", "return": "enter", "windows": "win", "super": "win", "esc": "esc", "escape": "esc",
          "del": "delete", "pgdn": "pagedown", "pgup": "pageup", "spacebar": "space", "arrowup": "up",
          "arrowdown": "down", "arrowleft": "left", "arrowright": "right", "cmd": "command" if _MAC else "win"}


def _pg():
    import pyautogui
    pyautogui.PAUSE = 0.02
    return pyautogui


def screen_size() -> tuple[int, int]:
    return tuple(_pg().size())  # type: ignore[return-value]


def click(x: float | None = None, y: float | None = None, button: str = "left", clicks: int = 1, fast: bool = False) -> None:
    """Click at (x, y), or where the pointer is when no position is given.
    fast: no glide and no pause (Air Cursor, which has already put the pointer there)."""
    pg = _pg()
    if x is not None and y is not None:
        if fast:
            pg.moveTo(int(x), int(y), _pause=False)
        else:
            pg.moveTo(int(x), int(y), duration=0.15)
            time.sleep(0.05)
    pg.click(button=button, clicks=clicks, interval=0.08 if not fast else 0.0, _pause=not fast)


def scroll(amount: int, x: float | None = None, y: float | None = None, fast: bool = False) -> None:
    """amount > 0 scrolls up, < 0 down (in wheel notches)."""
    pg = _pg()
    if x is not None and y is not None:
        pg.moveTo(int(x), int(y), duration=0.0 if fast else 0.1, _pause=not fast)
    pg.scroll(int(amount) * (120 if _WIN else 1), _pause=not fast)


# ── the pointer, for Air Cursor (14 Nov 2026) ─────────────────────────────────────────────────────────────────────
# One input path for every module. PyAutoGUI's fail-safe stays ON: pushing the real mouse into a screen corner raises
# pyautogui.FailSafeException, which Air Cursor treats as "stop now". `_pause=False` skips PyAutoGUI's 20 ms sleep
# after each call, which at 30 updates a second would otherwise add most of a frame of delay.
def move_to(x: float, y: float) -> None:
    _pg().moveTo(int(x), int(y), _pause=False)


def position() -> tuple[int, int]:
    p = _pg().position()
    return int(p[0]), int(p[1])


def mouse_down(button: str = "left") -> None:
    _pg().mouseDown(button=button, _pause=False)


def mouse_up(button: str = "left") -> None:
    _pg().mouseUp(button=button, _pause=False)


def key_down(key: str) -> None:
    _pg().keyDown(key, _pause=False)


def key_up(key: str) -> None:
    _pg().keyUp(key, _pause=False)


# Desktop, taskbar, lock screen, Start / Search, Task View, Alt+Tab: never resized. (A test on 4 Dec 2026 with the PC
# locked found "Windows Default Lock Screen", a Windows.UI.Core.CoreWindow, in front.)
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow",
                  "MultitaskingViewFrame", "XamlExplorerHostIslandWindow", "ForegroundStaging",
                  "TopLevelWindowForOverflowXamlIsland", "LockScreenBackstopFrame"}


def _foreground_app_window(needs_style: int = 0):
    """The window in front, only if it is an ordinary app window that has the button for this action (the minimize or
    maximize box): a window without that button is not meant to be resized that way."""
    import win32con, win32gui
    try:
        hwnd = win32gui.GetForegroundWindow()
        # GetClassName raises for a window that just closed (error 1400): nothing to resize then, and Air Cursor keeps running
        if not hwnd or win32gui.GetClassName(hwnd) in _SHELL_CLASSES:
            return None
        if needs_style and not win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & needs_style:
            return None
    except Exception:
        return None
    return hwnd


def minimize_foreground() -> bool:
    """Air Cursor window mode: minimize the window in front. False when the front is the desktop or taskbar."""
    import win32con, win32gui
    hwnd = _foreground_app_window(win32con.WS_MINIMIZEBOX)
    if hwnd is None:
        return False
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
    except Exception:
        return False
    return True


def toggle_maximize_foreground() -> str:
    """Maximize the window in front, or restore it when it already is. -> "maximize" | "restore" | "" (nothing done)."""
    import win32con, win32gui
    hwnd = _foreground_app_window(win32con.WS_MAXIMIZEBOX)
    if hwnd is None:
        return ""
    try:
        maxed = win32gui.GetWindowPlacement(hwnd)[1] == win32con.SW_SHOWMAXIMIZED
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE if maxed else win32con.SW_MAXIMIZE)
    except Exception:
        return ""
    return "restore" if maxed else "maximize"


def right_click(x: float | None = None, y: float | None = None, fast: bool = True) -> None:
    click(x, y, button="right", clicks=1, fast=fast)


def double_click(x: float | None = None, y: float | None = None, fast: bool = True) -> None:
    click(x, y, button="left", clicks=2, fast=fast)


def buttons_down() -> list[str]:
    """Mouse buttons Windows currently counts as held (injected presses included)."""
    if not _WIN:
        return []
    try:
        import ctypes
        state = ctypes.windll.user32.GetAsyncKeyState  # type: ignore[attr-defined]
        return [name for name, vk in (("left", 0x01), ("right", 0x02), ("middle", 0x04)) if state(vk) & 0x8000]
    except Exception:
        return []


def release_buttons(buttons: tuple[str, ...] = ("left",)) -> None:
    """Let go of these buttons if Windows counts them as held. Never sends a release for a button that is up (some
    apps open a menu on a lone right-button release). Safe to call any time; never raises."""
    try:
        pg = _pg()
        held = buttons_down() if _WIN else list(buttons)
    except Exception:
        return
    for b in buttons:
        if b in held:
            try:
                pg.mouseUp(button=b, _pause=False)
            except Exception:
                pass


def normalize_keys(spec: str) -> list[str]:
    parts = [p.strip().lower() for p in str(spec or "").replace(" ", "+").split("+") if p.strip()]
    return [_ALIAS.get(p, p) for p in parts]


def press(spec: str) -> str:
    """'enter' | 'ctrl+f' | 'alt+tab' | 'playpause' ... Returns what was pressed."""
    keys = normalize_keys(spec)
    if not keys:
        raise ValueError("no key given")
    if "+".join(keys) in _BLOCKED:
        raise PermissionError(f"The key combination {'+'.join(keys)} is blocked for safety.")
    pg = _pg()
    pg.hotkey(*keys) if len(keys) > 1 else pg.press(keys[0])
    return "+".join(keys)


def _send_unicode(text: str, delay: float = 0.008) -> None:
    import ctypes
    from ctypes import wintypes
    ULONG_PTR = ctypes.c_size_t

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    UNI, UP = 0x0004, 0x0002
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)

    def _ev(code: int, flags: int) -> "INPUT":
        i = INPUT(type=1)
        i.ki = KEYBDINPUT(0, code, flags, 0, 0)
        return i

    for ch in text:
        if ch == "\n":
            press("enter")
            continue
        if ch == "\t":
            press("tab")
            continue
        data = ch.encode("utf-16-le")
        for k in range(0, len(data), 2):
            code = int.from_bytes(data[k:k + 2], "little")
            arr = (INPUT * 2)(_ev(code, UNI), _ev(code, UNI | UP))
            if user32.SendInput(2, arr, ctypes.sizeof(INPUT)) != 2:
                raise OSError("SendInput failed")
        time.sleep(delay)


def _type_fallback(text: str, interval: float) -> None:
    pg = _pg()
    if text.isascii():
        pg.write(text, interval=interval)
        return
    import pyperclip
    try:
        old = pyperclip.paste()
    except Exception:
        old = None
    pyperclip.copy(text)
    time.sleep(0.08)
    pg.hotkey("command" if _MAC else "ctrl", "v")
    time.sleep(0.25)
    if old is not None:
        try:
            pyperclip.copy(old)
        except Exception:
            pass


def type_text(text: str, enter: bool = False, interval: float = 0.012) -> None:
    """Type into whatever has keyboard focus. Handles every language."""
    if text:
        done = False
        if _WIN:
            try:
                _send_unicode(text)
                done = True
            except Exception as e:
                print(f"[Inputs] SendInput failed ({e}); falling back")
        if not done:
            _type_fallback(text, interval)
    if enter:
        time.sleep(0.15)
        press("enter")


_IMAGE_OR_FILE_FORMATS = (2, 3, 8, 14, 15, 17)   # bitmap, metafile, DIB, enhanced metafile, file list, DIBV5


def _clipboard_call(fn):
    """The clipboard can be briefly held by another program; retry instead of failing."""
    import win32clipboard as wc
    for attempt in range(8):
        try:
            wc.OpenClipboard()
        except Exception:
            time.sleep(0.03 * (attempt + 1))
            continue
        try:
            return fn(wc)
        finally:
            wc.CloseClipboard()
    raise OSError("clipboard busy")


def read_focused_text() -> str | None:
    """The exact text in the focused box (Ctrl+A, Ctrl+C), every language, with the user's clipboard put back.
    None when that can't be done safely, e.g. the clipboard holds a picture or files that could not be restored."""
    if not _WIN:
        return None
    try:
        def snapshot(wc):
            fmts, f = [], wc.EnumClipboardFormats(0)
            while f:
                fmts.append(f)
                f = wc.EnumClipboardFormats(f)
            if any(x in _IMAGE_OR_FILE_FORMATS for x in fmts):
                return None
            return wc.GetClipboardData(13) if 13 in fmts else ""

        saved = _clipboard_call(snapshot)
        if saved is None:
            return None
        _clipboard_call(lambda wc: wc.EmptyClipboard())

        def text_now(wc):
            return wc.GetClipboardData(13) if wc.IsClipboardFormatAvailable(13) else None

        copied = None
        try:
            press("ctrl+a")
            press("ctrl+c")
            for _ in range(20):
                time.sleep(0.03)
                copied = _clipboard_call(text_now)
                if copied is not None:
                    break
        finally:
            def restore(wc):
                wc.EmptyClipboard()
                if saved:
                    wc.SetClipboardData(13, saved)
            _clipboard_call(restore)
            press("ctrl+end")
        return copied
    except Exception as e:
        print(f"[Inputs] exact read unavailable: {type(e).__name__}: {e}")
        return None


def focus_hwnd(hwnd: int) -> bool:
    """Bring one specific window (by handle) to the foreground — never guesses by title."""
    try:
        from core import computer_observer as co
        return bool(co.activate_window(int(hwnd)))
    except Exception:
        return False


def focus_window(query: str) -> bool:
    """Bring a window whose title/process matches `query` to the foreground (Windows)."""
    try:
        from core import computer_observer as co
        w = co.find_window(query)
        return bool(w and co.activate_window(w))
    except Exception:
        return False
