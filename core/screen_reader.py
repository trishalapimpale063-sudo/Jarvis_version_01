"""
core/screen_reader.py — JARVIS's own eyes. Works with no API key and no internet.

Earlier versions could only "see" through a cloud vision model, so one exhausted quota meant
"I couldn't see your screen, sir". This module reads the screen on the PC itself:

    * picks the window the user actually means (never JARVIS itself, never a hidden shell window)
    * captures it at full resolution, keeping JARVIS's own windows out of the picture
    * Windows OCR  → every visible line and word, with exact screen positions
    * UI Automation → real buttons, text boxes and list items where the app exposes them
    * finds things by what they say ("Search", "Suresh M") or look like (Spotify's green Play button)

The cloud models are now an optional extra for understanding pictures, not a requirement for sight.
"""
from __future__ import annotations

import difflib
import os
import platform
import re
import tempfile
import threading
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional

from core import winrt_bridge

_WIN = platform.system() == "Windows"
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "EdgeUiInputWndClass",
                  "Windows.UI.Core.CoreWindow", "XamlExplorerHostIslandWindow", "TopLevelWindowForOverflowXamlIsland"}
_SHELL_TITLES = {"Program Manager", "Windows Input Experience", "Task Switching", "Battery Meter", "Network Flyout", "Volume Control"}
_SHELL_PROCS = {"textinputhost.exe", "searchhost.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe", "lockapp.exe"}
_KEEP_ROLES = {"Button", "Edit", "ComboBox", "ListItem", "MenuItem", "TabItem", "Hyperlink", "CheckBox", "RadioButton",
               "DataItem", "TreeItem", "Text", "Document", "SplitButton"}

_SEARCH_NAME = re.compile(r"\b(search|find|filter|look\s*up|query)\b", re.I)
# OCR often reads the magnifier icon in front of a placeholder as a stray letter ("Q Search"), so one is allowed.
_SEARCH_HINT = re.compile(r"^\W*(?:[a-z0-9]\W+)?(?:search\b|what do you want to (?:play|listen)|ask meta|type to search|filter\b|find(?:\s+(?:a|in|on)\b|\s*$))", re.I)


# ═════════════════════════════════════════════════════════════════════════════
#  Text matching (pure Python)
# ═════════════════════════════════════════════════════════════════════════════
def norm(s: str) -> str:
    return re.sub(r"[^\w]+", " ", (s or "").casefold(), flags=re.U).strip()


def tokens(s: str) -> list[str]:
    return [t for t in norm(s).split() if t]


def similar(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def tokens_present(needle: str, haystack: str, tolerance: float = 0.8) -> bool:
    """Every word of `needle` appears in `haystack`; OCR's small misreads are forgiven on longer words."""
    want, have = tokens(needle), tokens(haystack)
    if not want:
        return False
    for w in want:
        if w in have:
            continue
        if len(w) >= 4 and any(difflib.SequenceMatcher(None, w, h).ratio() >= tolerance for h in have):
            continue
        return False
    return True


# ═════════════════════════════════════════════════════════════════════════════
#  What was seen
# ═════════════════════════════════════════════════════════════════════════════
@dataclass
class Word:
    text: str
    l: int
    t: int
    r: int
    b: int


@dataclass
class Line:
    text: str
    words: list[Word]
    l: int
    t: int
    r: int
    b: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.l + self.r) // 2, (self.t + self.b) // 2


@dataclass
class Control:
    role: str
    name: str
    value: str
    l: int
    t: int
    r: int
    b: int
    enabled: bool = True

    @property
    def center(self) -> tuple[int, int]:
        return (self.l + self.r) // 2, (self.t + self.b) // 2


@dataclass
class View:
    hwnd: int = 0
    title: str = ""
    process: str = ""
    pid: int = 0
    left: int = 0
    top: int = 0
    width: int = 0
    height: int = 0
    image: Any = None
    lines: list[Line] = field(default_factory=list)
    controls: list[Control] = field(default_factory=list)
    hash: str = ""
    locked: bool = False

    def region(self, x0: float = 0.0, y0: float = 0.0, x1: float = 1.0, y1: float = 1.0) -> tuple[int, int, int, int]:
        """Fractions of this window → absolute screen rectangle."""
        return (self.left + int(self.width * x0), self.top + int(self.height * y0),
                self.left + int(self.width * x1), self.top + int(self.height * y1))

    def lines_in(self, box: tuple[int, int, int, int] | None) -> list[Line]:
        if box is None:
            return list(self.lines)
        l, t, r, b = box
        return [x for x in self.lines if l <= x.center[0] <= r and t <= x.center[1] <= b]

    def text(self, limit: int = 7000) -> str:
        seen, out = set(), []
        for ln in sorted(self.lines, key=lambda x: (round(x.t / 12), x.l)):
            k = norm(ln.text)
            if k and k not in seen:
                seen.add(k)
                out.append(ln.text.strip())
        for c in self.controls:
            if c.role in ("Edit", "Document") and c.value and norm(c.value) not in seen:
                seen.add(norm(c.value))
                out.append(c.value.strip())
        return "\n".join(out)[:limit]


# ═════════════════════════════════════════════════════════════════════════════
#  Which window does the user mean?
# ═════════════════════════════════════════════════════════════════════════════
def _cloaked(hwnd: int) -> bool:
    try:
        import ctypes
        val = ctypes.c_int(0)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(val), ctypes.sizeof(val))
        return val.value != 0
    except Exception:
        return False


def is_real_window(w) -> bool:
    """A window a person can actually see and mean — not a shell part, a hidden UWP frame or a tiny dialog."""
    if w is None or w.is_minimized or not w.is_visible or not w.title:
        return False
    if w.class_name in _SHELL_CLASSES or w.title in _SHELL_TITLES or (w.process_name or "").lower() in _SHELL_PROCS:
        return False
    if (w.rect[2] - w.rect[0]) < 240 or (w.rect[3] - w.rect[1]) < 160:
        return False
    return not _cloaked(w.hwnd)


def is_locked() -> bool:
    try:
        from core import computer_observer as co
        a = co.get_active_window()
        return bool(a and (a.process_name or "").lower() == "lockapp.exe")
    except Exception:
        return False


def target_window(app: str = ""):
    """The window to read or operate: the named app, else the foreground app, else the top app behind JARVIS."""
    if not _WIN:
        return None
    from core import computer_observer as co
    me = os.getpid()
    windows = co.list_windows(visible_only=True, skip_system=False)          # z-order: topmost first
    if app:
        q = app.lower().strip()
        pool = [w for w in windows if w.pid != me and is_real_window(w)]
        for test in (lambda w: q in (w.process_name or "").lower(), lambda w: q in (w.title or "").lower()):
            hit = next((w for w in pool if test(w)), None)
            if hit:
                return hit
        minimized = [w for w in windows if w.pid != me and w.is_minimized and (q in (w.process_name or "").lower() or q in (w.title or "").lower())]
        return minimized[0] if minimized else None
    active = co.get_active_window()
    if active is not None and active.pid != me and is_real_window(active):
        return active
    return next((w for w in windows if w.pid != me and is_real_window(w)), None)


# ═════════════════════════════════════════════════════════════════════════════
#  Capture
# ═════════════════════════════════════════════════════════════════════════════
class _OwnWindowsHidden:
    """For the instant of a capture, tell Windows to leave JARVIS's own windows out of the picture. They stay on
    the user's monitor, so nothing flickers or minimises."""

    def __init__(self, rect=None):
        self.ok = False
        self.hwnds: list[int] = []
        self.rect = rect                    # only windows overlapping this capture need hiding

    def _own_windows(self) -> list[int]:
        import win32gui
        import win32process
        me, found = os.getpid(), []

        def visit(hwnd, _):
            if win32gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == me:
                if self.rect is None:
                    found.append(hwnd)
                else:
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    if l < self.rect[2] and r > self.rect[0] and t < self.rect[3] and b > self.rect[1]:
                        found.append(hwnd)
            return True
        win32gui.EnumWindows(visit, None)
        return found

    def __enter__(self):
        if not _WIN:
            return self
        try:
            import ctypes
            u32 = ctypes.windll.user32
            self.hwnds = self._own_windows()
            self.ok = all(bool(u32.SetWindowDisplayAffinity(h, 0x11)) for h in self.hwnds) if self.hwnds else True
            if self.hwnds:
                time.sleep(0.09)
        except Exception:
            self.ok = False
        return self

    def __exit__(self, *_exc):
        try:
            import ctypes
            for h in self.hwnds:
                ctypes.windll.user32.SetWindowDisplayAffinity(h, 0)
        except Exception:
            pass
        return False


def _ahash(img) -> str:
    small = img.resize((32, 18)).convert("L")
    px = list(small.getdata())
    avg = sum(px) / len(px)
    return "".join("1" if p > avg else "0" for p in px)


def hash_distance(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(a, b)) if a and b else 999


def grab(rect=None):
    """Raw capture of a screen rectangle, or of everything. -> (PIL image, left, top)"""
    import mss
    from PIL import Image
    with mss.mss() as sct:
        virtual = sct.monitors[0]
        if rect is None:
            l, t, r, b = virtual["left"], virtual["top"], virtual["left"] + virtual["width"], virtual["top"] + virtual["height"]
        else:
            l, t = max(rect[0], virtual["left"]), max(rect[1], virtual["top"])
            r, b = min(rect[2], virtual["left"] + virtual["width"]), min(rect[3], virtual["top"] + virtual["height"])
        raw = sct.grab({"left": l, "top": t, "width": max(1, r - l), "height": max(1, b - t)})
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX"), l, t


# ═════════════════════════════════════════════════════════════════════════════
#  OCR
# ═════════════════════════════════════════════════════════════════════════════
def _prepare_for_ocr(img, accurate: bool = False):
    """Enlarge small UI text and turn dark themes (Spotify, WhatsApp dark, night-mode PDFs) into dark-on-light.
    accurate: enlarge 3x instead of 2x when it fits Windows OCR's 10,000-pixel limit (9-px text: 76% -> 83% of words)."""
    from PIL import Image, ImageOps
    w, h = img.size
    scale = 3 if accurate and max(w, h) * 3 <= 9600 else 2 if max(w, h) <= 2400 else 1
    grey = img.convert("L")
    if sum(grey.resize((64, 36)).getdata()) / (64 * 36) < 110:
        grey = ImageOps.invert(grey)
    if scale != 1:
        grey = grey.resize((w * scale, h * scale), Image.BICUBIC)
    return grey, scale


def parse_ocr(raw: list[dict], scale: float, left: int, top: int) -> list[Line]:
    """OCR output (image pixels) → lines in absolute screen pixels."""
    out = []
    for ln in raw or []:
        words = []
        for w in (ln.get("w") or []):
            try:
                x0, y0 = left + int(w["x"] / scale), top + int(w["y"] / scale)
                words.append(Word(str(w.get("t", "")), x0, y0, x0 + int(w["w"] / scale), y0 + int(w["h"] / scale)))
            except Exception:
                continue
        if words:
            out.append(Line(str(ln.get("t", "")), words, min(x.l for x in words), min(x.t for x in words),
                            max(x.r for x in words), max(x.b for x in words)))
    return out


# OCR mixes up shapes that look alike at screen size: "rn" and "m" (return -> retum), "rw" and "nu" (forward -> fonuard),
# "ri" and "n" (lyrics -> lyncs), a thin "l" dropped (shuffle -> shuffe), a final "s" read as ":" (options -> option:).
# A word is changed only when Windows' spell checker rejects it AND one of these swaps turns it into a real word, so
# names and Hinglish the dictionary does not know (Kesariya, bhejo) are left exactly as read.
_LOOKALIKE = [("m", "rn"), ("rn", "m"), ("nu", "rw"), ("nw", "rw"), ("n", "ri"), ("ri", "n"), ("cl", "d"), ("d", "cl"),
              ("li", "h"), ("h", "li"), ("vv", "w"), ("I", "l"), ("1", "l"), ("0", "o"), ("5", "s"), ("rv", "rw"),
              ("m", "rw"), ("mr", "rw"), ("f", "l"), (":", "a"), ("•", ""), ("·", "")]
_TOKEN = re.compile(r"^(?P<lead>[\"'(\[“‘]*)(?P<core>[A-Za-z][A-Za-z015I':•·]*[A-Za-z015I])(?P<tail>[^A-Za-z0-9]*)$")


def _variants(core: str, tail: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if tail[:1] in (":", ";") and core.isalpha():
        out.append((core + "s", tail[1:]))                    # options -> option:
    if tail[:1] in ("'", "’") and core.isalpha():
        out.append((core, tail[1:]))                          # velocity -> velocity'
    for a, b in _LOOKALIKE:
        i = core.find(a)
        while i >= 0:
            out.append((core[:i] + b + core[i + len(a):], tail))
            i = core.find(a, i + 1)
    if len(core) >= 4 and core.isalpha():
        for i in range(1, len(core)):
            out += [(core[:i] + "l" + core[i:], tail), (core[:i] + "i" + core[i:], tail)]
    seen, uniq = {(core, tail)}, []
    for v in out:
        if v not in seen and v[0].isalpha():
            seen.add(v)
            uniq.append(v)
    return uniq


def fix_lookalikes(lines: list[Line]) -> int:
    """Correct look-alike OCR mistakes in place. -> number of words changed (0 when the spell checker is unavailable)."""
    shapes: dict[str, tuple[str, str, str]] = {}
    for ln in lines:
        for w in ln.words:
            m = _TOKEN.match(w.text)
            if m and len(m.group("core")) >= 3 and not (m.group("core").isupper() and len(m.group("core")) <= 5):
                shapes[w.text] = (m.group("lead"), m.group("core"), m.group("tail"))
    if not shapes:
        return 0
    from core import spell
    first = spell.spelled_right(sorted({c for _l, c, _t in shapes.values()}))
    if not first:
        return 0
    bad = {tok: parts for tok, parts in shapes.items() if first.get(parts[1]) is False or parts[2][:1] in (":", ";", "'", "’")}
    options = {tok: _variants(core, tail) for tok, (_lead, core, tail) in bad.items()}
    asked = sorted({v for vs in options.values() for v, _t in vs if v not in first})[:4000]
    second = spell.spelled_right(asked) if asked else {}
    if second is None:
        return 0
    good = {**first, **second}
    fixed: dict[str, str] = {}
    for tok, vs in options.items():
        lead, core, tail = bad[tok]
        if first.get(core) and tail[:1] not in (":", ";", "'", "’"):
            continue
        if first.get(core) and tail[:1] in (":", ";"):
            continue                                          # a real word followed by a colon ("Note:") is left alone
        hits = [(v, t) for v, t in vs if good.get(v)]
        if hits:
            fixed[tok] = lead + hits[0][0] + hits[0][1]
    changed = 0
    for ln in lines:
        touched = False
        for w in ln.words:
            new = fixed.get(w.text)
            if new and new != w.text:
                w.text, touched = new, True
                changed += 1
        if touched:
            ln.text = " ".join(w.text for w in ln.words)
    return changed


def ocr_image(img, left: int = 0, top: int = 0, accurate: bool = False) -> list[Line]:
    """accurate=True: larger enlargement plus look-alike correction. Slower (about 0.1-0.4 s more), so it is used for
    reading the screen to the user and answering questions, not for the many quick looks while operating an app."""
    prepared, scale = _prepare_for_ocr(img, accurate)
    fd, path = tempfile.mkstemp(prefix="jarvis_ocr_", suffix=".png")
    os.close(fd)
    try:
        prepared.save(path, "PNG", compress_level=1)
        lines = parse_ocr(winrt_bridge.ocr_file(path), scale, left, top)
        if accurate and lines:
            try:
                n = fix_lookalikes(lines)
                if n:
                    print(f"[ScreenReader] corrected {n} look-alike word(s)")
            except Exception as e:
                print(f"[ScreenReader] look-alike check skipped: {type(e).__name__}: {e}")
        return lines
    except Exception as e:
        print(f"[ScreenReader] OCR error: {type(e).__name__}: {e}")
        return []
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# ═════════════════════════════════════════════════════════════════════════════
#  UI Automation
# ═════════════════════════════════════════════════════════════════════════════
# Some apps expose nothing to UI Automation, so asking again just burns its whole time budget on every look.
# WhatsApp's WebView2 window measured 0 controls after the full 2.5 s, on every look. Others are learned as they are seen.
_UIA_RECHECK_SECONDS = 600.0
_UIA_NEVER = ("whatsapp.root",)
_UIA_EMPTY: dict[str, float] = {}


def _uia_is_empty(process: str) -> bool:
    p = (process or "").lower()
    return any(x in p for x in _UIA_NEVER) or time.monotonic() < _UIA_EMPTY.get(p, 0.0)


def window_controls(hwnd: int, budget: float = 2.5, limit: int = 500) -> list[Control]:
    """Real controls from UI Automation, bounded in time because huge trees can take very long."""
    box: dict = {}

    def work():
        try:
            try:
                import pythoncom
                pythoncom.CoInitialize()
            except Exception:
                pass
            from pywinauto import Desktop
            found = []
            for el in Desktop(backend="uia").window(handle=hwnd).wrapper_object().descendants()[:limit * 3]:
                info = el.element_info
                role = info.control_type or ""
                if role not in _KEEP_ROLES:
                    continue
                r = info.rectangle
                if r.width() < 3 or r.height() < 3:
                    continue
                val = ""
                if role in ("Edit", "ComboBox", "Document"):
                    try:
                        val = str(el.iface_value.CurrentValue or "")
                    except Exception:
                        val = ""
                found.append(Control(role, (info.name or "").strip(), val, r.left, r.top, r.right, r.bottom, bool(info.enabled)))
                if len(found) >= limit:
                    break
            box["c"] = found
        except Exception as e:
            box["e"] = e

    t = threading.Thread(target=work, daemon=True, name="UIAHarvest")
    t.start()
    t.join(budget)
    return list(box.get("c") or [])


# ═════════════════════════════════════════════════════════════════════════════
#  Not reading the same pixels twice
# ═════════════════════════════════════════════════════════════════════════════
# Waits poll the screen, and OCR is by far the slowest part of a look. A capture is cheap, so one is still taken every time;
# the text is reused only when every pixel is identical, at the same place. Any change on screen changes the key, so a
# stale reading cannot be returned.
_OCR_CACHE: "OrderedDict[tuple, list[Line]]" = OrderedDict()
_OCR_CACHE_SIZE = 12
_ocr_lock = threading.Lock()
cache_stats = {"hits": 0, "misses": 0}


def _frame_key(img, left: int, top: int, hwnd: int) -> tuple:
    return (hwnd, left, top, img.size, zlib.crc32(img.tobytes()))


def _ocr_cached(key: tuple):
    with _ocr_lock:
        lines = _OCR_CACHE.get(key)
        if lines is None:
            cache_stats["misses"] += 1
            return None
        _OCR_CACHE.move_to_end(key)
        cache_stats["hits"] += 1
        return list(lines)


def _ocr_remember(key: tuple, lines: list[Line]) -> None:
    with _ocr_lock:
        _OCR_CACHE[key] = list(lines)
        while len(_OCR_CACHE) > _OCR_CACHE_SIZE:
            _OCR_CACHE.popitem(last=False)


# ═════════════════════════════════════════════════════════════════════════════
#  Look
# ═════════════════════════════════════════════════════════════════════════════
def perceive(hwnd_or_app=None, *, with_ocr: bool = True, with_controls: bool = True, region=None,
             accurate: bool = False, control_wait: float = 48.0) -> View:
    """Look at a window. hwnd_or_app: a window handle, an app name, a WindowInfo, or None for 'the user's window'.
    accurate: read the text as carefully as possible, at some extra time.
    control_wait: how much longer to wait for accessibility controls after OCR has finished."""
    from core import computer_observer as co
    from core import vision
    vision._dpi_aware()
    if not _WIN:
        return View()
    w = None
    if isinstance(hwnd_or_app, int):
        w = co._get_window_info(hwnd_or_app)
    elif isinstance(hwnd_or_app, str):
        w = target_window(hwnd_or_app)
    elif hwnd_or_app is not None:
        w = hwnd_or_app
    else:
        w = target_window()
    if w is not None and not isinstance(hwnd_or_app, int):
        w = co._get_window_info(w.hwnd) or w       # it may have moved or been restored since it was found
    if w is None:
        return View(locked=is_locked())
    rect = region or w.rect
    with _OwnWindowsHidden(rect):
        img, left, top = grab(rect)
    v = View(hwnd=w.hwnd, title=w.title, process=w.process_name, pid=w.pid, left=left, top=top,
             width=img.width, height=img.height, image=img, hash=_ahash(img))
    with_controls = with_controls and not _uia_is_empty(w.process_name)
    if with_ocr or with_controls:
        results: dict = {}
        jobs = []
        frame = _frame_key(img, left, top, w.hwnd) + (accurate,) if with_ocr else None
        cached = _ocr_cached(frame) if with_ocr else None
        if with_ocr and cached is None:
            jobs.append((threading.Thread(target=lambda: results.__setitem__("ocr", ocr_image(img, left, top, accurate=accurate)),
                                          daemon=True), 48.0))
        if with_controls:
            jobs.append((threading.Thread(target=lambda: results.__setitem__("uia", window_controls(w.hwnd)),
                                          daemon=True), control_wait))
        for job, _ in jobs:
            job.start()
        for job, timeout in jobs:
            job.join(timeout)
        if cached is not None:
            v.lines = cached
        elif with_ocr:
            v.lines = results.get("ocr") or []
            if v.lines:
                _ocr_remember(frame, v.lines)
        controls = results.get("uia")
        v.controls = controls or []
        if controls == []:
            _UIA_EMPTY[(w.process_name or "").lower()] = time.monotonic() + _UIA_RECHECK_SECONDS
    return v


def frac_rect(hwnd: int, x0: float, y0: float, x1: float, y1: float) -> tuple[int, int, int, int]:
    """A part of a window, given as fractions of it, in absolute screen pixels."""
    import win32gui
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    return l + int(w * x0), t + int(h * y0), l + int(w * x1), t + int(h * y1)


def wait_stable(rect, quiet: float = 0.3, timeout: float = 2.5, interval: float = 0.05) -> bool:
    """Wait until these pixels have stopped changing for `quiet` seconds. Watches the screen instead of guessing a delay."""
    import zlib
    import mss
    box = {"left": rect[0], "top": rect[1], "width": max(1, rect[2] - rect[0]), "height": max(1, rect[3] - rect[1])}
    end = time.monotonic() + timeout
    last, since = None, time.monotonic()
    with mss.mss() as sct:
        while True:
            sig = zlib.crc32(sct.grab(box).bgra)
            now = time.monotonic()
            if sig != last:
                last, since = sig, now
            elif now - since >= quiet:
                return True
            if now >= end:
                return False
            time.sleep(interval)


# ═════════════════════════════════════════════════════════════════════════════
#  Finding things
# ═════════════════════════════════════════════════════════════════════════════
@dataclass
class Found:
    x: int
    y: int
    label: str
    source: str               # uia | ocr | shape
    score: float = 1.0
    box: tuple[int, int, int, int] = (0, 0, 0, 0)


def _best_span(line: Line, query: str) -> tuple[float, int, int]:
    """Best run of consecutive words in a line for the query. -> (score, first, last)"""
    q_n = len(tokens(query)) or 1
    best = (0.0, 0, 0)
    n = len(line.words)
    for size in {max(1, q_n - 1), q_n, q_n + 1}:
        for i in range(0, max(1, n - size + 1)):
            j = min(n - 1, i + size - 1)
            s = similar(" ".join(w.text for w in line.words[i:j + 1]), query)
            if s > best[0]:
                best = (s, i, j)
    return best


def find_text(view: View, query: str, *, region=None, min_score: float = 0.74, exclude_near=None) -> Optional[Found]:
    """The on-screen text that best matches `query` (forgiving small OCR misreads)."""
    if not query.strip():
        return None
    best: Optional[Found] = None
    for ln in view.lines_in(region):
        if exclude_near and abs(ln.center[1] - exclude_near[1]) < 14 and abs(ln.center[0] - exclude_near[0]) < max(200, ln.r - ln.l):
            continue
        s, i, j = _best_span(ln, query)
        if s < min_score:
            continue
        ws = ln.words[i:j + 1]
        box = (min(w.l for w in ws), min(w.t for w in ws), max(w.r for w in ws), max(w.b for w in ws))
        if best is None or s > best.score + 0.001:
            best = Found((box[0] + box[2]) // 2, (box[1] + box[3]) // 2, " ".join(w.text for w in ws), "ocr", s, box)
    return best


def find_control(view: View, name: str, roles=None, min_score: float = 0.72) -> Optional[Found]:
    best: Optional[Found] = None
    for c in view.controls:
        if not c.enabled or (roles and c.role not in roles) or not c.name:
            continue
        s = similar(c.name, name)
        if norm(name) and norm(name) in norm(c.name):
            s = max(s, 0.86)
        if s >= min_score and (best is None or s > best.score):
            best = Found(*c.center, c.name, "uia", s, (c.l, c.t, c.r, c.b))
    return best


def locate(view: View, description: str) -> Optional[Found]:
    """Find an element by what it says: real controls first, then the visible text."""
    q = re.sub(r"\b(the|a|an|button|icon|link|tab|option|menu|box|field)\b", " ", description, flags=re.I)
    q = re.sub(r"\s+", " ", q).strip() or description
    return find_control(view, q) or find_text(view, q) or find_control(view, description) or find_text(view, description)


def find_search_field(view: View, *, include_address_bar: bool = False) -> Optional[Found]:
    """A visible search box: a real text field named 'search…', or placeholder text such as 'Search or start a new chat'."""
    for c in view.controls:
        if c.role not in ("Edit", "ComboBox") or not c.enabled:
            continue
        label = f"{c.name} {c.value}"
        if not _SEARCH_NAME.search(label) or (not include_address_bar and re.search(r"address", c.name, re.I)):
            continue
        return Found(*c.center, c.name or "search box", "uia", 1.0, (c.l, c.t, c.r, c.b))
    top_or_side = [ln for ln in view.lines if _SEARCH_HINT.search(ln.text) and len(ln.text) <= 48
                   and (ln.center[1] <= view.top + view.height * 0.45 or ln.center[0] <= view.left + view.width * 0.45)]
    if top_or_side:
        ln = min(top_or_side, key=lambda x: x.t)
        return Found(*ln.center, ln.text, "ocr", 0.9, (ln.l, ln.t, ln.r, ln.b))
    return None


def find_green_play_button(view: View) -> Optional[Found]:
    """Spotify's Play control is an icon with no text; it is the largest round bright-green shape in the window."""
    if view.image is None:
        return None
    try:
        import cv2
        import numpy as np
        arr = np.array(view.image.convert("RGB"))
        hsv = cv2.cvtColor(arr, cv2.COLOR_RGB2HSV)
        mask = cv2.inRange(hsv, (58, 110, 140), (86, 255, 255))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        n, _lab, stats, centroids = cv2.connectedComponentsWithStats(mask, 8)
        best, best_area = None, 0
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            side = max(w, h)
            if side < 28 or side > 140 or abs(w - h) > 0.2 * side:
                continue
            if area / (3.1416 * w * h / 4.0) < 0.62:             # the dark triangle removes part of the disc
                continue
            if area > best_area:
                best, best_area = (int(x + w / 2), int(y + h / 2), int(x), int(y), int(w), int(h)), int(area)
        if best is None:
            return None
        cx, cy, x, y, w, h = best
        return Found(view.left + cx, view.top + cy, "green Play button", "shape", 1.0,
                     (view.left + x, view.top + y, view.left + x + w, view.top + y + h))
    except Exception as e:
        print(f"[ScreenReader] green-button search failed: {type(e).__name__}: {e}")
        return None
