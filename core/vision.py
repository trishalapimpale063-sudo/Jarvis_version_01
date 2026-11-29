"""
core/vision.py — REAL screen reading.

What was wrong before: `observe_screen` returned only window titles, the screenshot was squashed to
1280x720 on monitor 1, and the image travelled through the realtime video channel, so the model often
"couldn't see" anything. Now:

  * capture() grabs the monitor that holds the active window (multi-monitor aware, DPI aware),
    up to 2000 px on the long side so small study-page text stays legible.
  * describe() / extract_question() send the image through the vision router (Gemini → OpenAI) and
    return TEXT as the tool result, so the voice model simply speaks what was read.
  * locate() asks for pointer coordinates in the 0-1000 normalised space that Gemini is trained on
    and maps them back to real screen pixels.
"""
from __future__ import annotations

import io
import json
import os
import platform
import re
import time
from dataclasses import dataclass

from core import llm_router as router

_WIN = platform.system() == "Windows"
_dpi_done = False


@dataclass
class Shot:
    data: bytes
    mime: str
    width: int                # encoded image size (px)
    height: int
    left: int                 # screen position of the captured region's top-left corner
    top: int
    region_w: int             # captured region size in real screen pixels
    region_h: int
    title: str = ""
    process: str = ""
    monitor: int = 1
    hash: str = ""

    def to_screen(self, nx: float, ny: float) -> tuple[int, int]:
        """Normalised 0..1000 (x → right, y ↓ down) → absolute screen pixels."""
        nx, ny = max(0.0, min(1000.0, float(nx))), max(0.0, min(1000.0, float(ny)))
        return (int(round(self.left + nx / 1000.0 * self.region_w)),
                int(round(self.top + ny / 1000.0 * self.region_h)))

    def as_image(self) -> tuple[bytes, str]:
        return self.data, self.mime


def _dpi_aware() -> None:
    global _dpi_done
    if _dpi_done or not _WIN:
        return
    _dpi_done = True
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)     # already set by Qt → harmless error
    except Exception:
        pass


def active_window_info() -> dict:
    if not _WIN:
        return {}
    try:
        from core import computer_observer as co
        w = co.get_active_window()
        if w:
            return {"title": w.title, "process": w.process_name, "pid": w.pid, "rect": tuple(w.rect), "hwnd": w.hwnd}
    except Exception:
        pass
    return {}


def _pick_monitor(mons: list, rect) -> int:
    if not rect or len(mons) <= 2:
        return 1
    l, t, r, b = rect
    best, best_i = -1, 1
    for i, m in enumerate(mons[1:], start=1):
        w = max(0, min(r, m["left"] + m["width"]) - max(l, m["left"]))
        h = max(0, min(b, m["top"] + m["height"]) - max(t, m["top"]))
        if w * h > best:
            best, best_i = w * h, i
    return best_i


def _ahash(img) -> str:
    small = img.resize((16, 9)).convert("L")
    px = list(small.getdata())
    avg = sum(px) / len(px)
    return "".join("1" if p > avg else "0" for p in px)


def hash_distance(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(a, b)) if a and b else 99


def _draw_grid(img):
    from PIL import ImageDraw
    d = ImageDraw.Draw(img, "RGBA")
    w, h = img.size
    for i in range(1, 10):
        x, y = int(w * i / 10), int(h * i / 10)
        d.line([(x, 0), (x, h)], fill=(255, 40, 40, 90), width=1)
        d.line([(0, y), (w, y)], fill=(255, 40, 40, 90), width=1)
        d.text((x + 2, 2), str(i * 100), fill=(255, 255, 0, 230))
        d.text((2, y + 2), str(i * 100), fill=(255, 255, 0, 230))
    return img


def _user_window_info() -> dict:
    """The window the user means: the foreground app, or the app right behind JARVIS when JARVIS has focus."""
    if not _WIN:
        return {}
    try:
        from core import screen_reader as sr
        w = sr.target_window()
        if w is not None:
            return {"title": w.title, "process": w.process_name, "pid": w.pid, "rect": tuple(w.rect), "hwnd": w.hwnd}
    except Exception:
        pass
    return active_window_info()


def shot_from_image(img, left: int, top: int, *, title: str = "", process: str = "", max_edge: int = 2000, quality: int = 88,
                    lossless: bool = False) -> Shot:
    """Encode an already-captured PIL image for the vision models.
    lossless: PNG instead of JPEG (for reading text: JPEG smears small letters and digits). Only up to about 2.4 megapixels."""
    from PIL import Image
    rw, rh = img.size
    digest = _ahash(img)
    scale = min(1.0, max_edge / float(max(rw, rh)))
    if scale < 1.0:
        img = img.resize((max(1, int(rw * scale)), max(1, int(rh * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    if lossless and img.width * img.height <= 2_400_000:
        img.convert("RGB").save(buf, "PNG", optimize=False, compress_level=6)
        mime = "image/png"
    else:
        img.save(buf, "JPEG", quality=quality, optimize=True)
        mime = "image/jpeg"
    return Shot(data=buf.getvalue(), mime=mime, width=img.width, height=img.height, left=left, top=top,
                region_w=rw, region_h=rh, title=title, process=process, hash=digest)


def capture(target: str = "active", *, max_edge: int = 2000, quality: int = 90, grid: bool = False,
            hide_own=None, show_own=None) -> Shot:
    """target: 'active' (monitor holding the user's window) | 'window' (just that window) | 'all'."""
    import mss
    from PIL import Image
    from core import screen_reader as sr
    _dpi_aware()
    info = _user_window_info()
    fg = active_window_info()
    own_in_front = bool(fg) and fg.get("pid") == os.getpid()
    minimised_self = False
    with sr._OwnWindowsHidden() as hidden:
        # Only if Windows refused to leave JARVIS out of the picture, fall back to minimising it.
        if own_in_front and hide_own and not hidden.ok:
            try:
                hide_own()
                minimised_self = True
            except Exception:
                pass
            time.sleep(0.6)
        try:
            with mss.mss() as sct:
                mons = sct.monitors
                idx = 0 if target == "all" else _pick_monitor(mons, info.get("rect"))
                mon = mons[idx]
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        finally:
            if minimised_self and show_own:
                try:
                    show_own()
                except Exception:
                    pass
    left, top = mon["left"], mon["top"]
    if target == "window" and info.get("rect"):
        l, t, r, b = info["rect"]
        l, t = max(l, left), max(t, top)
        r, b = min(r, left + img.width), min(b, top + img.height)
        if r - l > 50 and b - t > 50:
            img = img.crop((l - left, t - top, r - left, b - top))
            left, top = l, t
    rw, rh = img.size
    digest = _ahash(img)
    scale = min(1.0, max_edge / float(max(rw, rh)))
    if scale < 1.0:
        img = img.resize((max(1, int(rw * scale)), max(1, int(rh * scale))), Image.LANCZOS)
    if grid:
        img = _draw_grid(img)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True)
    return Shot(data=buf.getvalue(), mime="image/jpeg", width=img.width, height=img.height, left=left, top=top,
                region_w=rw, region_h=rh, title=info.get("title", ""), process=info.get("process", ""),
                monitor=idx, hash=digest)


# ═════════════════════════════════════════════════════════════════════════════
#  Understanding the image
# ═════════════════════════════════════════════════════════════════════════════
_READ_SYSTEM = ("You are the eyes of a desktop AI assistant. Read the screenshot carefully and accurately. "
                "Copy text EXACTLY as written (questions, answer options, code, numbers) — never paraphrase or "
                "'fix' it. If something is too small, blurry or cut off to read, say so instead of guessing. "
                "Never invent content that is not visible.")


def extract_json(text: str):
    """First JSON object/array in a model reply (handles ```json fences and chatter)."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    for opener, closer in (("{", "}"), ("[", "]")):
        s = t.find(opener)
        while s != -1:
            depth = 0
            for i in range(s, len(t)):
                depth += (t[i] == opener) - (t[i] == closer)
                if depth == 0:
                    try:
                        return json.loads(t[s:i + 1])
                    except Exception:
                        break
            s = t.find(opener, s + 1)
    return None


def _vision(prompt: str, shot: Shot, *, system: str = _READ_SYSTEM, timeout: float = 25.0) -> str:
    msgs = [{"role": "system", "content": system},
            {"role": "user", "content": prompt, "images": [shot.as_image()]}]
    return router.race(msgs, need_vision=True, tier="fast", budget=min(float(timeout), 13.0)).text.strip()


def bounded(fn, seconds: float, default=None):
    """Run `fn` but never wait longer than `seconds` — a slow cloud model must not stall what is already known."""
    import threading
    box: dict = {}

    def work():
        try:
            box["v"] = fn()
        except Exception as e:
            box["e"] = e
    t = threading.Thread(target=work, daemon=True, name="VisionBounded")
    t.start()
    t.join(seconds)
    if "e" in box:
        print(f"[Vision] cloud reading unavailable: {type(box['e']).__name__}: {str(box['e'])[:140]}")
    return box.get("v", default)


def describe(shot: Shot, question: str = "", ocr: str = "") -> str:
    task = (f'The user asks: "{question}"\nAnswer using ONLY what is visible, then add context that helps.'
            if question else
            "Describe the screen: which app/site is open, the main content, ALL readable text (headings, questions, "
            "options, code, numbers — verbatim), the buttons and input fields, and any dialog or error message.")
    hint = ("\n\nText read from this window by the PC's own OCR, top to bottom. Use it to get small print, names and numbers "
            "exactly right; if it disagrees with what you clearly see, trust the image:\n" + ocr[:5000]) if ocr else ""
    return _vision(f"Active window: {shot.title or 'unknown'} ({shot.process or 'unknown'}).\n{task}{hint}", shot)


def extract_question(shot: Shot, hint: str = "") -> dict:
    """Find the question(s) the user is studying on screen. -> {found, question, needs_image, subject}"""
    which = (f'The user says WHICH one: "{hint}". ' if hint else "If several are visible, take the one in focus / the first unanswered one. ")
    prompt = ('Find the question or problem the user is working on in this screenshot (study page, quiz, exam, '
              'assignment, coding task, form). ' + which +
              'Reply with ONE JSON object only:\n'
              '{"found": true/false, "question": "<full text EXACTLY as shown, including all options A/B/C/D, given data and code>", '
              '"needs_image": true if the answer depends on a diagram/graph/picture that text cannot capture, '
              '"subject": "math|physics|chemistry|biology|coding|language|general|other", "count": <number of questions visible>}')
    out = extract_json(_vision(prompt, shot))
    if not isinstance(out, dict):
        return {"found": False, "question": "", "needs_image": False, "subject": "general", "count": 0}
    out.setdefault("found", bool(out.get("question")))
    out["question"] = str(out.get("question") or "").strip()
    out["needs_image"] = bool(out.get("needs_image"))
    return out


def locate(shot: Shot, description: str) -> dict | None:
    """Find a UI element. -> {'x','y' (screen px), 'label', 'box'} or None."""
    prompt = (f'Find this UI element: "{description}".\n'
              'Reply with ONE JSON object only: {"found": true/false, "point": [y, x], "box": [ymin, xmin, ymax, xmax], "label": "<what you found>"}.\n'
              'All coordinates are integers normalised to 0-1000 relative to this image (0,0 = top-left, 1000,1000 = bottom-right). '
              'point = the centre of the element\'s clickable area.')
    out = extract_json(_vision(prompt, shot))
    if not isinstance(out, dict) or not out.get("found"):
        return None
    pt = out.get("point")
    if isinstance(pt, (list, tuple)) and len(pt) == 2:
        y, x = pt
    else:
        box = out.get("box")
        if not (isinstance(box, (list, tuple)) and len(box) == 4):
            return None
        y, x = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    sx, sy = shot.to_screen(x, y)
    return {"x": sx, "y": sy, "label": str(out.get("label") or description), "box": out.get("box")}


def window_summary(limit: int = 10) -> str:
    if not _WIN:
        return ""
    try:
        from core import computer_observer as co
        active = co.get_active_window()
        lines = [f"Active window: {active.title} [{active.process_name}]" if active else "Active window: unknown"]
        others = [w for w in co.list_windows(visible_only=True, skip_system=True) if not active or w.hwnd != active.hwnd][:limit]
        if others:
            lines.append("Other open windows: " + "; ".join(f"{w.title[:50]} [{w.process_name}]" for w in others))
        return "\n".join(lines)
    except Exception:
        return ""


def read_screen(question: str = "", target: str = "active", hide_own=None, show_own=None) -> str:
    """Everything JARVIS can tell about the screen right now, as text.

    The exact text comes from Windows OCR on this PC, so it works with no key and no quota. A cloud vision
    model, when one answers quickly, adds understanding of layout and pictures on top."""
    from core import screen_reader as sr
    parts = []
    wins = window_summary()
    if wins:
        parts.append(wins)
    if _WIN and sr.is_locked():
        parts.append("(The PC is locked, so only the lock screen is visible right now.)")
        return "\n".join(parts)
    try:
        view = sr.perceive(accurate=True, control_wait=0.25)
    except Exception as e:
        parts.append(f"(Screen capture failed: {type(e).__name__}: {str(e)[:160]})")
        return "\n".join(parts)
    ocr_text = view.text() if view.image is not None else ""
    understanding = ""
    if view.image is not None:
        shot = shot_from_image(view.image, view.left, view.top, title=view.title, process=view.process, lossless=True)
        understanding = bounded(lambda: describe(shot, question, ocr_text), 13.5, "") or ""
        if not understanding and ocr_text:
            print("[Vision] no vision model answered in time; returning the exact text only")
    if view.title:
        parts.append(f"Reading this window: {view.title} [{view.process}]")
    if understanding or ocr_text:
        body = []
        if understanding:
            body.append(understanding)
        if ocr_text:
            body.append("EXACT TEXT VISIBLE IN THE WINDOW (top to bottom):\n" + ocr_text)
        parts.append("ON-SCREEN CONTENT:\n" + "\n\n".join(body))
    else:
        parts.append("(The window shows no readable text.)")
    return "\n".join(parts)
