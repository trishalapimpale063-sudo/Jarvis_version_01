"""
core/skills/recorder.py — Teach Mode: watch one demonstration the user has asked JARVIS to watch.

What is captured, and only while Teach Mode is on (the pill on screen says so):
    * mouse clicks, double clicks, drags and wheel turns, with the window they landed in;
    * the UI Automation name, role and automation id of the control under the click (and, when a control has no name,
      the few words of text right next to it, read on this PC);
    * typed text, grouped per field, with the name of the field it went into;
    * special keys and shortcuts (Enter, Tab, Ctrl+S ...);
    * which window had focus, and a short list of the control names in it at each change of window.

What is never captured:
    * anything typed into a password field (only the fact that something was typed);
    * clicks and typing inside JARVIS's own windows (so "stop teach mode" typed into JARVIS is not part of the lesson);
    * screenshots: no picture is kept or sent anywhere.
    * mouse movement: only button presses, wheel turns and key presses are reported at all.

Clicks made through Air Cursor count as the user's own (they arrive as generated input). JARVIS's other tools cannot
type or click during a lesson: core/skills/engine.teach_gate holds them.

Three parts:
    EventBuilder   pure Python: primitive mouse / key events in, a clean list of demonstration events out (unit-tested)
    HelperSource   the hooks, in a small separate process (core/skills/hook_helper.py) so the PC's pointer never waits for
                   JARVIS's busy interpreter; events arrive over a pipe
    HookSource     the same hooks inside JARVIS, used only if the helper process cannot be started
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

_WIN = sys.platform == "win32"

MAX_EVENTS = 400
MAX_SECONDS = 15 * 60
DOUBLE_CLICK_S = 0.45
DOUBLE_CLICK_PX = 6
DRAG_PX = 12

VK_NAMES = {
    0x08: "backspace", 0x09: "tab", 0x0D: "enter", 0x1B: "esc", 0x20: "space", 0x21: "pageup", 0x22: "pagedown",
    0x23: "end", 0x24: "home", 0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down", 0x2D: "insert", 0x2E: "delete",
    **{0x70 + i: f"f{i + 1}" for i in range(12)},
}
MODIFIER_VKS = {0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}
STOP_COMBO = ("ctrl", "alt", "x")        # the same key JARVIS already uses to stop Air Cursor


def key_name(vk: int) -> str:
    if vk in VK_NAMES:
        return VK_NAMES[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk).lower()
    return f"vk{vk:02x}"


@dataclass
class Demonstration:
    started: float = field(default_factory=time.time)
    ended: float = 0.0
    task: str = ""                                   # what the user said they would show, if they said
    events: list = field(default_factory=list)
    states: list = field(default_factory=list)       # [{"t", "process", "title", "controls": [[role, name], ...]}]
    dropped: int = 0                                 # events ignored (own window, injected, over the limit)
    stopped_by: str = ""

    def to_dict(self) -> dict:
        return {"started": self.started, "ended": self.ended, "task": self.task, "events": self.events,
                "states": self.states, "dropped": self.dropped, "stopped_by": self.stopped_by}


class NullProbe:
    """Looks at nothing. The builder works with it (tests use richer fakes)."""
    own_pid = -1

    def window_at(self, x, y) -> dict:
        return {}

    def foreground(self) -> dict:
        return {}

    def element_at(self, x, y) -> dict:
        return {}

    def focused_element(self) -> dict:
        return {}

    def text_near(self, x, y) -> str:
        return ""

    def state(self, window: dict) -> dict:
        return {}


class EventBuilder:
    """Turns raw input into demonstration events. Single-threaded: call it from one thread only."""

    def __init__(self, probe=None, on_limit: Optional[Callable[[str], None]] = None, own_pid: Optional[int] = None):
        self.probe = probe or NullProbe()
        self.own_pid = os.getpid() if own_pid is None else own_pid
        self.demo = Demonstration()
        self._on_limit = on_limit
        self._down: Optional[dict] = None
        self._buf: Optional[dict] = None          # the typing run in progress
        self._last_win: Optional[tuple] = None
        self._last_click: Optional[dict] = None
        self._limit_hit = False

    # ── helpers ────────────────────────────────────────────────────────────
    def _own(self, win: dict) -> bool:
        return bool(win) and win.get("pid") == self.own_pid

    def _add(self, ev: dict) -> None:
        if len(self.demo.events) >= MAX_EVENTS:
            self.demo.dropped += 1
            if not self._limit_hit:
                self._limit_hit = True
                if self._on_limit:
                    self._on_limit("event limit")
            return
        self.demo.events.append(ev)

    @staticmethod
    def _win_public(win: dict) -> dict:
        r = win.get("rect") or (0, 0, 0, 0)
        return {"process": win.get("process", ""), "title": (win.get("title") or "")[:120], "class": win.get("class", ""),
                "rect": list(r)}

    def _focus_check(self, win: dict, t: float) -> None:
        if not win:
            return
        key = (win.get("hwnd"), win.get("process"))
        if key != self._last_win:
            self._flush(t)
            self._last_win = key
            self._add({"t": t, "kind": "focus", "window": self._win_public(win)})
            try:
                st = self.probe.state(win) or {}
            except Exception:
                st = {}
            if st:
                self.demo.states.append({"t": t, **st})

    def _flush(self, t: float) -> None:
        b, self._buf = self._buf, None
        if b and (b["text"] or b["sensitive"]):
            ev = {"t": b["t"], "kind": "type", "text": "" if b["sensitive"] else b["text"], "sensitive": b["sensitive"],
                  "chars": b["count"], "window": b["window"], "element": b["element"]}
            self._add(ev)

    @staticmethod
    def _rel(win: dict, x: int, y: int) -> list:
        l, t, r, b = (win.get("rect") or (0, 0, 0, 0))
        w, h = max(1, r - l), max(1, b - t)
        return [round((x - l) / w, 4), round((y - t) / h, 4)]

    # ── mouse ──────────────────────────────────────────────────────────────
    def mouse_down(self, x: int, y: int, button: str, t: float) -> None:
        win = self.probe.window_at(x, y) or {}
        if self._own(win):
            self.demo.dropped += 1
            self._down = None
            return
        self._focus_check(win, t)
        self._flush(t)
        self._down = {"x": x, "y": y, "button": button, "t": t, "win": win}
        lc = self._last_click
        if (lc and lc["button"] == button and t - lc["t"] <= DOUBLE_CLICK_S
                and abs(lc["x"] - x) <= DOUBLE_CLICK_PX and abs(lc["y"] - y) <= DOUBLE_CLICK_PX):
            self._down["double_of"] = lc
            return
        try:
            el = self.probe.element_at(x, y) or {}
        except Exception:
            el = {}
        near = ""
        if not (el.get("name") or "").strip():
            try:
                near = (self.probe.text_near(x, y) or "").strip()[:60]
            except Exception:
                near = ""
        self._down.update(element=el, near=near)

    def mouse_up(self, x: int, y: int, button: str, t: float) -> None:
        d, self._down = self._down, None
        if not d or d["button"] != button:
            return
        win = d["win"]
        if d.get("double_of"):
            lc = d["double_of"]
            lc["ev"]["double"] = True
            self._last_click = None
            return
        if abs(x - d["x"]) > DRAG_PX or abs(y - d["y"]) > DRAG_PX:
            self._add({"t": d["t"], "kind": "drag", "button": button, "from": self._rel(win, d["x"], d["y"]),
                       "to": self._rel(win, x, y), "window": self._win_public(win), "element": d.get("element") or {}})
            self._last_click = None
            return
        ev = {"t": d["t"], "kind": "click", "button": button, "double": False, "rel": self._rel(win, d["x"], d["y"]),
              "window": self._win_public(win), "element": d.get("element") or {}, "near_text": d.get("near", "")}
        self._add(ev)
        self._last_click = {"t": d["t"], "x": d["x"], "y": d["y"], "button": button, "ev": ev}

    def wheel(self, delta: int, x: int, y: int, t: float) -> None:
        win = self.probe.window_at(x, y) or {}
        if self._own(win):
            self.demo.dropped += 1
            return
        self._focus_check(win, t)
        self._flush(t)
        notches = int(round(delta / 120)) or (1 if delta > 0 else -1)
        last = self.demo.events[-1] if self.demo.events else None
        if last and last["kind"] == "scroll" and t - last["t"] < 1.5 and last["window"]["process"] == win.get("process"):
            last["amount"] += notches
            return
        self._add({"t": t, "kind": "scroll", "amount": notches, "rel": self._rel(win, x, y), "window": self._win_public(win)})

    # ── keyboard ───────────────────────────────────────────────────────────
    def key(self, vk: int, char: str, mods: tuple, t: float) -> Optional[str]:
        """mods: names held down ('ctrl', 'alt', 'shift', 'win'). Returns 'stop' for the stop shortcut."""
        if vk in MODIFIER_VKS:
            return None
        name = key_name(vk)
        held = [m for m in ("ctrl", "alt", "win") if m in mods]
        if ("ctrl" in mods and "alt" in mods and name == "x"):
            return "stop"
        win = self.probe.foreground() or {}
        if self._own(win):
            self.demo.dropped += 1
            return None
        self._focus_check(win, t)
        altgr = "ctrl" in mods and "alt" in mods
        text_modifiers = "win" not in mods and (altgr or not ({"ctrl", "alt"} & set(mods)))
        printable = bool(char) and char.isprintable() and text_modifiers
        if printable:
            try:
                el = self.probe.focused_element() or {}
            except Exception:
                el = {}
            # Focus can change without a click or a window switch, even during one typing run.
            sensitive = not win.get("hwnd") or el.get("is_password") is not False
            element = {} if sensitive else {k: v for k, v in el.items() if k != "is_password"}
            if self._buf and (self._buf["sensitive"] != sensitive or self._buf["element"] != element):
                self._flush(t)
            if self._buf is None:
                self._buf = {"t": t, "text": "", "count": 0, "sensitive": sensitive,
                             "window": self._win_public(win), "element": element}
            self._buf["count"] += 1
            if not self._buf["sensitive"]:
                self._buf["text"] += char
            return None
        # A failed text translation must not reveal the character via its virtual-key name.
        if text_modifiers and not char and (vk == 0x20 or 0x30 <= vk <= 0x5A or 0x60 <= vk <= 0x6F
                                              or 0xBA <= vk <= 0xE2):
            self._flush(t)
            self.demo.dropped += 1
            return None
        if name == "backspace" and self._buf and (self._buf["text"] or self._buf["sensitive"]):
            if self._buf["text"]:
                self._buf["text"] = self._buf["text"][:-1]
            self._buf["count"] = max(0, self._buf["count"] - 1)
            return None
        self._flush(t)
        parts = list(held)
        if "shift" in mods and (held or vk in VK_NAMES):
            parts.append("shift")
        combo = "+".join(parts + [name])
        try:
            el = self.probe.focused_element() or {}
        except Exception:
            el = {}
        self._add({"t": t, "kind": "key", "keys": combo, "window": self._win_public(win),
                   "element": {k: v for k, v in el.items() if k != "is_password"}})
        return None

    def finish(self, t: Optional[float] = None, stopped_by: str = "") -> Demonstration:
        t = t or time.time()
        self._flush(t)
        self.demo.ended = t
        self.demo.stopped_by = stopped_by
        return self.demo


# ═════════════════════════════════════════════════════════════════════════════
#  Looking at the real desktop (Windows)
# ═════════════════════════════════════════════════════════════════════════════
def _element_dict(raw) -> dict:
    try:
        from pywinauto.uia_element_info import UIAElementInfo
        info = UIAElementInfo(raw)
        try:
            value = raw.CurrentIsPassword
            pw = bool(value) if value is not None else None
        except Exception:
            pw = None
        return {"name": (info.name or "").strip()[:80], "role": info.control_type or "",
                "automation_id": (info.automation_id or "")[:60], "class_name": (info.class_name or "")[:60], "is_password": pw}
    except Exception:
        return {}


class DesktopProbe:
    """Reads window and control information. Runs on the builder thread (COM is set up there)."""

    def __init__(self):
        self.own_pid = os.getpid()
        self._com = False

    def _ensure_com(self) -> None:
        if not self._com:
            try:
                import pythoncom
                pythoncom.CoInitialize()
            except Exception:
                pass
            try:
                from core import computer_observer as co
                co.ensure_default_desktop()                 # the same attach JARVIS's observer does for worker threads
            except Exception:
                pass
            self._com = True

    @staticmethod
    def _info(hwnd: int) -> dict:
        from core import computer_observer as co
        w = co._get_window_info(hwnd) if hwnd else None
        if not w:
            return {}
        return {"hwnd": w.hwnd, "pid": w.pid, "process": w.process_name, "title": w.title, "class": w.class_name, "rect": w.rect}

    def window_at(self, x, y) -> dict:
        if not _WIN:
            return {}
        self._ensure_com()
        from ctypes import wintypes
        u = ctypes.windll.user32
        u.WindowFromPoint.restype = wintypes.HWND
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        u.GetAncestor.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
        h = u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        root = u.GetAncestor(h, 2) if h else None          # GA_ROOT
        return self._info(int(root or h or 0))

    def foreground(self) -> dict:
        if not _WIN:
            return {}
        self._ensure_com()
        return self._info(int(ctypes.windll.user32.GetForegroundWindow() or 0))

    def element_at(self, x, y) -> dict:
        self._ensure_com()
        try:
            from ctypes import wintypes
            from pywinauto.uia_defines import IUIA
            return _element_dict(IUIA().iuia.ElementFromPoint(wintypes.POINT(int(x), int(y))))
        except Exception:
            return {}

    def focused_element(self) -> dict:
        self._ensure_com()
        try:
            from pywinauto.uia_defines import IUIA
            return _element_dict(IUIA().iuia.GetFocusedElement())
        except Exception:
            return {}

    def text_near(self, x, y) -> str:
        """The words right at the click, read on this PC. The picture is thrown away at once."""
        try:
            from core import screen_reader as sr
            img, left, top = sr.grab((int(x) - 160, int(y) - 22, int(x) + 160, int(y) + 22))
            lines = sr.ocr_image(img, left, top)
            if not lines:
                return ""
            best = min(lines, key=lambda ln: abs(ln.center[1] - y) * 3 + (0 if ln.l <= x <= ln.r else min(abs(ln.l - x), abs(ln.r - x))))
            return best.text.strip()
        except Exception:
            return ""

    def state(self, window: dict) -> dict:
        """The names of the controls in a window: enough to notice later that the app has changed."""
        hwnd = window.get("hwnd")
        if not hwnd:
            return {}
        try:
            from core import screen_reader as sr
            ctrls = sr._uia_controls(int(hwnd), budget=1.5, limit=80)
        except Exception:
            ctrls = []
        named = [[c.role, c.name[:60]] for c in ctrls if c.name][:60]
        return {"process": window.get("process", ""), "title": (window.get("title") or "")[:120], "controls": named}


# ═════════════════════════════════════════════════════════════════════════════
#  Windows low-level hooks
# ═════════════════════════════════════════════════════════════════════════════
class HookSource:
    """Installs WH_MOUSE_LL and WH_KEYBOARD_LL on a private thread. The callbacks only put small tuples on a queue."""
    WM_QUIT = 0x0012
    LLMHF_INJECTED = 0x01
    LLKHF_INJECTED = 0x10

    def __init__(self, out: "queue.Queue"):
        self.q = out
        self._tid = 0
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self.ok = False
        self.error = ""

    def start(self) -> bool:
        if not _WIN:
            self.error = "Teach Mode needs Windows."
            return False
        self._thread = threading.Thread(target=self._run, daemon=True, name="teach-hooks")
        self._thread.start()
        self._ready.wait(2.0)
        return self.ok

    def stop(self) -> None:
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)
        if self._thread:
            self._thread.join(2.0)

    def _run(self) -> None:
        from ctypes import wintypes
        try:
            from core import computer_observer as co
            co.ensure_default_desktop()
        except Exception:
            pass
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class MSLL(ctypes.Structure):
            _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

        class KBLL(ctypes.Structure):
            _fields_ = [("vk", wintypes.DWORD), ("scan", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.GetKeyState.restype = ctypes.c_short
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
        user32.GetKeyboardLayout.restype = ctypes.c_void_p
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        q = self.q
        buttons = {0x201: ("down", "left"), 0x202: ("up", "left"), 0x204: ("down", "right"), 0x205: ("up", "right"),
                   0x207: ("down", "middle"), 0x208: ("up", "middle")}

        def mouse_cb(n, wp, lp):
            try:
                if n == 0:
                    m = ctypes.cast(lp, ctypes.POINTER(MSLL)).contents
                    if wp in buttons:
                        q.put(("m", buttons[wp][0], buttons[wp][1], m.pt.x, m.pt.y, time.time()))
                    elif wp == 0x20A:
                        delta = ctypes.c_short((m.mouseData >> 16) & 0xFFFF).value
                        q.put(("w", delta, m.pt.x, m.pt.y, time.time()))
            except Exception:
                pass
            return user32.CallNextHookEx(None, n, wp, lp)

        def key_cb(n, wp, lp):
            try:
                if n == 0 and wp in (0x100, 0x104):
                    k = ctypes.cast(lp, ctypes.POINTER(KBLL)).contents
                    down = lambda vk: bool(user32.GetAsyncKeyState(vk) & 0x8000)
                    mods = tuple(n2 for n2, v in (("shift", 0x10), ("ctrl", 0x11), ("alt", 0x12)) if down(v))
                    if down(0x5B) or down(0x5C):
                        mods += ("win",)
                    caps = bool(user32.GetKeyState(0x14) & 1)
                    hkl = user32.GetKeyboardLayout(user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None))
                    q.put(("k", int(k.vk), int(k.scan), mods, caps, hkl, time.time()))
            except Exception:
                pass
            return user32.CallNextHookEx(None, n, wp, lp)

        self._mouse_proc, self._key_proc = HOOKPROC(mouse_cb), HOOKPROC(key_cb)   # kept alive for the hooks' lifetime
        self._tid = kernel32.GetCurrentThreadId()
        hmod = kernel32.GetModuleHandleW(None)
        hm = user32.SetWindowsHookExW(14, self._mouse_proc, hmod, 0)
        hk = user32.SetWindowsHookExW(13, self._key_proc, hmod, 0)
        self.ok = bool(hm and hk)
        if not self.ok:
            self.error = f"Windows refused the input hooks (error {ctypes.GetLastError()})."
            for h in (hm, hk):
                if h:
                    user32.UnhookWindowsHookEx(h)
            self._ready.set()
            return
        self._ready.set()
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.UnhookWindowsHookEx(hm)
            user32.UnhookWindowsHookEx(hk)


class HelperSource:
    """The hooks in their own process (hook_helper.py). Same interface as HookSource: start() / stop() / ok / error."""

    def __init__(self, out: "queue.Queue"):
        self.q = out
        self.proc: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self.ok = False
        self.error = ""

    @staticmethod
    def _python() -> str:
        exe = sys.executable or "python"
        low = exe.lower()
        if low.endswith("pythonw.exe") or "pythonw3" in os.path.basename(low):      # the windowless twin has no usable pipes on some installs
            cand = os.path.join(os.path.dirname(exe), os.path.basename(exe).lower().replace("pythonw", "python"))
            if os.path.exists(cand):
                return cand
        return exe

    def start(self, timeout: float = 6.0) -> bool:
        if not _WIN:
            self.error = "Teach Mode needs Windows."
            return False
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_helper.py")
        try:
            self.proc = subprocess.Popen([self._python(), "-u", "-I", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, creationflags=0x08000000)       # CREATE_NO_WINDOW
        except Exception as e:
            self.error = f"the watcher process did not start ({type(e).__name__}: {e})"
            return False
        ready = threading.Event()

        def read():
            try:
                for raw in self.proc.stdout:
                    try:
                        item = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    if not isinstance(item, list) or not item:
                        continue
                    if item[0] == "ready":
                        self.ok, self.error = bool(item[1]), str(item[2] or "")
                        ready.set()
                    elif item[0] == "m" and len(item) == 6:
                        self.q.put(("m", item[1], item[2], int(item[3]), int(item[4]), float(item[5])))
                    elif item[0] == "w" and len(item) == 5:
                        self.q.put(("w", int(item[1]), int(item[2]), int(item[3]), float(item[4])))
                    elif item[0] == "k" and len(item) == 7:
                        self.q.put(("k", int(item[1]), int(item[2]), tuple(item[3]), bool(item[4]), item[5] or None, float(item[6])))
            except Exception:
                pass
            ready.set()

        self._reader = threading.Thread(target=read, daemon=True, name="teach-helper-reader")
        self._reader.start()
        ready.wait(timeout)
        if not self.ok:
            self.error = self.error or "the watcher process did not answer"
            self.stop()
        return self.ok

    def stop(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.write(b"q")
            p.stdin.flush()
            p.stdin.close()
        except Exception:
            pass
        try:
            p.wait(2.0)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        if self._reader:
            self._reader.join(1.0)


def to_char(vk: int, scan: int, mods: tuple, caps: bool, hkl) -> str:
    """The character a key press makes in the user's keyboard layout ('' for none)."""
    if not _WIN:
        return ""
    try:
        state = (ctypes.c_ubyte * 256)()
        if "shift" in mods:
            state[0x10] = state[0xA0] = 0x80
        if caps:
            state[0x14] = 0x01
        if "ctrl" in mods and "alt" in mods:                 # AltGr
            state[0x11] = state[0x12] = state[0xA2] = state[0xA5] = 0x80
        buf = ctypes.create_unicode_buffer(8)
        fn = ctypes.windll.user32.ToUnicodeEx
        fn.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p]
        n = fn(vk, scan, state, buf, 8, 0x4, hkl)          # 0x4: do not change the keyboard state (dead keys)
        return buf.value[:n] if n > 0 else ""
    except Exception:
        return ""


class Recorder:
    """One Teach Mode session. start() → the user demonstrates → stop() returns the Demonstration."""

    def __init__(self, probe=None, on_stop_key: Optional[Callable[[], None]] = None, on_limit: Optional[Callable[[str], None]] = None):
        self.probe = probe
        self._on_stop_key = on_stop_key
        self._on_limit = on_limit
        self.builder: Optional[EventBuilder] = None
        self._q: "queue.Queue" = queue.Queue()
        self._hooks: Optional[HookSource] = None
        self._worker: Optional[threading.Thread] = None
        self._running = threading.Event()
        self.started_at = 0.0
        self.last_input_at = 0.0             # when the user last clicked, scrolled or pressed a key (any window)
        self.source = ""                     # "helper" | "in-process"
        self.error = ""

    @property
    def running(self) -> bool:
        return self._running.is_set()

    @property
    def event_count(self) -> int:
        return len(self.builder.demo.events) if self.builder else 0

    def start(self, task: str = "", hooks: bool = True) -> bool:
        if self.running:
            return True
        try:
            from core import vision
            vision._dpi_aware()                              # click positions in the same pixels the replay will use
        except Exception:
            pass
        self.builder = EventBuilder(self.probe or DesktopProbe(), on_limit=self._limit)
        self.builder.demo.task = task
        self._q = queue.Queue()
        self._running.set()
        self.started_at = time.time()
        self._worker = threading.Thread(target=self._work, daemon=True, name="teach-builder")
        self._worker.start()
        if hooks:
            self._hooks = HelperSource(self._q)
            self.source = "helper"
            if not self._hooks.start():
                why = self._hooks.error
                print(f"[Teach] watcher process unavailable ({why}); watching from inside JARVIS instead")
                self._hooks = HookSource(self._q)
                self.source = "in-process"
                if not self._hooks.start():
                    self.error = self._hooks.error or why or "Could not watch the mouse and keyboard."
                    self._running.clear()
                    self._q.put(None)
                    return False
            try:                                              # the window the user starts in is the first state
                fg = self.builder.probe.foreground()
                self._q.put(("f", fg, time.time()))
            except Exception:
                pass
        return True

    def _limit(self, why: str) -> None:
        if self._on_limit:
            threading.Thread(target=self._on_limit, args=(why,), daemon=True).start()

    def _work(self) -> None:
        b = self.builder
        try:
            import pythoncom
            pythoncom.CoInitialize()
        except Exception:
            pass
        while True:
            item = self._q.get()
            if item is None:
                break
            try:
                kind = item[0]
                if kind in ("m", "w", "k"):
                    self.last_input_at = time.time()
                if kind == "m":
                    _, phase, button, x, y, t = item
                    (b.mouse_down if phase == "down" else b.mouse_up)(x, y, button, t)
                elif kind == "w":
                    _, delta, x, y, t = item
                    b.wheel(delta, x, y, t)
                elif kind == "k":
                    _, vk, scan, mods, caps, hkl, t = item
                    if b.key(vk, to_char(vk, scan, mods, caps, hkl), mods, t) == "stop" and self._on_stop_key:
                        threading.Thread(target=self._on_stop_key, daemon=True).start()
                elif kind == "f":
                    _, win, t = item
                    if win and not b._own(win):
                        b._focus_check(win, t)
                if time.time() - self.started_at > MAX_SECONDS:
                    self._limit("time limit")
            except Exception as e:
                print(f"[Teach] event skipped: {type(e).__name__}: {e}")

    def stop(self, stopped_by: str = "user") -> Demonstration:
        if self._hooks:
            self._hooks.stop()
            self._hooks = None
        self._q.put(None)
        if self._worker:
            self._worker.join(5.0)
        self._running.clear()
        return self.builder.finish(stopped_by=stopped_by) if self.builder else Demonstration()
