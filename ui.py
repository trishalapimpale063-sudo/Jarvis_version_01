from __future__ import annotations

import json
import math
import os
import platform
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from memory.conversation_manager import (
    load_conversation, append_message, 
)

if platform.system() == "Windows":
    _WIN_HIDE: dict = {"creationflags": subprocess.CREATE_NO_WINDOW}
else:
    _WIN_HIDE: dict = {}

from PyQt6.QtCore import (
    QPointF,
    QRectF, Qt, QTimer, pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush, QColor, QConicalGradient, QDragEnterEvent, QDropEvent, QFont,
    QKeySequence, QLinearGradient, QPainter, 
    QPen, QPixmap, QRadialGradient, QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QPushButton, QScrollArea, QSizePolicy, QSplitter,
    QStackedWidget, QTextEdit, QVBoxLayout, QWidget, QMessageBox,
)

# ── Which Mark this is ───────────────────────────────────────────────────────
# One constant, read by the window title, the header badge and the PROTOCOL
# panel. It used to be typed separately in each of those places, and they drifted:
# Mark 52 and 53 shipped showing "PROTOCOL XLIX" — the number from Mark 49 — and
# Mark 55 shipped titled "MARK 54". Deriving the protocol from the name means a
# release bump is this one line.
APP_VERSION  = "MARK LIII"
APP_PROTOCOL = APP_VERSION.split()[-1]

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent

BASE_DIR   = _base_dir()
CONFIG_DIR = BASE_DIR / "config"
API_FILE   = CONFIG_DIR / "api_keys.json"


def _read_full_config() -> dict:
    """Read api_keys.json config dict. Returns {} on any error."""
    try:
        return json.loads(API_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_DEFAULT_W, _DEFAULT_H = 1120, 760
_MIN_W,     _MIN_H     = 880, 580
_SIDEBAR_W             = 260
_LEFT_W                = 148
_RIGHT_W               = 340

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"


class C:
    # "Stark HUD" palette (Nov 2026 redesign): near-black blue-graphite base, ONE ice-cyan
    # accent that follows the user's hue picker, and a single warm amber kept for the
    # speaking state and warnings. Text is a cool off-white for readability, not neon.
    BG        = "#03070b"
    PANEL     = "#060d14"
    PANEL2    = "#08121b"
    BORDER    = "#13283a"
    BORDER_B  = "#1d4a63"
    BORDER_A  = "#173a50"
    PRI       = "#36d0f5"
    PRI_DIM   = "#1f7d99"
    PRI_GHO   = "#0a2230"
    ACC       = "#ffa94d"
    ACC2      = "#ffd58a"
    GREEN     = "#4fe3a6"
    GREEN_D   = "#2a9e72"
    RED       = "#ff5a6e"
    MUTED_C   = "#ff5a6e"
    TEXT      = "#d3ecf5"
    TEXT_DIM  = "#5f8193"
    TEXT_MED  = "#93b6c6"
    WHITE     = "#f0f9fc"
    DARK      = "#04090e"
    BAR_BG    = "#0b1823"
    # Legacy holographic constants (kept for compatibility; the HUD no longer paints magenta)
    MAGENTA         = "#ff007f"
    MAGENTA_BRIGHT  = "#ff3399"
    MAGENTA_CORE    = "#e0115f"
    MAGENTA_GLOW    = "#800040"
    CYAN_ELECTRIC   = "#00ffee"
    CYAN_GLOW       = "#00d4ff"


# Keys tied to the accent colour — status colours (ACC, GREEN, RED…) stay fixed
_HUE_LINKED = (
    "BG", "PANEL", "PANEL2", "BORDER", "BORDER_B", "BORDER_A",
    "PRI", "PRI_DIM", "PRI_GHO", "TEXT", "TEXT_DIM", "TEXT_MED",
    "WHITE", "DARK", "BAR_BG",
)
_PALETTE_DEFAULTS: dict[str, str] = {k: getattr(C, k) for k in _HUE_LINKED}

DEFAULT_UI_COLOR = _PALETTE_DEFAULTS["PRI"]


def apply_ui_accent(accent_hex: str) -> bool:
    """
    Re-derives the whole teal-family palette from the chosen accent colour
    (hue shift — brightness/saturation ratios are preserved, design stays intact).
    Painted elements (HUD, waveform, metrics) pick up the new colour on the next
    frame; stylesheet-based panels pick it up when they are rebuilt.
    """
    import colorsys

    accent_hex = (accent_hex or "").strip().lower()
    if not (accent_hex.startswith("#") and len(accent_hex) == 7):
        return False
    try:
        int(accent_hex[1:], 16)
    except ValueError:
        return False

    def _hsv(h: str) -> tuple[float, float, float]:
        r = int(h[1:3], 16) / 255
        g = int(h[3:5], 16) / 255
        b = int(h[5:7], 16) / 255
        return colorsys.rgb_to_hsv(r, g, b)

    base_h            = _hsv(_PALETTE_DEFAULTS["PRI"])[0]
    acc_h, acc_s, _av = _hsv(accent_hex)
    dh   = acc_h - base_h
    grey = acc_s < 0.08   # near-grey accent → the whole theme is desaturated

    for key, hex0 in _PALETTE_DEFAULTS.items():
        h, s, v = _hsv(hex0)
        if grey:
            s *= 0.15
        r, g, b = colorsys.hsv_to_rgb((h + dh) % 1.0, s, v)
        setattr(C, key, "#{:02x}{:02x}{:02x}".format(
            int(r * 255 + 0.5), int(g * 255 + 0.5), int(b * 255 + 0.5)))
    return True


def current_palette() -> dict[str, str]:
    """A snapshot of the accent-linked colours currently on class C."""
    return {k: getattr(C, k) for k in _HUE_LINKED}


def retheme_all_widgets(old: dict[str, str], new: dict[str, str]) -> None:
    """
    LIVE full theme change. Replaces the old palette colours with the new ones
    in EVERY widget's stylesheet across the app and repaints them. This way the
    colour change applies INSTANTLY across the whole interface — panels, buttons,
    borders included — not just the painted elements. No restart needed.
    """
    mapping = {old[k].lower(): new[k].lower()
               for k in old if old[k].lower() != new.get(k, old[k]).lower()}
    if not mapping:
        return
    app = QApplication.instance()
    if app is None:
        return
    # Freeze painting while ~hundreds of stylesheets are swapped; one repaint at the end
    # instead of one per widget keeps the colour change from stuttering.
    tops = [t for t in app.topLevelWidgets() if t.updatesEnabled()]
    for t in tops:
        t.setUpdatesEnabled(False)
    try:
        for w in app.allWidgets():
            try:
                ss = w.styleSheet()
                if ss:
                    s2 = ss
                    for o, n in mapping.items():
                        if o in s2:
                            s2 = s2.replace(o, n)
                    if s2 != ss:
                        w.setStyleSheet(s2)
            except Exception:
                pass
    finally:
        apply_app_stylesheet()          # scrollbars / tooltips follow the new accent too
        for t in tops:
            t.setUpdatesEnabled(True)   # re-enabling schedules a repaint of the whole window
        for w in app.allWidgets():
            try:
                w.update()
            except Exception:
                pass


def qcol(h: str, a: int = 255) -> QColor:
    c = QColor(h); c.setAlpha(a); return c


# ── Typography ───────────────────────────────────────────────────────────────
# Bahnschrift (ships with Windows 10/11) is a condensed DIN face: it reads as
# instrument-panel lettering, which is what the HUD labels want. Qt falls back to
# the default sans on systems without it. Consolas stays for code and logs.
F_HUD  = "Bahnschrift"
F_UI   = "Segoe UI"
F_MONO = "Consolas"


def hud_font(size: int, bold: bool = False, spacing: float = 0.0) -> QFont:
    """HUD label font with optional letter tracking (in px)."""
    f = QFont(F_HUD, size, QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    if spacing:
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, spacing)
    return f


def app_stylesheet() -> str:
    """App-wide defaults: slim glass scrollbars, tooltips, menus. Widget-level
    stylesheets still win where they set the same property."""
    return f"""
        QToolTip {{
            background: {C.PANEL2}; color: {C.TEXT};
            border: 1px solid {C.BORDER_B}; border-radius: 4px; padding: 4px 8px;
        }}
        QScrollBar:vertical {{ background: transparent; width: 6px; margin: 2px 0; border: none; }}
        QScrollBar::handle:vertical {{ background: {C.BORDER_B}; border-radius: 3px; min-height: 28px; }}
        QScrollBar::handle:vertical:hover {{ background: {C.PRI_DIM}; }}
        QScrollBar:horizontal {{ background: transparent; height: 6px; margin: 0 2px; border: none; }}
        QScrollBar::handle:horizontal {{ background: {C.BORDER_B}; border-radius: 3px; min-width: 28px; }}
        QScrollBar::handle:horizontal:hover {{ background: {C.PRI_DIM}; }}
        QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; border: none; background: none; }}
        QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
        QMenu {{ background: {C.PANEL2}; color: {C.TEXT}; border: 1px solid {C.BORDER_B}; padding: 4px; }}
        QMenu::item:selected {{ background: {C.PRI_GHO}; color: {C.WHITE}; }}
    """


def apply_app_stylesheet() -> None:
    app = QApplication.instance()
    if app is not None:
        try:
            app.setStyleSheet(app_stylesheet())
        except Exception:
            pass


# ── Windows GPU via NVML DLL (no subprocess, no console window) ──────────────
_nvml_lib: object = None   # cached ctypes DLL
_nvml_ok:  object = None   # None=untested, True=works, False=unavailable


def _nvml_gpu_windows() -> float:
    """Return NVIDIA GPU utilisation % using nvml.dll directly — zero subprocess."""
    global _nvml_lib, _nvml_ok
    if _nvml_ok is False:
        return -1.0
    try:
        import ctypes

        class _Util(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

        if _nvml_lib is None:
            for dll_name in ("nvml", r"C:\Windows\System32\nvml.dll"):
                try:
                    lib = ctypes.WinDLL(dll_name)
                    lib.nvmlInit_v2()
                    _nvml_lib = lib
                    break
                except Exception:
                    continue

        if _nvml_lib is None:
            import pynvml  # type: ignore
            pynvml.nvmlInit()
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            _nvml_ok = True
            return float(pynvml.nvmlDeviceGetUtilizationRates(h).gpu)

        dev = ctypes.c_void_p()
        _nvml_lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
        util = _Util()
        _nvml_lib.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(util))
        _nvml_ok = True
        return float(util.gpu)
    except Exception:
        _nvml_ok = False
        return -1.0


class _SysMetrics:
    def __init__(self):
        self.cpu  = 0.0
        self.mem  = 0.0
        self.net  = 0.0   
        self.gpu  = -1.0  
        self.tmp  = -1.0  
        self._lock = threading.Lock()
        self._last_net = psutil.net_io_counters()
        self._last_net_t = time.time()
        self._running = True
        # Probe caches — GPU (NVML) and temperature (WMI) are the expensive
        # queries; initialise their handles once and reuse them instead of
        # rebuilding a connection on every poll.
        self._slow_tick = 0            # gpu/temp refreshed every 3rd cycle
        self._pynvml    = None         # cached pynvml module + device handle
        self._pynvml_h  = None
        self._pynvml_ok = None         # None=untested, False=unavailable here
        self._nv_unix   = None         # cached (lib, dev) for Linux/macOS NVML
        self._wmi_conn  = None         # cached WMI connection (creating one is slow)
        self._wmi_ok    = None         # None=untested, False=unavailable here
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()

    def _loop(self):
        while self._running:
            try:
                self._update()
            except Exception:
                pass
            time.sleep(2.0)

    def _update(self):
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory().percent

        nc  = psutil.net_io_counters()
        now = time.time()
        dt  = now - self._last_net_t
        if dt > 0:
            sent = (nc.bytes_sent - self._last_net.bytes_sent) / dt
            recv = (nc.bytes_recv - self._last_net.bytes_recv) / dt
            net  = (sent + recv) / (1024 * 1024)
        else:
            net = 0.0
        self._last_net   = nc
        self._last_net_t = now

        # GPU and temperature change slowly and are the most expensive probes
        # (NVML / WMI) — refresh them every 3rd cycle (~6 s) instead of every
        # cycle, reusing the previous reading in between.
        self._slow_tick = (self._slow_tick + 1) % 3
        if self._slow_tick == 1:
            gpu = self._get_gpu()
            tmp = self._get_temp()
        else:
            gpu = self.gpu
            tmp = self.tmp

        with self._lock:
            self.cpu = cpu
            self.mem = mem
            self.net = net
            self.gpu = gpu
            self.tmp = tmp

    def _get_gpu(self) -> float:
        # pynvml — subprocess-free; initialise once and reuse the handle.
        # Re-initialising NVML on every poll is slow, so cache it and stop
        # retrying pynvml entirely once it proves unavailable here.
        if self._pynvml_ok is not False:
            try:
                if self._pynvml_h is None:
                    import pynvml  # type: ignore
                    pynvml.nvmlInit()
                    self._pynvml    = pynvml
                    self._pynvml_h  = pynvml.nvmlDeviceGetHandleByIndex(0)
                    self._pynvml_ok = True
                return float(self._pynvml.nvmlDeviceGetUtilizationRates(self._pynvml_h).gpu)
            except Exception:
                self._pynvml_ok = False

        # Windows: nvml.dll via ctypes (already cached in _nvml_gpu_windows)
        if _OS == "Windows":
            return _nvml_gpu_windows()

        # Linux / macOS: libnvidia-ml shared lib via ctypes — init once, reuse
        try:
            import ctypes

            class _Util(ctypes.Structure):
                _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

            if self._nv_unix is None:
                _lib = "libnvidia-ml.so.1" if _OS == "Linux" else "libnvidia-ml.dylib"
                nv = ctypes.CDLL(_lib)
                nv.nvmlInit_v2()
                dev = ctypes.c_void_p()
                nv.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
                self._nv_unix = (nv, dev)

            nv, dev = self._nv_unix
            u = _Util()
            nv.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(u))
            return float(u.gpu)
        except Exception:
            pass

        return -1.0   # N/A — zero subprocess on all platforms

    def _get_temp(self) -> float:
        # psutil — works on Linux; occasionally Windows with driver support
        try:
            temps = psutil.sensors_temperatures()
            for name in ["coretemp", "k10temp", "cpu_thermal", "acpitz",
                         "cpu-thermal", "zenpower", "it8688"]:
                if name in temps and temps[name]:
                    return temps[name][0].current
            for entries in temps.values():
                if entries:
                    return entries[0].current
        except Exception:
            pass

        # Windows: wmi module (pure Python COM, zero subprocess). Reuse a single
        # connection — building a fresh wmi.WMI() on every poll spins up a COM
        # connection each time and is very slow. Give up after one failure.
        if _OS == "Windows" and self._wmi_ok is not False:
            try:
                if self._wmi_conn is None:
                    import wmi  # type: ignore
                    self._wmi_conn = wmi.WMI(namespace="root/wmi")
                tz = self._wmi_conn.MSAcpi_ThermalZoneTemperature()
                if tz:
                    return (tz[0].CurrentTemperature / 10.0) - 273.15
            except Exception:
                self._wmi_ok   = False
                self._wmi_conn = None

        return -1.0   # N/A — zero subprocess on all platforms

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "cpu": self.cpu,
                "mem": self.mem,
                "net": self.net,
                "gpu": self.gpu,
                "tmp": self.tmp,
            }


_metrics = _SysMetrics()

class HudCanvas(QWidget):
    def __init__(self, face_path: str, assistant_name: str = "J.A.R.V.I.S", parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMinimumSize(300, 300)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.muted    = False
        self.speaking = False
        self.state    = "INITIALISING"
        self._assistant_name = assistant_name
        # Space covered by the chat header (top) and the message box (bottom). The HUD
        # frame, corner labels, status line and waveform are laid out BETWEEN them so
        # they are no longer printed over / hidden behind those widgets.
        self._safe_top = 0
        self._safe_bot = 0

        self._tick       = 0
        self._emo_color  = "#00d4ff"
        self._emo_target = 0.0
        self._emo_disp   = 0.0
        self._emo_until  = 0.0
        self._scale      = 1.0
        self._tgt_scale  = 1.0
        self._halo       = 55.0
        self._tgt_halo   = 55.0
        self._last_t     = time.time()
        self._scan       = 0.0
        self._scan2      = 180.0
        self._rings      = [0.0, 120.0, 240.0]
        self._pulses: list[float] = [0.0, 50.0, 100.0]
        self._blink      = True
        self._blink_tick = 0
        self._particles: list[list[float]] = []
        self._face_px: QPixmap | None = None
        # Rescaled-face cache: the smooth rescale is expensive, so we keep the
        # last result and only rebuild it when the (quantised) size changes.
        self._face_cache: QPixmap | None = None
        self._face_cache_sz = -1
        # Static layer (background, vignette, grid, reference rings, tick dial,
        # corner brackets), pre-rendered once per size/theme into a pixmap so
        # paintEvent blits it in one call instead of hundreds of draw calls.
        self._grid_cache: QPixmap | None = None
        self._grid_key = None
        # Telemetry arcs around the dial (smoothed CPU / MEM %, read every ~0.5 s).
        self._tel_cpu = 0.0
        self._tel_mem = 0.0
        self._tel_tgt = (0.0, 0.0)
        # Repaint throttle counter (idle frames drop to ~20 Hz — see _step()).
        self._paint_tick = 0
        self._load_face(face_path)

        # Live audio reactivity: _live_amp is written from the audio threads
        # (0.0–1.0), _amp_disp is the smoothed value the paint code reads.
        self._live_amp  = 0.0
        self._amp_disp  = 0.0
        self._base_scale = 1.0    # slow "breathing" target; amp is added per-frame
        self._base_halo  = 55.0

        self._tmr = QTimer(self)
        self._tmr.timeout.connect(self._step)
        self._tmr.start(16)

    def set_audio_level(self, level: float) -> None:
        """Thread-safe entry point for the audio threads. Stores the louder of
        the incoming level and the current value so brief gaps between chunks
        don't make the waveform stutter; _step() decays it back down."""
        try:
            lv = float(level)
        except (TypeError, ValueError):
            return
        if lv < 0.0:
            lv = 0.0
        elif lv > 1.0:
            lv = 1.0
        if lv > self._live_amp:
            self._live_amp = lv

    def _load_face(self, path: str):
        try:
            from PIL import Image, ImageDraw
            import io
            img = Image.open(path).convert("RGBA")
            sz  = min(img.size)
            img = img.resize((sz, sz), Image.LANCZOS)
            mk  = Image.new("L", (sz, sz), 0)
            ImageDraw.Draw(mk).ellipse((2, 2, sz - 2, sz - 2), fill=255)
            img.putalpha(mk)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            px = QPixmap(); px.loadFromData(buf.getvalue())
            self._face_px = px
        except Exception:
            self._face_px = None
        # New source image → drop the rescaled cache so it rebuilds on next paint.
        self._face_cache    = None
        self._face_cache_sz = -1

    def set_safe_insets(self, top: int, bottom: int) -> None:
        top, bottom = max(0, int(top)), max(0, int(bottom))
        if (top, bottom) != (self._safe_top, self._safe_bot):
            self._safe_top, self._safe_bot = top, bottom
            self.update()

    def _eff_height(self) -> int:
        """Height of the band the HUD artwork is laid out in (full height if too small to inset)."""
        h = self.height() - self._safe_top - self._safe_bot
        return h if h >= 260 else self.height()

    def _eff_top(self) -> int:
        return self._safe_top if self._eff_height() != self.height() else 0

    def _make_grid(self, W: int, H: int) -> QPixmap:
        """Pre-render everything in the HUD that does not move: deep background,
        vignette, dot grid, faint scanlines, reference rings, the degree dial and
        the corner brackets/labels. paintEvent blits this in one call, so the
        per-frame cost is only the moving parts (the dial alone used to be 180
        drawLine() calls every frame)."""
        W, H = max(1, W), max(1, H)
        pm = QPixmap(W, H)
        pm.fill(qcol(C.BG))
        gp = QPainter(pm)
        gp.setRenderHint(QPainter.RenderHint.Antialiasing)
        pc = C.MUTED_C if self.muted else C.PRI

        top, eh = self._eff_top(), self._eff_height()
        cx, cy = W / 2, top + eh / 2
        fw = min(W, eh)

        # Depth: a faint accent bloom behind the reactor fading to near-black.
        bloom = QRadialGradient(cx, cy, max(W, H) * 0.62)
        bloom.setColorAt(0.0, qcol(pc, 26))
        bloom.setColorAt(0.35, qcol(pc, 9))
        bloom.setColorAt(1.0, qcol(pc, 0))
        gp.fillRect(0, 0, W, H, bloom)

        # Dot grid, brighter near the centre so it reads as a lit floor.
        for x in range(16, W, 32):
            for y in range(16, H, 32):
                d = math.hypot(x - cx, y - cy) / max(1.0, fw * 0.9)
                a = int(max(10, 70 * (1.0 - min(1.0, d))))
                gp.setPen(QPen(qcol(C.PRI_DIM, a), 1.2))
                gp.drawPoint(QPointF(x, y))

        # Scanlines — barely there; gives the CRT/hologram texture.
        gp.setPen(QPen(QColor(0, 0, 0, 34), 1))
        for y in range(0, H, 3):
            gp.drawLine(0, y, W, y)

        # Vignette: pull the corners down so the centre has depth.
        vig = QRadialGradient(cx, cy, max(W, H) * 0.75)
        vig.setColorAt(0.0, QColor(0, 0, 0, 0))
        vig.setColorAt(0.55, QColor(0, 0, 0, 40))
        vig.setColorAt(1.0, QColor(0, 0, 0, 200))
        gp.fillRect(0, 0, W, H, vig)

        # Reference rings (static, hairline).
        gp.setBrush(Qt.BrushStyle.NoBrush)
        for r_frac, a in ((0.49, 70), (0.43, 34), (0.37, 26), (0.31, 40), (0.255, 22)):
            r = fw * r_frac
            gp.setPen(QPen(qcol(pc, a), 1))
            gp.drawEllipse(QPointF(cx, cy), r, r)

        # Degree dial on the outer ring.
        t_out = fw * 0.49
        for deg in range(0, 360, 2):
            rad = math.radians(deg)
            if deg % 30 == 0:
                inn, col, w = t_out - 11, qcol(pc, 210), 1.6
            elif deg % 10 == 0:
                inn, col, w = t_out - 6, qcol(pc, 120), 1.0
            else:
                inn, col, w = t_out - 3, qcol(C.PRI_DIM, 70), 0.8
            gp.setPen(QPen(col, w))
            gp.drawLine(QPointF(cx + t_out * math.cos(rad), cy - t_out * math.sin(rad)),
                        QPointF(cx + inn * math.cos(rad), cy - inn * math.sin(rad)))
        gp.setFont(hud_font(7, spacing=1.0))
        gp.setPen(QPen(qcol(C.TEXT_DIM), 1))
        for deg, lbl in ((0, "090"), (90, "000"), (180, "270")):      # no "180": the waveform sits there
            rad = math.radians(deg)
            rr = t_out - 22
            gp.drawText(QRectF(cx + rr * math.cos(rad) - 16, cy - rr * math.sin(rad) - 7, 32, 14),
                        Qt.AlignmentFlag.AlignCenter, lbl)

        # Corner brackets + labels.
        bl = 22
        hl, hr = cx - fw / 2 + 10, cx + fw / 2 - 10
        ht, hb = cy - fw / 2 + 10, cy + fw / 2 - 10
        for wdt, a in ((5, 30), (1.6, 220)):          # soft glow pass, then the crisp line
            pen = QPen(qcol(pc, a), wdt)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            gp.setPen(pen)
            for bx, by, dx, dy in [(hl, ht, 1, 1), (hr, ht, -1, 1), (hl, hb, 1, -1), (hr, hb, -1, -1)]:
                gp.drawLine(QPointF(bx, by), QPointF(bx + dx * bl, by))
                gp.drawLine(QPointF(bx, by), QPointF(bx, by + dy * bl))
        gp.setFont(hud_font(7, spacing=1.2))
        gp.setPen(QPen(qcol(C.TEXT_DIM), 1))
        gp.drawText(QRectF(hl + 6, ht + 4, 190, 14), Qt.AlignmentFlag.AlignLeft, "SYS.LOC  //  0x48F")
        gp.drawText(QRectF(hr - 196, ht + 4, 190, 14), Qt.AlignmentFlag.AlignRight, "FREQ  16.0 kHz")
        gp.drawText(QRectF(hl + 6, hb - 18, 190, 14), Qt.AlignmentFlag.AlignLeft, "NEURAL  //  ACTIVE")
        gp.drawText(QRectF(hr - 196, hb - 18, 190, 14), Qt.AlignmentFlag.AlignRight, f"PROTOCOL  //  {APP_PROTOCOL}")
        gp.end()
        return pm

    # How each mood moves: (pulse speed, glow size, expanding rings?)
    _EMO_MOTION = {"excited": (0.17, 1.22, True), "surprised": (0.24, 1.28, True), "proud": (0.09, 1.20, True),
                   "cheerful": (0.12, 1.12, False), "happy": (0.10, 1.10, False), "playful": (0.20, 1.14, False),
                   "relieved": (0.05, 1.08, False), "warm": (0.05, 1.04, False), "caring": (0.04, 0.98, False),
                   "calm": (0.03, 0.94, False), "apologetic": (0.04, 0.88, False), "concerned": (0.10, 0.96, False),
                   "thoughtful": (0.05, 0.98, False), "curious": (0.08, 1.02, False), "focused": (0.07, 1.0, False),
                   "determined": (0.11, 1.08, False)}

    def set_emotion(self, color: str, level: float = 0.6, name: str = "", emoji: str = ""):
        """Tint and move the reactor glow with JARVIS's current mood; it fades out on its own."""
        self._emo_color = color or "#00d4ff"
        self._emo_target = max(0.0, min(1.0, float(level)))
        self._emo_until = time.time() + 9.0
        self._emo_name = name or ""
        self._emo_emoji = emoji or ""

    def _step(self):
        self._tick += 1
        now = time.time()
        if now > self._emo_until:
            self._emo_target = 0.0
        self._emo_disp += (self._emo_target - self._emo_disp) * 0.06

        # ── Live audio reactivity ────────────────────────────────────────────
        # Audio threads push peaks into _live_amp; decay it toward silence so
        # gaps between chunks fade out instead of freezing, then smooth it.
        self._live_amp *= 0.86
        self._amp_disp += (self._live_amp - self._amp_disp) * 0.45
        amp = self._amp_disp

        # Slow "breathing" base target (random shimmer), refreshed on a timer.
        if now - self._last_t > (0.12 if self.speaking else 0.5):
            if self.speaking:
                self._base_scale = 1.03
                self._base_halo  = 122.0
            elif self.muted:
                self._base_scale = random.uniform(0.998, 1.002)
                self._base_halo  = random.uniform(15, 28)
            else:
                self._base_scale = random.uniform(1.001, 1.008)
                self._base_halo  = random.uniform(48, 68)
            self._last_t = now

        # Every frame, the live audio level lifts the target on top of the base
        # — this is what makes the core visibly pulse to the actual voice.
        if self.muted:
            self._tgt_scale, self._tgt_halo = self._base_scale, self._base_halo
        elif self.speaking:
            self._tgt_scale = self._base_scale + amp * 0.13
            self._tgt_halo  = self._base_halo  + amp * 95.0
        else:
            self._tgt_scale = self._base_scale + amp * 0.06
            self._tgt_halo  = self._base_halo  + amp * 75.0

        sp = 0.38 if self.speaking else (0.30 if amp > 0.02 else 0.15)
        self._scale += (self._tgt_scale - self._scale) * sp
        self._halo  += (self._tgt_halo  - self._halo)  * sp

        # Rings/scanners spin faster while speaking, reacting to loudness.
        boost  = 1.0 + amp * 1.6
        speeds = ([1.3, -0.9, 2.0] if self.speaking else [0.55, -0.35, 0.9])
        for i, spd in enumerate(speeds):
            self._rings[i] = (self._rings[i] + spd * boost) % 360

        self._scan  = (self._scan  + (3.0 if self.speaking else 1.3) * boost) % 360
        self._scan2 = (self._scan2 + (-2.0 if self.speaking else -0.75) * boost) % 360

        fw  = min(self.width(), self._eff_height())
        lim = fw * 0.74
        spd = 4.2 if self.speaking else 2.0
        self._pulses = [r + spd for r in self._pulses if r + spd < lim]
        if len(self._pulses) < 3 and random.random() < (0.07 if self.speaking else 0.025):
            self._pulses.append(0.0)

        if self.speaking and random.random() < 0.28:
            cx, cy = self.width() / 2, self._eff_height() / 2
            ang = random.uniform(0, 2 * math.pi)
            r_s = fw * 0.28
            self._particles.append([
                cx + math.cos(ang) * r_s, cy + math.sin(ang) * r_s,
                math.cos(ang) * random.uniform(0.9, 2.4),
                math.sin(ang) * random.uniform(0.9, 2.4) - 0.4, 1.0,
            ])
        self._particles = [
            [p[0]+p[2], p[1]+p[3], p[2]*0.97, p[3]*0.97, p[4]-0.028]
            for p in self._particles if p[4] > 0
        ]

        # Telemetry arcs: sample the shared metrics every ~0.5 s, ease toward them.
        if self._tick % 30 == 0:
            try:
                snap = _metrics.snapshot()
                self._tel_tgt = (float(snap.get("cpu", 0.0)), float(snap.get("mem", 0.0)))
            except Exception:
                pass
        self._tel_cpu += (self._tel_tgt[0] - self._tel_cpu) * 0.08
        self._tel_mem += (self._tel_tgt[1] - self._tel_mem) * 0.08

        self._blink_tick += 1
        if self._blink_tick >= 38:
            self._blink = not self._blink
            self._blink_tick = 0
            _blinked = True
        else:
            _blinked = False

        # Repaint throttling — advancing the animation state above is cheap at
        # 60 Hz, but the paint is heavy. Repaint every frame while something is
        # actually happening (speaking, audio, thinking) or when the blink
        # toggles; otherwise drop to ~20 Hz so an idle HUD stops pinning a CPU
        # core. The visuals stay smooth because the state keeps stepping.
        self._paint_tick = (self._paint_tick + 1) % 3
        active = (self.speaking or amp > 0.02
                  or self.state in ("THINKING", "PROCESSING"))
        if active or _blinked or self._paint_tick == 0:
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():      # device not ready (e.g. 0-size during layout) — skip cleanly
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        W, H = self.width(), self.height()
        cx = W / 2

        # 1. Static layer (background, grid, dial, brackets) — one blit.
        _gkey = (W, H, self._safe_top, self._safe_bot, C.PRI, C.BG, C.PRI_GHO, bool(self.muted))
        if self._grid_cache is None or self._grid_key != _gkey:
            self._grid_cache = self._make_grid(W, H)
            self._grid_key   = _gkey
        p.drawPixmap(0, 0, self._grid_cache)

        # Everything below is the HUD artwork: lay it out between chat header and message box.
        _top = self._eff_top()
        if _top or self._eff_height() != H:
            p.translate(0, _top)
            H = self._eff_height()
        cy = H / 2
        fw = min(W, H)

        pc   = C.MUTED_C if self.muted else C.PRI
        halo = max(0.0, min(1.0, self._halo / 140.0))      # 0..1 "energy" of the frame
        amp  = self._amp_disp
        p.setBrush(Qt.BrushStyle.NoBrush)

        def _pen(col: QColor, w: float, flat: bool = True) -> QPen:
            pen = QPen(col, w)
            if flat:
                pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            return pen

        # 2. Radar sweep — a soft conical wedge trailing a bright leading edge.
        sr = fw * 0.485
        srect = QRectF(cx - sr, cy - sr, sr * 2, sr * 2)
        trail = 70 if self.speaking else 48
        cg = QConicalGradient(cx, cy, self._scan)
        cg.setColorAt(0.0, qcol(pc, 0))
        cg.setColorAt(1.0 - trail / 360.0, qcol(pc, 0))
        cg.setColorAt(0.999, qcol(pc, int(26 + 40 * halo)))
        cg.setColorAt(1.0, qcol(pc, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(cg))
        p.drawPie(srect, int((self._scan - trail) * 16), int(trail * 16))
        p.setBrush(Qt.BrushStyle.NoBrush)
        _ra = math.radians(self._scan)
        p.setPen(_pen(qcol(pc, int(110 + 100 * halo)), 1.2, flat=False))
        p.drawLine(QPointF(cx + fw * 0.24 * math.cos(_ra), cy - fw * 0.24 * math.sin(_ra)),
                   QPointF(cx + sr * math.cos(_ra), cy - sr * math.sin(_ra)))

        # 3. Pulse rings expanding outward.
        lim = fw * 0.74
        for pr in self._pulses:
            a = max(0, int(150 * (1.0 - pr / lim)))
            p.setPen(_pen(qcol(pc, a), 1.0, flat=False))
            p.drawEllipse(QPointF(cx, cy), pr, pr)

        # 4. Rotating segmented arc rings, each with a soft glow pass underneath.
        for idx, (r_frac, w_r, arc_l, gap) in enumerate(
            [(0.455, 2.4, 95, 85), (0.395, 1.8, 70, 50), (0.335, 1.4, 50, 40)]
        ):
            ring_r = fw * r_frac
            rect   = QRectF(cx - ring_r, cy - ring_r, ring_r * 2, ring_r * 2)
            a_val  = int((120 + 120 * halo) * (1.0 - idx * 0.18))
            for pw, pa in ((w_r + 6, int(a_val * 0.16)), (w_r, a_val)):
                p.setPen(_pen(qcol(pc, max(0, min(255, pa))), pw))
                angle = self._rings[idx]
                while angle < self._rings[idx] + 360:
                    p.drawArc(rect, int(angle * 16), int(arc_l * 16))
                    angle += arc_l + gap
            # A node riding each ring (with a halo dot).
            na = math.radians(self._rings[idx] + arc_l)
            nx, ny = cx + ring_r * math.cos(na), cy - ring_r * math.sin(na)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(qcol(pc, 50)))
            p.drawEllipse(QPointF(nx, ny), 5.5, 5.5)
            p.setBrush(QBrush(qcol(C.WHITE, 230)))
            p.drawEllipse(QPointF(nx, ny), 2.0, 2.0)
            p.setBrush(Qt.BrushStyle.NoBrush)

        # 5. Telemetry arcs on the outer dial: CPU on the left, MEM on the right.
        tr = fw * 0.515
        trect = QRectF(cx - tr, cy - tr, tr * 2, tr * 2)
        for val, start, span, label, align in (
                (self._tel_cpu, 225, -90, "CPU", Qt.AlignmentFlag.AlignRight),   # left side, fills upward
                (self._tel_mem, -45,  90, "MEM", Qt.AlignmentFlag.AlignLeft)):   # right side, fills upward
            p.setPen(_pen(qcol(C.BORDER_B, 150), 3))
            p.drawArc(trect, int(start * 16), int(span * 16))            # track
            frac = max(0.0, min(1.0, val / 100.0))
            col = C.RED if val > 85 else (C.ACC if val > 65 else pc)
            if frac > 0.003:
                p.setPen(_pen(qcol(col, 60), 8))
                p.drawArc(trect, int(start * 16), int(span * frac * 16))
                p.setPen(_pen(qcol(col, 230), 3))
                p.drawArc(trect, int(start * 16), int(span * frac * 16))
            ea = math.radians(start)
            lx, ly = cx + (tr + 8) * math.cos(ea), cy - (tr + 8) * math.sin(ea)
            box = QRectF(lx - 70 if align == Qt.AlignmentFlag.AlignRight else lx, ly - 2, 70, 30)
            p.setFont(hud_font(7, spacing=1.2))
            p.setPen(QPen(qcol(C.TEXT_DIM), 1))
            p.drawText(box, align | Qt.AlignmentFlag.AlignTop, label)
            p.setFont(hud_font(10, bold=True))
            p.setPen(QPen(qcol(col if val > 65 else C.TEXT), 1))
            p.drawText(box.adjusted(0, 11, 0, 0), align | Qt.AlignmentFlag.AlignTop, f"{val:3.0f}%")

        # 6. Emotion aura — soft glow behind the reactor that follows JARVIS's mood.
        #    Kept low-alpha on purpose: mood colours can be vivid, the aura should only tint.
        if self._emo_disp > 0.02:
            p.save()
            _ec = QColor(self._emo_color)
            _speed, _size, _rings = self._EMO_MOTION.get(getattr(self, "_emo_name", ""), (0.06, 1.0, False))
            _ar = fw * (0.60 * _size + 0.05 * math.sin(self._tick * _speed))
            _ag = QRadialGradient(cx, cy, _ar)
            _c0, _c1, _c2 = QColor(_ec), QColor(_ec), QColor(_ec)
            _c0.setAlpha(int(110 * self._emo_disp)); _c1.setAlpha(int(45 * self._emo_disp)); _c2.setAlpha(0)
            _ag.setColorAt(0.0, _c0); _ag.setColorAt(0.62, _c1); _ag.setColorAt(1.0, _c2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(_ag))
            p.drawEllipse(QPointF(cx, cy), _ar, _ar)
            if _rings:                                  # big moments ripple outwards
                for _i in range(2):
                    _ph = ((self._tick * _speed * 0.25) + _i * 0.5) % 1.0
                    _rc = QColor(_ec)
                    _rc.setAlpha(int(120 * (1.0 - _ph) * self._emo_disp))
                    p.setPen(QPen(_rc, 1.5))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    _rr = fw * (0.52 + 0.30 * _ph)
                    p.drawEllipse(QPointF(cx, cy), _rr, _rr)
            _emoji = getattr(self, "_emo_emoji", "")
            if _emoji and self._emo_disp > 0.15:        # the face JARVIS is making, just under the reactor
                p.setPen(QColor(255, 255, 255, int(255 * min(1.0, self._emo_disp * 1.4))))
                p.setFont(QFont("Segoe UI Emoji", max(10, int(fw * 0.075))))
                p.drawText(QRectF(cx - fw * 0.2, cy + fw * 0.34, fw * 0.4, fw * 0.16), Qt.AlignmentFlag.AlignCenter, _emoji)
            p.restore()

        # 7. Counter-sweep (thin) — the only warm line in the HUD, and only while speaking.
        p.setPen(_pen(qcol(C.ACC if self.speaking and not self.muted else pc,
                           int(60 + 90 * halo)), 1.4))
        p.drawArc(srect, int(self._scan2 * 16), int((60 if self.speaking else 36) * 16))

        # 8. Crosshair hairlines with end ticks.
        ch_r, gap_h = fw * 0.505, fw * 0.27
        p.setPen(_pen(qcol(pc, 46), 1))
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            p.drawLine(QPointF(cx + dx * gap_h, cy + dy * gap_h), QPointF(cx + dx * ch_r, cy + dy * ch_r))

        # 9. Arc reactor core: dim iris (so the name stays readable), a white-hot
        #    ring, rotating coil segments and a counter-rotating inner arc.
        r_core = fw * 0.215 * self._scale
        glow = QRadialGradient(cx, cy, r_core * 1.9)
        glow.setColorAt(0.0, qcol(pc, int(40 + 70 * halo)))
        glow.setColorAt(0.5, qcol(pc, int(18 + 30 * halo)))
        glow.setColorAt(1.0, qcol(pc, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(glow))
        p.drawEllipse(QPointF(cx, cy), r_core * 1.9, r_core * 1.9)

        core = QRadialGradient(cx, cy, r_core)
        core.setColorAt(0.0,  qcol(C.BG, 235))
        core.setColorAt(0.55, qcol(C.PANEL2, 225))
        core.setColorAt(0.80, qcol(pc, int(60 + 60 * halo)))
        core.setColorAt(0.90, qcol(C.WHITE, int(170 + 70 * halo)))
        core.setColorAt(0.95, qcol(pc, int(140 + 60 * halo)))
        core.setColorAt(1.0,  qcol(pc, 0))
        p.setBrush(QBrush(core))
        p.drawEllipse(QPointF(cx, cy), r_core, r_core)
        p.setBrush(Qt.BrushStyle.NoBrush)

        # Coil segments (10 trapezoids, slow rotation).
        coil_r = r_core * 0.68
        crect = QRectF(cx - coil_r, cy - coil_r, coil_r * 2, coil_r * 2)
        p.setPen(_pen(qcol(pc, int(70 + 80 * halo)), max(2.0, r_core * 0.12)))
        base = -self._rings[0] * 0.5
        for k in range(10):
            p.drawArc(crect, int((base + k * 36) * 16), int(24 * 16))

        inner_r = r_core * 0.50
        irect = QRectF(cx - inner_r, cy - inner_r, inner_r * 2, inner_r * 2)
        p.setPen(_pen(qcol(C.WHITE, int(90 + 100 * halo)), 1.2))
        p.drawArc(irect, int(((360 - self._rings[2]) % 360) * 16), int(110 * 16))
        p.drawArc(irect, int(((180 - self._rings[2]) % 360) * 16), int(40 * 16))

        # Central assistant identity text.
        p.setFont(hud_font(14, bold=True, spacing=4.0))
        p.setPen(QPen(qcol(C.WHITE), 1))
        p.drawText(QRectF(cx - 120, cy - 14, 240, 28), Qt.AlignmentFlag.AlignCenter, self._assistant_name)

        # 10. Particles floating outward.
        p.setPen(Qt.PenStyle.NoPen)
        for pt in self._particles:
            a = max(0, min(255, int(pt[4] * 220)))
            p.setBrush(QBrush(qcol(pc, a)))
            p.drawEllipse(QPointF(pt[0], pt[1]), 2.0, 2.0)

        # 11. Status line: ——  ●  LISTENING  ——
        sy = cy + fw * 0.38
        if self.muted:
            txt, col = "⊘  MUTED",     qcol(C.MUTED_C)
        elif self.speaking:
            txt, col = "●  SPEAKING",  qcol(C.ACC)
        elif self.state == "THINKING":
            sym = "◈" if self._blink else "◇"
            txt, col = f"{sym}  THINKING",   qcol(C.ACC2)
        elif self.state == "PROCESSING":
            sym = "▷" if self._blink else "▶"
            txt, col = f"{sym}  PROCESSING", qcol(C.ACC2)
        elif self.state == "LISTENING":
            sym = "●" if self._blink else "○"
            txt, col = f"{sym}  LISTENING",  qcol(C.GREEN)
        else:
            sym = "●" if self._blink else "○"
            txt, col = f"{sym}  {self.state}", qcol(C.PRI)

        sf = hud_font(11, bold=True, spacing=3.0)
        p.setFont(sf)
        tw = p.fontMetrics().horizontalAdvance(txt)
        p.setPen(QPen(col, 1))
        p.drawText(QRectF(0, sy, W, 26), Qt.AlignmentFlag.AlignCenter, txt)
        lc = QColor(col); lc.setAlpha(110)
        p.setPen(_pen(lc, 1))
        ly = sy + 13
        p.drawLine(QPointF(cx - tw / 2 - 52, ly), QPointF(cx - tw / 2 - 14, ly))
        p.drawLine(QPointF(cx + tw / 2 + 14, ly), QPointF(cx + tw / 2 + 52, ly))

        # 12. Audio waveform — mirrored bars around a centre line.
        wy = sy + 42
        N, bw = 40, 6
        wx0 = (W - N * bw) / 2
        mid = (N - 1) / 2.0
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(N):
            if self.muted:
                hgt, cl = 1, qcol(C.MUTED_C, 160)
            else:
                env     = (1.0 - abs(i - mid) / mid) ** 0.7      # centre-weighted hump
                shimmer = 0.55 + 0.45 * math.sin(self._tick * 0.18 + i * 0.7)
                idle    = 1.5 + 1.0 * math.sin(self._tick * 0.09 + i * 0.6)
                hgt     = max(1.0, min(14.0, idle + amp * 13.0 * env * shimmer))
                cl = qcol(pc, int(90 + 165 * min(1.0, hgt / 12.0))) if amp > 0.05 else qcol(C.BORDER_B, 200)
            p.fillRect(QRectF(wx0 + i * bw, wy - hgt, bw - 2, hgt * 2), cl)

        p.end()   # end deterministically so the backing store never flushes an active painter

class MetricBar(QWidget):
    """Sidebar telemetry gauge: label, value and a segmented bar. Uses the live
    accent (C.PRI) unless a colour is given; amber above 65 %, red above 85 %."""

    _SEGS = 24

    def __init__(self, label: str, color: str | None = None, parent=None):
        super().__init__(parent)
        self._label = label
        self._color = color
        self._value = 0.0       # 0–100
        self._text  = "--"
        self.setFixedHeight(38)
        self.setMinimumWidth(80)

    def set_value(self, pct: float, text: str):
        v = max(0.0, min(100.0, pct))
        if v == self._value and text == self._text:
            return          # unchanged — skip the repaint
        self._value = v
        self._text  = text
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()

        bg = QLinearGradient(0, 0, W, 0)
        bg.setColorAt(0.0, qcol(C.PANEL2, 255))
        bg.setColorAt(1.0, qcol(C.PANEL, 255))
        p.setBrush(QBrush(bg))
        p.setPen(QPen(qcol(C.BORDER), 1))
        p.drawRoundedRect(QRectF(0.5, 0.5, W - 1, H - 1), 3, 3)

        if self._value > 85:
            bar_col = qcol(C.RED)
        elif self._value > 65:
            bar_col = qcol(C.ACC)
        else:
            bar_col = qcol(self._color or C.PRI)

        # Accent tick on the left edge.
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(bar_col if self._text != "--" else qcol(C.BORDER_B)))
        p.drawRect(QRectF(0.5, 7, 2, H - 14))

        # Segmented bar.
        bar_h, bar_x = 4, 9
        bar_y  = H - bar_h - 6
        bar_w  = W - bar_x - 8
        n      = self._SEGS
        sw     = bar_w / n
        lit    = int(round(n * self._value / 100.0))
        for i in range(n):
            if i < lit:
                c = QColor(bar_col); c.setAlpha(150 + int(105 * (i + 1) / max(1, lit)))
            else:
                c = qcol(C.BAR_BG)
            p.fillRect(QRectF(bar_x + i * sw, bar_y, sw - 1.5, bar_h), c)

        p.setFont(hud_font(7, bold=True, spacing=1.5))
        p.setPen(QPen(qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(bar_x, 5, 60, 14), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._label)

        p.setFont(hud_font(10, bold=True))
        p.setPen(QPen(bar_col if self._text != "--" else qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(0, 3, W - 8, 18), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self._text)

        p.end()

class LogWidget(QTextEdit):
    _sig = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        # Cap scrollback so an hours-long session can't grow the document
        # without bound — keeps memory flat and every insert cheap. Oldest
        # lines drop off the top automatically.
        self.document().setMaximumBlockCount(600)
        self.setFont(QFont(F_HUD, 9))
        self.setStyleSheet(f"""
            QTextEdit {{
                background: {C.PANEL};
                color: {C.TEXT};
                border: 1px solid {C.BORDER};
                border-radius: 4px;
                padding: 6px;
                selection-background-color: {C.PRI_GHO};
            }}
            QScrollBar:vertical {{
                background: {C.BG};
                width: 8px;
                border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {C.BORDER_B};
                border-radius: 4px;
                min-height: 20px;
            }}
        """)
        self._queue: list[str] = []
        self._typing  = False
        self._text    = ""
        self._pos     = 0
        self._tag     = "sys"
        self._ai_name_lc = "jarvis"   # updated when assistant name changes
        self._tmr = QTimer(self)
        self._tmr.timeout.connect(self._step)
        self._sig.connect(self._enqueue)

    def append_log(self, text: str):
        self._sig.emit(text)

    def _enqueue(self, text: str):
        self._queue.append(text)
        if not self._typing:
            self._next()

    def _next(self):
        if not self._queue:
            self._typing = False
            return
        self._typing = True
        self._text   = self._queue.pop(0)
        self._pos    = 0
        tl = self._text.lower()
        _ai_pfx = f"{self._ai_name_lc}:"
        if   tl.startswith("you:"):                              self._tag = "you"
        elif tl.startswith(_ai_pfx) or tl.startswith("jarvis:"): self._tag = "ai"
        elif tl.startswith("file:"):                             self._tag = "file"
        elif "err" in tl:                                        self._tag = "err"
        else:                                                    self._tag = "sys"
        self._tmr.start(6)

    def _step(self):
        if self._pos < len(self._text):
            ch  = self._text[self._pos]
            cur = self.textCursor()
            fmt = cur.charFormat()
            col = {
                "you":  qcol(C.WHITE),
                "ai":   qcol(C.PRI),
                "err":  qcol(C.RED),
                "file": qcol(C.GREEN),
                "sys":  qcol(C.ACC2),
            }.get(self._tag, qcol(C.TEXT))
            fmt.setForeground(QBrush(col))
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText(ch, fmt)
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            self._pos += 1
        else:
            self._tmr.stop()
            cur = self.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText("\n")
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            QTimer.singleShot(20, self._next)

_FILE_ICONS = {
    "image":   ("🖼", "#00d4ff"), "video":   ("🎬", "#ff6b00"),
    "audio":   ("🎵", "#cc44ff"), "pdf":     ("📄", "#ff4444"),
    "word":    ("📝", "#4488ff"), "excel":   ("📊", "#44bb44"),
    "code":    ("💻", "#ffcc00"), "archive": ("📦", "#ff8844"),
    "pptx":    ("📊", "#ff6622"), "text":    ("📃", "#aaaaaa"),
    "data":    ("🔧", "#88ddff"), "unknown": ("📎", "#888888"),
}
_EXT_TO_CAT = {
    **dict.fromkeys(["jpg","jpeg","png","gif","webp","bmp","tiff","svg","ico"], "image"),
    **dict.fromkeys(["mp4","avi","mov","mkv","wmv","flv","webm","m4v"],         "video"),
    **dict.fromkeys(["mp3","wav","ogg","m4a","aac","flac","wma","opus"],        "audio"),
    **dict.fromkeys(["pdf"],                                                     "pdf"),
    **dict.fromkeys(["doc","docx"],                                              "word"),
    **dict.fromkeys(["xls","xlsx","ods"],                                        "excel"),
    **dict.fromkeys(["ppt","pptx"],                                              "pptx"),
    **dict.fromkeys(["py","js","ts","jsx","tsx","html","css","java","c","cpp",
                     "cs","go","rs","rb","php","swift","kt","sh","sql","lua"],   "code"),
    **dict.fromkeys(["zip","rar","tar","gz","7z","bz2","xz"],                   "archive"),
    **dict.fromkeys(["txt","md","rst","log"],                                    "text"),
    **dict.fromkeys(["csv","tsv","json","xml"],                                  "data"),
}

def _file_category(path: Path) -> str:
    return _EXT_TO_CAT.get(path.suffix.lower().lstrip("."), "unknown")

def _fmt_size(size: int) -> str:
    if   size < 1024:    return f"{size} B"
    elif size < 1024**2: return f"{size/1024:.1f} KB"
    elif size < 1024**3: return f"{size/1024**2:.1f} MB"
    else:                return f"{size/1024**3:.1f} GB"


class FileDropZone(QWidget):
    file_selected = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(100)
        self._current_file: str | None = None
        self._hovering  = False
        self._drag_over = False
        self._dash_offset = 0.0
        self._anim_tmr = QTimer(self)
        self._anim_tmr.timeout.connect(self._animate)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._canvas = _DropCanvas(self)
        layout.addWidget(self._canvas)

    def _animate(self):
        if not (self._hovering or self._drag_over):
            self._anim_tmr.stop()
            return
        self._dash_offset = (self._dash_offset + 0.8) % 20
        self._canvas.update()

    def dragEnterEvent(self, e: QDragEnterEvent):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self._drag_over = True
            self._anim_tmr.start(40)
            self._canvas.update()

    def dragLeaveEvent(self, e):
        self._drag_over = False; self._canvas.update()

    def dropEvent(self, e: QDropEvent):
        self._drag_over = False
        urls = e.mimeData().urls()
        if urls:
            path = urls[0].toLocalFile()
            if Path(path).is_file():
                self._set_file(path)
        self._canvas.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._browse()

    def enterEvent(self, e):
        self._hovering = True
        self._anim_tmr.start(40)
        self._canvas.update()

    def leaveEvent(self, e):
        self._hovering = False; self._canvas.update()

    def hideEvent(self, event):
        self._anim_tmr.stop()
        self._hovering = self._drag_over = False
        super().hideEvent(event)

    def current_file(self) -> str | None:
        return self._current_file

    def clear_file(self):
        self._current_file = None; self._canvas.update()

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select a file for JARVIS", str(Path.home()),
            "All Files (*.*);;"
            "Images (*.jpg *.jpeg *.png *.gif *.webp *.bmp *.svg);;"
            "Documents (*.pdf *.docx *.txt *.md *.pptx);;"
            "Data (*.csv *.xlsx *.json *.xml);;"
            "Code (*.py *.js *.ts *.html *.css *.java *.cpp *.go);;"
            "Audio (*.mp3 *.wav *.ogg *.m4a *.aac *.flac);;"
            "Video (*.mp4 *.avi *.mov *.mkv *.wmv *.webm);;"
            "Archives (*.zip *.rar *.tar *.gz *.7z)",
        )
        if path:
            self._set_file(path)

    def _set_file(self, path: str):
        self._current_file = path
        self._canvas.update()
        self.file_selected.emit(path)


class _DropCanvas(QWidget):
    def __init__(self, zone: FileDropZone):
        super().__init__(zone)
        self._z = zone

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        z    = self._z
        W, H = self.width(), self.height()
        pad  = 6
        rect = QRectF(pad, pad, W - pad * 2, H - pad * 2)

        bg_col = qcol("#0b1d29" if z._drag_over else ("#08141c" if z._hovering else C.PANEL))
        p.setBrush(QBrush(bg_col)); p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(rect, 6, 6)

        if z._current_file:   border_col = qcol(C.GREEN, 200)
        elif z._drag_over:    border_col = qcol(C.PRI, 230)
        elif z._hovering:     border_col = qcol(C.BORDER_B, 200)
        else:                 border_col = qcol(C.BORDER, 160)

        pen = QPen(border_col, 1.5, Qt.PenStyle.DashLine)
        pen.setDashOffset(z._dash_offset)
        p.setPen(pen); p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 6, 6)

        if z._current_file:   self._paint_file(p, W, H)
        elif z._drag_over:    self._paint_drag_over(p, W, H)
        else:                 self._paint_idle(p, W, H, z._hovering)

        p.end()

    def _paint_idle(self, p, W, H, hover):
        cx, cy = W / 2, H / 2
        col = qcol(C.PRI_DIM if not hover else C.PRI)
        p.setPen(QPen(col, 2)); p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawLine(QPointF(cx, cy - 14), QPointF(cx, cy + 4))
        p.drawLine(QPointF(cx - 8, cy - 6), QPointF(cx, cy - 14))
        p.drawLine(QPointF(cx + 8, cy - 6), QPointF(cx, cy - 14))
        p.drawLine(QPointF(cx - 14, cy + 4), QPointF(cx + 14, cy + 4))
        p.setFont(QFont(F_HUD, 8))
        p.setPen(QPen(qcol(C.PRI_DIM if not hover else C.TEXT), 1))
        p.drawText(QRectF(0, cy + 8, W, 16), Qt.AlignmentFlag.AlignCenter,
                   "Drop file here  or  Click to Browse")
        p.setFont(QFont(F_HUD, 7))
        p.setPen(QPen(qcol("#1d4a63"), 1))
        p.drawText(QRectF(0, cy + 24, W, 14), Qt.AlignmentFlag.AlignCenter,
                   "Images · Video · Audio · PDF · Docs · Code · Data")

    def _paint_drag_over(self, p, W, H):
        cx, cy = W / 2, H / 2
        p.setFont(QFont(F_HUD, 20))
        p.setPen(QPen(qcol(C.PRI), 1))
        p.drawText(QRectF(0, cy - 24, W, 32), Qt.AlignmentFlag.AlignCenter, "⬇")
        p.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.PRI), 1))
        p.drawText(QRectF(0, cy + 12, W, 16), Qt.AlignmentFlag.AlignCenter, "Release to load")

    def _paint_file(self, p, W, H):
        path = Path(self._z._current_file)
        cat  = _file_category(path)
        icon, icon_col = _FILE_ICONS.get(cat, _FILE_ICONS["unknown"])
        size_str = _fmt_size(path.stat().st_size)
        ext_str  = path.suffix.upper().lstrip(".") or "FILE"

        block_x, block_w = 10, 60
        p.setFont(QFont("Segoe UI Emoji", 22) if _OS == "Windows" else QFont(F_UI, 22))
        p.setPen(QPen(qcol(icon_col), 1))
        p.drawText(QRectF(block_x, 0, block_w, H), Qt.AlignmentFlag.AlignCenter, icon)

        tx = block_x + block_w + 6
        tw = W - tx - 38

        p.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.WHITE), 1))
        name = path.name if len(path.name) <= 34 else path.name[:31] + "..."
        p.drawText(QRectF(tx, H * 0.18, tw, 16),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name)

        p.setFont(QFont(F_HUD, 7))
        p.setPen(QPen(qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(tx, H * 0.18 + 18, tw, 14),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   f"{ext_str}  ·  {size_str}")

        p.setFont(QFont(F_HUD, 6))
        p.setPen(QPen(qcol("#1f5670"), 1))
        par = str(path.parent)
        if len(par) > 42: par = "…" + par[-41:]
        p.drawText(QRectF(tx, H * 0.18 + 34, tw, 12),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, par)

        p.setFont(QFont(F_HUD, 9, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.RED, 180), 1))
        p.drawText(QRectF(W - 34, 0, 28, H), Qt.AlignmentFlag.AlignCenter, "✕")

    def mousePressEvent(self, e):
        z = self._z
        if z._current_file and e.pos().x() > self.width() - 34:
            z.clear_file()
        else:
            z.mousePressEvent(e)


class _CameraPreview(QWidget):
    """Floating overlay that briefly shows what the camera captured."""

    _W, _H = 244, 188

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            _CameraPreview {{
                background: rgba(3, 7, 11, 242);
                border: 1px solid {C.PRI};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._W)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 5, 6, 6)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        title = QLabel("◈  VISUAL INPUT")
        title.setFont(QFont(F_HUD, 7, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(title)
        hdr.addStretch()
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(16, 16)
        close_btn.setFont(QFont(F_HUD, 8))
        close_btn.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: transparent; border: none;"
        )
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.hide)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        self._img_lbl = QLabel()
        self._img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._img_lbl.setStyleSheet("background: transparent;")
        lay.addWidget(self._img_lbl)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

        self.hide()

    def show_frame(self, img_bytes: bytes) -> None:
        px = QPixmap()
        px.loadFromData(img_bytes)
        if not px.isNull():
            max_w = self._W - 12
            scaled = px.scaled(
                max_w, 160,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._img_lbl.setPixmap(scaled)
            self._img_lbl.setFixedSize(scaled.width(), scaled.height())
            self.adjustSize()
        self.show()
        self.raise_()
        self._timer.start(6_000)   # auto-dismiss after 6 s


class SetupOverlay(QWidget):
    """First-launch screen: Gemini (voice + vision), DeepSeek and OpenAI (smart chat answers) keys + OS.
    Shown ONCE; afterwards the same page lives in Settings → API Key & Setup."""
    done = pyqtSignal(dict)

    _FIELDS = [
        ("gemini",   "GEMINI API KEY  ·  voice + screen vision  (required)", "AIza…",  "Get one free: aistudio.google.com/apikey"),
        ("deepseek", "DEEPSEEK API KEY  ·  smart chat answers  (optional)",  "sk-…",    "platform.deepseek.com/api_keys"),
        ("openai",   "OPENAI API KEY  ·  smart chat answers  (optional)",    "sk-…",    "platform.openai.com/api-keys"),
        ("anthropic", "ANTHROPIC API KEY  ·  Claude answers  (optional)",    "sk-ant-…", "console.anthropic.com (a Claude.ai Pro plan is not an API key)"),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            SetupOverlay {{
                background: rgba(3, 7, 11, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        detected = {"darwin": "mac", "windows": "windows"}.get(_OS.lower(), "linux")
        self._sel_os = detected
        try:
            from memory import config_manager as _cm
            self._saved = {k: _cm.get_api_key(k) for k, *_ in self._FIELDS}
            self._mask = _cm.mask_key
        except Exception:
            self._saved, self._mask = {}, (lambda k: "")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 16, 28, 16)
        layout.setSpacing(4)

        def _lbl(txt, font_size=9, bold=False, color=C.PRI, align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(QFont(F_HUD, font_size, QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            w.setWordWrap(True)
            return w

        layout.addWidget(_lbl("◈  INITIALISATION", 13, True))
        layout.addWidget(_lbl("Add your AI keys once — JARVIS will not ask again.\nYou can change them any time in Settings.", 8, color=C.PRI_DIM))
        layout.addSpacing(4)
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER};"); layout.addWidget(sep)

        self._inputs: dict[str, QLineEdit] = {}
        for prov, title, hint, where in self._FIELDS:
            layout.addSpacing(4)
            layout.addWidget(_lbl(title, 8, True, color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
            e = QLineEdit()
            e.setEchoMode(QLineEdit.EchoMode.Password)
            saved = self._saved.get(prov, "")
            e.setPlaceholderText(f"✓ saved ({self._mask(saved)}) — leave blank to keep" if saved else hint)
            e.setFont(QFont(F_HUD, 10))
            e.setFixedHeight(30)
            e.setStyleSheet(f"""
                QLineEdit {{ background: #050c13; color: {C.TEXT};
                    border: 1px solid {C.BORDER}; border-radius: 3px; padding: 3px 8px; }}
                QLineEdit:focus {{ border: 1px solid {C.PRI}; }}
            """)
            layout.addWidget(e)
            layout.addWidget(_lbl(where, 7, color=C.PRI_DIM, align=Qt.AlignmentFlag.AlignLeft))
            self._inputs[prov] = e
        self._key_input = self._inputs["gemini"]            # kept for older callers

        layout.addSpacing(4)
        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {C.BORDER};"); layout.addWidget(sep2)
        det_name = {"windows": "Windows", "mac": "macOS", "linux": "Linux"}[detected]
        layout.addWidget(_lbl(f"OPERATING SYSTEM  ·  auto-detected: {det_name}", 8, True, color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
        os_row = QHBoxLayout(); os_row.setSpacing(6)
        self._os_btns: dict[str, QPushButton] = {}
        for key, label in [("windows", "⊞  Windows"), ("mac", "  macOS"), ("linux", "🐧  Linux")]:
            btn = QPushButton(label)
            btn.setFont(QFont(F_HUD, 9, QFont.Weight.Bold))
            btn.setFixedHeight(28)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _, k=key: self._sel(k))
            os_row.addWidget(btn)
            self._os_btns[key] = btn
        layout.addLayout(os_row)
        self._sel(detected)
        layout.addSpacing(8)

        init_btn = QPushButton("▸  SAVE && LAUNCH")
        init_btn.setFont(QFont(F_HUD, 10, QFont.Weight.Bold))
        init_btn.setFixedHeight(36)
        init_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        init_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        init_btn.clicked.connect(self._submit)
        layout.addWidget(init_btn)

    def _sel(self, key: str):
        self._sel_os = key
        pal = {"windows": (C.PRI, "#0a1a24"), "mac": (C.ACC2, "#1a1400"), "linux": (C.GREEN, "#001a0d")}
        for k, btn in self._os_btns.items():
            if k == key:
                fg, bg = pal[k]
                btn.setStyleSheet(f"QPushButton {{ background: {fg}; color: {bg}; border: none; border-radius: 3px; font-weight: bold; }}")
            else:
                btn.setStyleSheet(f"""
                    QPushButton {{ background: #050c13; color: {C.TEXT_DIM}; border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
                """)

    def _submit(self):
        vals = {k: e.text().strip() for k, e in self._inputs.items()}
        if not vals["gemini"] and not self._saved.get("gemini"):
            g = self._inputs["gemini"]
            g.setStyleSheet(g.styleSheet() + f" QLineEdit {{ border: 1px solid {C.RED}; }}")
            g.setPlaceholderText("A Gemini key is required for the voice")
            return
        self.done.emit({**vals, "os": self._sel_os})


class HueWheel(QWidget):
    """
    Circular colour picker. The user drags the handle (small white circle)
    around the wheel to choose from ALL hues. The filled circle in the centre
    is a live preview of the selected colour.
    """

    hue_picked    = pyqtSignal(str)   # while dragging (live)
    hue_committed = pyqtSignal(str)   # when the handle is released

    _RING = 16   # ring thickness (px)

    def __init__(self, initial_hex: str = DEFAULT_UI_COLOR, parent=None):
        super().__init__(parent)
        self.setFixedSize(148, 148)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hue  = 0.53
        self._drag = False
        self.set_color(initial_hex)

    # ── API ──────────────────────────────────────────────────────────────────
    def color(self) -> str:
        return QColor.fromHsvF(self._hue, 1.0, 1.0).name()

    def set_color(self, hex_str: str):
        c = QColor((hex_str or "").strip())
        if c.isValid() and c.hsvHueF() >= 0:
            self._hue = c.hsvHueF()
            self.update()

    # ── geometry helpers ─────────────────────────────────────────────────────
    def _ring_rect(self) -> QRectF:
        m = self._RING / 2 + 3
        return QRectF(self.rect()).adjusted(m, m, -m, -m)

    def _hue_from_pos(self, pos: QPointF) -> float:
        c  = QRectF(self.rect()).center()
        dx = pos.x() - c.x()
        dy = c.y() - pos.y()          # screen y goes down — flip to math axis
        ang = math.atan2(dy, dx)      # [-π, π], counter-clockwise
        return (ang / (2 * math.pi)) % 1.0

    # ── drawing ──────────────────────────────────────────────────────────────
    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect   = self._ring_rect()
        center = rect.center()

        grad = QConicalGradient(center, 0)
        for i in range(0, 361, 20):
            grad.setColorAt(i / 360.0, QColor.fromHsvF((i % 360) / 360.0, 1.0, 1.0))
        p.setPen(QPen(QBrush(grad), self._RING))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect)

        # centre preview circle
        preview = QColor.fromHsvF(self._hue, 1.0, 1.0)
        inner   = rect.adjusted(30, 30, -30, -30)
        p.setPen(QPen(qcol(C.BORDER_B), 1))
        p.setBrush(QBrush(preview))
        p.drawEllipse(inner)

        # draggable handle
        r   = rect.width() / 2
        ang = self._hue * 2 * math.pi
        hx  = center.x() + r * math.cos(ang)
        hy  = center.y() - r * math.sin(ang)
        p.setPen(QPen(QColor("#00060a"), 2))
        p.setBrush(QBrush(QColor("#ffffff")))
        p.drawEllipse(QPointF(hx, hy), 7.5, 7.5)
        p.end()

    # ── fare ─────────────────────────────────────────────────────────────────
    def mousePressEvent(self, e):
        self._drag = True
        self._hue  = self._hue_from_pos(e.position())
        self.update()
        self.hue_picked.emit(self.color())

    def mouseMoveEvent(self, e):
        if self._drag:
            self._hue = self._hue_from_pos(e.position())
            self.update()
            self.hue_picked.emit(self.color())

    def mouseReleaseEvent(self, e):
        if self._drag:
            self._drag = False
            self.hue_committed.emit(self.color())


class CustomizeOverlay(QWidget):
    """Floating overlay — change assistant name, user name, UI colour and voice."""

    saved = pyqtSignal(str, str, str, str)   # assistant_name, user_name, ui_color, voice
    _OW, _OH = 400, 588

    def __init__(self, assistant_name="JARVIS", user_name="",
                 ui_color=DEFAULT_UI_COLOR, voice="", parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            CustomizeOverlay {{
                background: rgba(3, 7, 11, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(8)

        def _lbl(txt, fs=9, bold=False, color=C.PRI, align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt); w.setAlignment(align)
            w.setFont(QFont(F_HUD, fs,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            return w

        _fs = (f"QLineEdit {{ background: #050c13; color: {C.TEXT}; "
               f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
               f"QLineEdit:focus {{ border: 1px solid {C.PRI}; }}")

        lay.addWidget(_lbl("⚙  CUSTOMISE ASSISTANT", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        lay.addWidget(_lbl("ASSISTANT NAME", 8, color=C.TEXT_DIM,
                            align=Qt.AlignmentFlag.AlignLeft))
        self._name_input = QLineEdit(assistant_name)
        self._name_input.setFont(QFont(F_HUD, 10))
        self._name_input.setFixedHeight(32)
        self._name_input.setStyleSheet(_fs)
        lay.addWidget(self._name_input)

        lay.addSpacing(4)
        lay.addWidget(_lbl("YOUR NAME  (leave blank for default sir / efendim)", 8,
                            color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
        self._user_input = QLineEdit(user_name)
        self._user_input.setPlaceholderText("e.g.  Tony   (leave blank for auto)")
        self._user_input.setFont(QFont(F_HUD, 10))
        self._user_input.setFixedHeight(32)
        self._user_input.setStyleSheet(_fs)
        lay.addWidget(self._user_input)

        # ── Assistant voice — Gemini prebuilt voices ─────────────────────────
        # Names are language-neutral proper nouns, so the row reads the same in
        # every locale. Selecting one and applying rebuilds the Live session.
        from memory.config_manager import AVAILABLE_VOICES, DEFAULT_VOICE
        lay.addSpacing(4)
        lay.addWidget(_lbl("ASSISTANT VOICE", 8, color=C.TEXT_DIM,
                            align=Qt.AlignmentFlag.AlignLeft))
        self._sel_voice   = (voice or DEFAULT_VOICE)
        if self._sel_voice not in AVAILABLE_VOICES:
            self._sel_voice = DEFAULT_VOICE
        self._voice_btns: dict[str, QPushButton] = {}
        voice_row = QHBoxLayout(); voice_row.setSpacing(4)
        for _v in AVAILABLE_VOICES:
            b = QPushButton(_v)
            b.setCheckable(True)
            b.setFixedHeight(28)
            b.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, name=_v: self._on_voice_pick(name))
            self._voice_btns[_v] = b
            voice_row.addWidget(b)
        lay.addLayout(voice_row)
        self._refresh_voice_btns()

        # ── UI colour — colour wheel ─────────────────────────────────────────
        lay.addSpacing(4)
        clr_hdr = QHBoxLayout()
        clr_hdr.addWidget(_lbl("UI COLOUR  —  drag the handle", 8,
                               color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
        clr_hdr.addStretch()
        df_btn = QPushButton("DEFAULT")
        df_btn.setFixedSize(64, 20)
        df_btn.setFont(QFont(F_HUD, 7, QFont.Weight.Bold))
        df_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        df_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        df_btn.clicked.connect(lambda: self._set_color(DEFAULT_UI_COLOR))
        clr_hdr.addWidget(df_btn)
        lay.addLayout(clr_hdr)

        self._initial_color = (ui_color or DEFAULT_UI_COLOR).strip().lower()
        self._sel_color     = self._initial_color
        self.on_preview     = None   # callable(hex) — live preview; MainWindow wires it

        self._wheel = HueWheel(self._sel_color)
        wheel_row = QHBoxLayout()
        wheel_row.addStretch(); wheel_row.addWidget(self._wheel); wheel_row.addStretch()
        lay.addLayout(wheel_row)
        self._wheel.hue_picked.connect(self._on_wheel_pick)
        self._wheel.hue_committed.connect(self._on_wheel_commit)

        self._hex_input = QLineEdit(self._sel_color)
        self._hex_input.setPlaceholderText("#00d4ff   (custom hex colour)")
        self._hex_input.setFont(QFont(F_HUD, 10))
        self._hex_input.setFixedHeight(28)
        self._hex_input.setStyleSheet(_fs)
        self._hex_input.textEdited.connect(self._on_hex_edited)
        lay.addWidget(self._hex_input)

        lay.addStretch(1)     # spare height goes here, not between each label and its field
        lay.addSpacing(6)
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)

        save_btn = QPushButton("▸  APPLY CHANGES")
        save_btn.setFixedHeight(34)
        save_btn.setFont(QFont(F_HUD, 9, QFont.Weight.Bold))
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(save_btn)

        cancel_btn = QPushButton("CANCEL")
        cancel_btn.setFixedHeight(34)
        cancel_btn.setFont(QFont(F_HUD, 9))
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel_btn.clicked.connect(self._cancel)
        btn_row.addWidget(cancel_btn)
        lay.addLayout(btn_row)

    # ── voice selection ──────────────────────────────────────────────────────
    def _on_voice_pick(self, name: str):
        self._sel_voice = name
        self._refresh_voice_btns()

    def _refresh_voice_btns(self):
        """Highlight the selected voice pill; dim the rest."""
        for name, b in self._voice_btns.items():
            on = (name == self._sel_voice)
            b.setChecked(on)
            if on:
                b.setStyleSheet(f"""
                    QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI};
                        border: 1px solid {C.PRI}; border-radius: 3px; }}
                """)
            else:
                b.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_MED};
                        border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
                """)

    # ── colour flow ──────────────────────────────────────────────────────────
    def _set_color(self, hx: str, update_wheel: bool = True, preview: bool = True):
        """Updates the selected colour; hex box + wheel stay in sync, theme is live-previewed."""
        self._sel_color = hx.strip().lower()
        self._hex_input.blockSignals(True)
        self._hex_input.setText(self._sel_color)
        self._hex_input.blockSignals(False)
        if update_wheel:
            self._wheel.set_color(self._sel_color)
        if preview and self.on_preview:
            self.on_preview(self._sel_color)

    def _on_wheel_pick(self, hx: str):
        # While dragging: update the hex box, don't apply the theme yet
        self._sel_color = hx
        self._hex_input.blockSignals(True)
        self._hex_input.setText(hx)
        self._hex_input.blockSignals(False)

    def _on_wheel_commit(self, hx: str):
        # Handle released → live-preview the whole interface
        self._set_color(hx, update_wheel=False)

    def _on_hex_edited(self, text: str):
        t = text.strip().lower()
        if t.startswith("#") and len(t) == 7:
            try:
                int(t[1:], 16)
            except ValueError:
                return
            # typing/pasting a hex: sync the wheel now, apply the whole-UI theme once typing pauses
            self._set_color(t, update_wheel=True, preview=False)
            if getattr(self, "_prev_timer", None) is None:
                self._prev_timer = QTimer(self)
                self._prev_timer.setSingleShot(True)
                self._prev_timer.timeout.connect(
                    lambda: self.on_preview(self._sel_color) if self.on_preview else None)
            self._prev_timer.start(220)

    def _cancel(self):
        # If a preview was applied, revert to the colour from launch
        if self.on_preview and self._sel_color != self._initial_color:
            self.on_preview(self._initial_color)
        self.hide()

    def _save(self):
        name = self._name_input.text().strip() or "JARVIS"
        user = self._user_input.text().strip()
        self.saved.emit(name, user, self._sel_color or DEFAULT_UI_COLOR, self._sel_voice)
        self.hide()


class PluginManagerOverlay(QWidget):
    """Floating overlay — lists discovered plugins with per-plugin ON/OFF toggles."""

    _OW = 420

    def __init__(self, plugins: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginManagerOverlay {{
                background: rgba(3, 7, 11, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🧩  PLUGIN MANAGER")
        hdr.setFont(QFont(F_HUD, 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        if not plugins:
            empty = QLabel("No plugins found in /plugins.")
            empty.setFont(QFont(F_HUD, 8))
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(empty)

        for p in plugins:
            lay.addLayout(self._build_row(p))

        lay.addSpacing(4)
        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(30)
        close_btn.setFont(QFont(F_HUD, 9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        lay.addWidget(close_btn)
        self.adjustSize()

    def _build_row(self, p: dict) -> QHBoxLayout:
        row = QHBoxLayout(); row.setSpacing(6)

        label_text = p["name"] if p["valid"] else f"{p['name']}  (⚠ {p['file']})"
        lbl = QLabel(label_text)
        lbl.setFont(QFont(F_HUD, 8))
        lbl.setStyleSheet(f"color: {C.TEXT if p['valid'] else C.TEXT_DIM}; background: transparent;")
        lbl.setToolTip(p["description"] if p["valid"] else p["error"])
        lbl.setWordWrap(False)
        row.addWidget(lbl, stretch=1)

        btn = QPushButton()
        btn.setFixedSize(72, 24)
        btn.setFont(QFont(F_HUD, 7, QFont.Weight.Bold))
        if not p["valid"]:
            btn.setText("BROKEN")
            btn.setEnabled(False)
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
            """)
        else:
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._style_toggle(btn, p["enabled"])
            btn.clicked.connect(lambda _, name=p["name"], b=btn: self._toggle(name, b))
        row.addWidget(btn)
        return row

    def _style_toggle(self, btn: QPushButton, enabled: bool):
        if enabled:
            btn.setText("ON")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 3px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            btn.setText("OFF")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
            """)

    def _toggle(self, name: str, btn: QPushButton):
        from memory.config_manager import get_plugin_enabled, save_plugin_enabled
        new_val = not get_plugin_enabled(name)
        save_plugin_enabled(name, new_val)
        self._style_toggle(btn, new_val)


class _HudOverlay(QWidget):
    """Base for the floating panels placed by hand over the HUD.

    They are children of the central widget but sit in no layout, so Qt never
    invalidates the region they occupy when they hide or shrink: the HUD keeps
    painting around them and their last frame stays on screen as a ghost. Any
    overlay positioned with _centre_overlay needs this."""

    def hideEvent(self, e):
        p = self.parentWidget()
        if p is not None:
            # Repaint exactly what we were covering, before we stop covering it.
            p.update(self.geometry())
        super().hideEvent(e)

    def closeEvent(self, e):
        p = self.parentWidget()
        if p is not None:
            p.update(self.geometry())
        super().closeEvent(e)


class ConfirmBanner(_HudOverlay):
    """The gate in front of an action that cannot be taken back.

    The old confirmation was a tool parameter the model filled in itself, which
    means it confirmed its own shutdown requests. This is the interface asking,
    and the answer travels from a human finger to core/confirm.py without the
    model in the loop. Nothing blocks while it is up: the assistant keeps
    talking, so this costs no latency — unlike the old gate, which spent two
    tool round trips on every power command."""

    answered = pyqtSignal(bool)
    _OW = 430

    def __init__(self, title: str, detail: str, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ConfirmBanner {{
                background: rgba(14, 3, 0, 250);
                border: 1px solid {C.ACC};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(8)

        hdr = QLabel("⚠  CONFIRM")
        hdr.setFont(QFont(F_HUD, 11, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.ACC}; background: transparent;")
        lay.addWidget(hdr)

        ttl = QLabel(title)
        ttl.setWordWrap(True)
        ttl.setFont(QFont(F_HUD, 10, QFont.Weight.Bold))
        ttl.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
        lay.addWidget(ttl)

        if detail:
            dtl = QLabel(detail)
            dtl.setWordWrap(True)
            dtl.setFont(QFont(F_HUD, 8))
            dtl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            lay.addWidget(dtl)

        row = QHBoxLayout(); row.setSpacing(8)

        yes = QPushButton("▸  CONFIRM")
        yes.setFixedHeight(32)
        yes.setFont(QFont(F_HUD, 9, QFont.Weight.Bold))
        yes.setCursor(Qt.CursorShape.PointingHandCursor)
        yes.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.ACC};
                border: 1px solid {C.ACC}; border-radius: 3px; }}
            QPushButton:hover {{ background: rgba(255, 169, 77,40); }}
        """)
        yes.clicked.connect(lambda: self.answered.emit(True))
        row.addWidget(yes)

        no = QPushButton("CANCEL")
        no.setFixedHeight(32)
        no.setFont(QFont(F_HUD, 9))
        no.setCursor(Qt.CursorShape.PointingHandCursor)
        no.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        no.clicked.connect(lambda: self.answered.emit(False))
        row.addWidget(no)
        lay.addLayout(row)

        # Default focus on CANCEL: if someone hits Enter without reading, the
        # safe answer wins.
        no.setDefault(True)
        no.setFocus()


class AudioDeviceOverlay(_HudOverlay):
    """Choose which microphone JARVIS listens to and which speakers it uses.

    Both audio streams used to open with no `device=` at all, so they always
    took the OS default — which on Windows moves by itself the moment a headset
    is plugged in. 'JARVIS can't hear me' is usually 'JARVIS is listening to the
    webcam'."""

    picked = pyqtSignal()      # emitted after Apply, when something changed
    _OW = 460

    def __init__(self, parent=None):
        super().__init__(parent)
        from core.audio_devices import list_devices, DEFAULT_LABEL
        from memory.config_manager import get_input_device, get_output_device

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            AudioDeviceOverlay {{
                background: rgba(3, 7, 11, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🎧  AUDIO DEVICES")
        hdr.setFont(QFont(F_HUD, 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        _combo_css = (
            f"QComboBox {{ background: #050c13; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
            f"QComboBox:hover {{ border-color: {C.BORDER_B}; }}"
            f"QComboBox QAbstractItemView {{ background: #050c13; color: {C.TEXT}; "
            f"selection-background-color: {C.PRI_GHO}; border: 1px solid {C.BORDER}; }}"
        )

        def _row(label: str, kind: str, current: str) -> QComboBox:
            cap = QLabel(label)
            cap.setFont(QFont(F_HUD, 8))
            cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(cap)

            box = QComboBox()
            box.setFont(QFont(F_HUD, 9))
            box.setFixedHeight(30)
            box.setStyleSheet(_combo_css)
            # The list is served from a cache warmed on a background thread at
            # startup, so opening this panel never blocks the Qt thread on the
            # host audio API.
            box.addItem(DEFAULT_LABEL, "")
            for name in list_devices(kind):
                box.addItem(name, name)
            idx = box.findData(current) if current else 0
            box.setCurrentIndex(idx if idx >= 0 else 0)
            if current and idx < 0:
                # Saved device is not plugged in right now. Show it rather than
                # silently resetting the user's choice to default.
                box.addItem(f"{current}  (not connected)", current)
                box.setCurrentIndex(box.count() - 1)
            lay.addWidget(box)
            return box

        self._in_box  = _row("MICROPHONE — what JARVIS hears you with",
                             "input", get_input_device())
        lay.addSpacing(4)
        self._out_box = _row("SPEAKERS — what JARVIS talks through",
                             "output", get_output_device())

        note = QLabel("Applying reconnects the session. Your conversation is kept.")
        note.setWordWrap(True)
        note.setFont(QFont(F_HUD, 7))
        note.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addSpacing(6)
        lay.addWidget(note)

        row = QHBoxLayout(); row.setSpacing(8)
        ok = QPushButton("▸  APPLY")
        ok.setFixedHeight(32)
        ok.setFont(QFont(F_HUD, 9, QFont.Weight.Bold))
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        ok.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """)
        ok.clicked.connect(self._apply)
        row.addWidget(ok)

        cancel = QPushButton("CLOSE")
        cancel.setFixedHeight(32)
        cancel.setFont(QFont(F_HUD, 9))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel.clicked.connect(self.hide)
        row.addWidget(cancel)
        lay.addLayout(row)

    def _apply(self):
        from memory.config_manager import (
            get_input_device, get_output_device,
            save_input_device, save_output_device,
        )
        new_in  = self._in_box.currentData()  or ""
        new_out = self._out_box.currentData() or ""
        changed = (new_in != get_input_device()) or (new_out != get_output_device())
        save_input_device(new_in)
        save_output_device(new_out)
        self.hide()
        # Only rebuild the session if something actually moved — a no-op Apply
        # should not cost a reconnect.
        if changed:
            self.picked.emit()


class MemoryOverlay(_HudOverlay):
    """Everything JARVIS has stored about you, and when it learned it.

    Memory used to be a 2200-character store that deleted its oldest entries
    when full and mentioned it only on stdout. The cap is gone; this panel is
    the other half of that change — a memory you cannot inspect is a memory you
    cannot trust, and 'delete' has to be something the person can do."""

    _OW = 520

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            MemoryOverlay {{
                background: rgba(3, 7, 11, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(20, 16, 20, 16)
        self._lay.setSpacing(5)
        self._rebuild()

    def _clear_layout(self):
        """Take every item out of the layout and detach it from the widget tree
        in this call.

        deleteLater() on its own is not enough: it queues destruction for the
        next event-loop pass, and until then the old rows are still children of
        this widget and still paint — which is what drew half of the previous
        panel over the new one. setParent(None) removes them from the tree now;
        deleteLater() then frees them safely."""
        while self._lay.count():
            item = self._lay.takeAt(0)
            w = item.widget()
            if w is not None:
                # hide() stops it painting in this frame; deleteLater() frees it
                # safely afterwards. setParent(None) would also stop the paint,
                # but it turns the widget into a top-level window for the moment
                # between the two calls, which is not something to leave lying
                # around inside a click handler.
                w.hide()
                w.deleteLater()
                continue
            sub = item.layout()
            if sub is not None:
                while sub.count():
                    si = sub.takeAt(0)
                    sw = si.widget()
                    if sw is not None:
                        sw.hide()
                        sw.deleteLater()
                sub.deleteLater()

    def _settle(self, before):
        """Size the panel to its content, re-centre it, and repaint what the old
        size covered.

        The re-size has to happen here rather than at the end of _rebuild
        because Qt has not polished the freshly-created children at that point,
        so the size hint it would read is the empty-layout one. Measured: a
        first adjustSize() returned 32 px for a panel whose content needed 155,
        and a second call — after the same widgets had been through the event
        loop — returned 155. So this runs twice: once now, once on the next
        turn, from _rebuild.

        The re-centre and the repaint are needed because the overlay is placed
        by hand and is in no layout: shrinking it leaves it off-centre and
        leaves its former pixels on screen, since nothing tells the parent that
        region changed. The repaint has to cover the union of the old and new
        rectangles."""
        self._lay.invalidate()
        self._lay.activate()
        self.updateGeometry()
        self.adjustSize()

        p = self.parentWidget()
        if p is None:
            self.update()
            return
        self.move(max(0, (p.width()  - self.width())  // 2),
                  max(0, (p.height() - self.height()) // 2))
        p.update(before.united(self.geometry()))
        self.update()

    def _rebuild(self):
        before = self.geometry()
        self._clear_layout()

        from memory.memory_manager import all_entries_for_ui

        hdr = QLabel("🧠  WHAT JARVIS REMEMBERS")
        hdr.setFont(QFont(F_HUD, 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        self._lay.addWidget(sep)

        rows = all_entries_for_ui()

        cap = QLabel(f"{len(rows)} stored facts — newest first. "
                     f"Nothing here is sent anywhere; it lives in "
                     f"memory/long_term.json on this machine.")
        cap.setWordWrap(True)
        cap.setFont(QFont(F_HUD, 7))
        cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        self._lay.addWidget(cap)

        if not rows:
            empty = QLabel("Nothing stored yet.")
            empty.setFont(QFont(F_HUD, 9))
            empty.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            self._lay.addWidget(empty)
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFixedHeight(min(420, 34 * len(rows) + 10))
            scroll.setStyleSheet(
                f"QScrollArea {{ border: 1px solid {C.BORDER}; border-radius: 3px; "
                f"background: transparent; }}"
            )
            inner = QWidget()
            ilay  = QVBoxLayout(inner)
            ilay.setContentsMargins(6, 6, 6, 6)
            ilay.setSpacing(3)

            for r in rows:
                line = QHBoxLayout(); line.setSpacing(6)
                txt = QLabel(f"<b>{r['key'].replace('_', ' ')}</b> "
                             f"<span style='color:{C.TEXT_MED}'>— {r['value']}</span>")
                txt.setWordWrap(True)
                txt.setFont(QFont(F_HUD, 8))
                txt.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
                line.addWidget(txt, 1)

                meta = QLabel(f"{r['category'][:4]} · {r['updated'] or '—'}")
                meta.setFont(QFont(F_HUD, 7))
                meta.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                line.addWidget(meta)

                rm = QPushButton("✕")
                rm.setFixedSize(20, 20)
                rm.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
                rm.setCursor(Qt.CursorShape.PointingHandCursor)
                rm.setToolTip("Forget this")
                rm.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; }}
                """)
                rm.clicked.connect(
                    lambda _=False, c=r["category"], k=r["key"]: self._forget(c, k))
                line.addWidget(rm)

                holder = QWidget()
                holder.setLayout(line)
                ilay.addWidget(holder)

            ilay.addStretch()
            scroll.setWidget(inner)
            self._lay.addWidget(scroll)

        close = QPushButton("CLOSE")
        close.setFixedHeight(30)
        close.setFont(QFont(F_HUD, 9))
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close.clicked.connect(self.hide)
        self._lay.addWidget(close)

        self._settle(before)
        # …and again once Qt has polished the new children, because the size
        # hint is not final until then. Harmless when the first pass already
        # got it right: _settle is idempotent.
        QTimer.singleShot(0, lambda g=before: self._settle_later(g))

    def _settle_later(self, before):
        """The deferred pass can run after the panel was closed and deleted. PyQt turns an error raised inside a
        timer callback into a hard abort of the whole app (seen 12 Nov 2026 as a Qt6Core 0xC0000409 crash), so a
        panel that no longer exists is simply skipped."""
        try:
            self._settle(before)
        except RuntimeError:
            pass

    def _forget(self, category: str, key: str):
        from memory.memory_manager import forget
        forget(key, category)
        # Rebuild on the NEXT event-loop turn, not inside this click handler.
        # The rebuild destroys the very ✕ button that emitted this signal, and
        # Qt is entitled to touch the sender after a slot returns; tearing it
        # down mid-emission is how a widget ends up half-alive on screen.
        QTimer.singleShot(0, self._rebuild)


class ClipboardPanel(QWidget):
    """Floating panel shown when text is copied — offers quick Jarvis actions."""

    action_requested = pyqtSignal(str)
    _W, _H = 326, 112

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ClipboardPanel {{
                background: rgba(4, 9, 14, 248);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._W)
        self._clip_text = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 7)
        lay.setSpacing(4)

        hdr = QHBoxLayout(); hdr.setSpacing(4)
        icon_lbl = QLabel("◈  CLIPBOARD DETECTED")
        icon_lbl.setFont(QFont(F_HUD, 7, QFont.Weight.Bold))
        icon_lbl.setStyleSheet(f"color: {C.ACC2}; background: transparent;")
        hdr.addWidget(icon_lbl); hdr.addStretch()
        x_btn = QPushButton("✕")
        x_btn.setFixedSize(16, 16)
        x_btn.setFont(QFont(F_HUD, 8))
        x_btn.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        x_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        x_btn.clicked.connect(self.hide)
        hdr.addWidget(x_btn)
        lay.addLayout(hdr)

        self._preview = QLabel()
        self._preview.setFont(QFont(F_HUD, 8))
        self._preview.setStyleSheet(f"""
            color: {C.TEXT}; background: {C.PANEL2};
            border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 6px;
        """)
        self._preview.setWordWrap(False)
        self._preview.setFixedHeight(28)
        lay.addWidget(self._preview)

        btn_row = QHBoxLayout(); btn_row.setSpacing(4)
        _bs = (f"QPushButton {{ background: {C.PANEL2}; color: {C.TEXT_MED}; "
               f"border: 1px solid {C.BORDER}; border-radius: 2px; }}"
               f"QPushButton:hover {{ color: {C.PRI}; border-color: {C.BORDER_B}; }}")
        for label, cmd_fmt in [
            ("TRANSLATE", "Translate this text to English: {text}"),
            ("SUMMARISE", "Summarise this: {text}"),
            ("EXPLAIN",   "Explain this: {text}"),
            ("FIX",       "Fix grammar and spelling: {text}"),
        ]:
            b = QPushButton(label)
            b.setFixedHeight(22)
            b.setFont(QFont(F_HUD, 7, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(_bs)
            b.clicked.connect(lambda _, c=cmd_fmt: self._trigger(c))
            btn_row.addWidget(b)
        lay.addLayout(btn_row)

        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.timeout.connect(self.hide)
        self.hide()

    def _trigger(self, cmd_fmt: str):
        if self._clip_text:
            self.action_requested.emit(cmd_fmt.format(text=self._clip_text[:800]))
        self.hide()

    def show_clipboard(self, text: str):
        self._clip_text = text
        preview = text[:58].replace('\n', ' ')
        if len(text) > 58:
            preview += "…"
        self._preview.setText(f'"{preview}"')
        self.show(); self.raise_()
        self._dismiss_timer.start(8000)


class PluginSettingsOverlay(QWidget):
    """Floating overlay — renders per-plugin settings forms.

    Fully generic: it iterates the settings schemas a plugin declared via its
    PLUGIN_SETTINGS constant (delivered by PluginRegistry.settings_schemas) and
    builds a form for each. It knows NOTHING about any specific plugin, so the
    core stays clean and plugins remain pure drop-in — install a plugin that
    declares fields (e.g. the 3D-printer suite) and its section appears here;
    install none and this panel simply says there's nothing to configure.
    """

    _test_done = pyqtSignal(str, bool, str)   # namespace, ok, message
    _OW = 460

    def __init__(self, sections: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginSettingsOverlay {{
                background: rgba(3, 7, 11, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self._sections = sections or []
        self._widgets: dict[tuple, object] = {}    # (namespace, key) -> input widget
        self._types:   dict[tuple, str]    = {}     # (namespace, key) -> field type
        self._status_labels: dict[str, QLabel] = {} # namespace -> status QLabel
        self._test_done.connect(self._on_test_done)

        self._fs = (f"QLineEdit {{ background: #050c13; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
                    f"QLineEdit:focus {{ border: 1px solid {C.PRI}; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 16, 22, 16)
        root.setSpacing(8)

        root.addWidget(self._lbl("⚙  PLUGIN SETTINGS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        root.addWidget(sep)

        if not self._sections:
            root.addWidget(self._lbl(
                "No configurable plugins are installed.\nDrop a plugin that needs "
                "settings (like the 3D-printer suite) into the plugins folder and "
                "it will show up here.", 9, color=C.TEXT_DIM))
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setStyleSheet("QScrollArea { background: transparent; }")
            inner = QWidget()
            inner.setStyleSheet("background: transparent;")
            form = QVBoxLayout(inner)
            form.setContentsMargins(0, 0, 6, 0)
            form.setSpacing(6)
            for sec in self._sections:
                self._build_section(form, sec)
            form.addStretch(1)
            scroll.setWidget(inner)
            root.addWidget(scroll, 1)

        # ── bottom buttons ───────────────────────────────────────────────────
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        if self._sections:
            save_btn = QPushButton("▸  SAVE")
            save_btn.setFixedHeight(34)
            save_btn.setFont(QFont(F_HUD, 9, QFont.Weight.Bold))
            save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            save_btn.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
            """)
            save_btn.clicked.connect(self._save_all)
            btn_row.addWidget(save_btn)

        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(34)
        close_btn.setFont(QFont(F_HUD, 9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _lbl(self, txt, fs=9, bold=False, color=C.PRI,
             align=Qt.AlignmentFlag.AlignLeft):
        w = QLabel(txt); w.setAlignment(align); w.setWordWrap(True)
        w.setFont(QFont(F_HUD, fs,
                        QFont.Weight.Bold if bold else QFont.Weight.Normal))
        w.setStyleSheet(f"color: {color}; background: transparent;")
        return w

    def _build_section(self, form: QVBoxLayout, sec: dict):
        ns     = sec.get("namespace") or sec.get("plugin") or "plugin"
        title  = sec.get("title") or ns
        fields = sec.get("fields") or []
        values = sec.get("values") or {}

        form.addSpacing(4)
        form.addWidget(self._lbl(title, 10, True, C.PRI))

        for field in fields:
            if not isinstance(field, dict) or not field.get("key"):
                continue
            key   = field["key"]
            ftype = (field.get("type") or "text").lower()
            label = field.get("label") or key
            default = field.get("default")
            stored  = values.get(key, default)

            form.addWidget(self._lbl(label.upper(), 8, color=C.TEXT_DIM))

            if ftype == "choice":
                w = QComboBox()
                w.addItems([str(o) for o in field.get("options", [])])
                w.setFont(QFont(F_HUD, 9))
                w.setFixedHeight(30)
                w.setStyleSheet(
                    f"QComboBox {{ background: #050c13; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 2px 8px; }}"
                    f"QComboBox QAbstractItemView {{ background: #050c13; color: {C.TEXT}; "
                    f"selection-background-color: {C.PRI_GHO}; }}")
                if stored is not None:
                    w.setCurrentText(str(stored))
            elif ftype == "toggle":
                w = QPushButton()
                w.setCheckable(True)
                w.setChecked(bool(stored))
                w.setFixedHeight(28)
                w.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
                w.setCursor(Qt.CursorShape.PointingHandCursor)
                self._style_toggle(w)
                w.toggled.connect(lambda _=False, b=w: self._style_toggle(b))
            else:  # text / password
                w = QLineEdit("" if stored is None else str(stored))
                w.setFont(QFont(F_HUD, 10))
                w.setFixedHeight(30)
                w.setStyleSheet(self._fs)
                if field.get("placeholder"):
                    w.setPlaceholderText(str(field["placeholder"]))
                if ftype == "password":
                    w.setEchoMode(QLineEdit.EchoMode.Password)

            self._widgets[(ns, key)] = w
            self._types[(ns, key)]   = ftype
            form.addWidget(w)

        # optional test/connect action button + status line
        action = sec.get("action")
        if isinstance(action, dict) and callable(action.get("run")):
            form.addSpacing(2)
            ab = QPushButton(str(action.get("label") or "TEST"))
            ab.setFixedHeight(30)
            ab.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
            ab.setCursor(Qt.CursorShape.PointingHandCursor)
            ab.setStyleSheet(f"""
                QPushButton {{ background: #071420; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
            """)
            ab.clicked.connect(lambda _=False, n=ns: self._run_action(n))
            form.addWidget(ab)

        status = self._lbl("", 8, color=C.TEXT_DIM)
        self._status_labels[ns] = status
        form.addWidget(status)

        line = QFrame(); line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet(f"color: {C.BORDER}; margin: 4px 0;")
        form.addWidget(line)

    def _style_toggle(self, btn: QPushButton):
        on = btn.isChecked()
        btn.setText("ON" if on else "OFF")
        if on:
            btn.setStyleSheet(f"QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI}; "
                              f"border: 1px solid {C.PRI}; border-radius: 3px; }}")
        else:
            btn.setStyleSheet(f"QPushButton {{ background: transparent; color: {C.TEXT_MED}; "
                              f"border: 1px solid {C.BORDER}; border-radius: 3px; }}")

    # ── data ──────────────────────────────────────────────────────────────────
    def _gather(self, ns: str) -> dict:
        out = {}
        for (n, key), w in self._widgets.items():
            if n != ns:
                continue
            t = self._types.get((n, key), "text")
            if t == "choice":
                out[key] = w.currentText()
            elif t == "toggle":
                out[key] = w.isChecked()
            else:
                out[key] = w.text().strip()
        return out

    def _save_ns(self, ns: str):
        from memory.config_manager import save_plugin_config
        save_plugin_config(ns, self._gather(ns))

    def _save_all(self):
        for sec in self._sections:
            ns = sec.get("namespace") or sec.get("plugin")
            if ns:
                self._save_ns(ns)
                lbl = self._status_labels.get(ns)
                if lbl:
                    lbl.setText("Saved ✓")
                    lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")

    def _run_action(self, ns: str):
        sec = next((s for s in self._sections
                    if (s.get("namespace") or s.get("plugin")) == ns), None)
        if not sec:
            return
        run_fn = (sec.get("action") or {}).get("run")
        if not callable(run_fn):
            return
        self._save_ns(ns)                 # persist what the user typed before testing
        values = self._gather(ns)
        lbl = self._status_labels.get(ns)
        if lbl:
            lbl.setText("Testing…")
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")

        def worker():
            try:
                res = run_fn(values)
                if isinstance(res, tuple) and len(res) == 2:
                    ok, msg = bool(res[0]), str(res[1])
                else:
                    ok, msg = bool(res), str(res)
            except Exception as e:
                ok, msg = False, str(e)
            self._test_done.emit(ns, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_test_done(self, ns: str, ok: bool, msg: str):
        lbl = self._status_labels.get(ns)
        if not lbl:
            return
        lbl.setText(msg)
        color = C.PRI if ok else "#ff6b6b"
        lbl.setStyleSheet(f"color: {color}; background: transparent;")


class RemoteKeyOverlay(QWidget):
    """Floating overlay — QR code for instant phone pairing + manual key fallback."""

    closed = pyqtSignal()

    _OW, _OH = 400, 465

    def __init__(self, url: str, key: str, auto_login_url: str = "",
                 manual_url: str = "", expiry_secs: int = 600, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            RemoteKeyOverlay {{
                background: rgba(3, 7, 12, 0.95);
                border: 1px solid {C.BORDER_B};
                border-radius: 14px;
            }}
        """)
        self._expiry          = time.time() + expiry_secs
        self._on_new_key      = None
        self._auto_login_url  = auto_login_url
        self._manual_url      = manual_url or url

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 16, 24, 16)
        lay.setSpacing(5)

        def _lbl(txt, fs=9, bold=False, color=C.PRI,
                 align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(QFont(F_HUD, fs,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            w.setWordWrap(True)
            return w

        lay.addWidget(_lbl("◈  REMOTE ACCESS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 1px 0;")
        lay.addWidget(sep)

        # ── QR code ───────────────────────────────────────────────────────────
        self._qr_label = QLabel()
        self._qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._qr_label.setFixedSize(176, 176)
        self._qr_label.setStyleSheet(
            "background: white; border-radius: 10px; padding: 4px;"
        )
        qr_row = QHBoxLayout()
        qr_row.addStretch()
        qr_row.addWidget(self._qr_label)
        qr_row.addStretch()
        lay.addLayout(qr_row)

        self._update_qr(auto_login_url)

        lay.addWidget(_lbl("Scan with phone camera to connect instantly", 8, color=C.TEXT_DIM))

        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {C.BORDER}; margin: 1px 0;")
        lay.addWidget(sep2)

        lay.addWidget(_lbl("Or enter manually:", 7, color=C.TEXT_DIM,
                           align=Qt.AlignmentFlag.AlignLeft))

        self._url_lbl = QLabel(self._manual_url)
        self._url_lbl.setFont(QFont(F_HUD, 8))
        self._url_lbl.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        self._url_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._url_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self._url_lbl)

        self._key_lbl = QLabel(key)
        self._key_lbl.setFont(QFont(F_HUD, 28, QFont.Weight.Bold))
        self._key_lbl.setStyleSheet(f"""
            color: {C.ACC};
            background: {C.PANEL2};
            border: 1px solid {C.BORDER_B};
            border-radius: 8px;
            padding: 6px 4px;
            letter-spacing: 10px;
        """)
        self._key_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._key_lbl)

        self._timer_lbl = QLabel()
        self._timer_lbl.setFont(QFont(F_HUD, 8))
        self._timer_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._timer_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._timer_lbl)

        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        new_btn = QPushButton("NEW KEY")
        new_btn.setFixedHeight(32)
        new_btn.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.setStyleSheet(f"""
            QPushButton {{
                background: {C.PANEL}; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 5px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        new_btn.clicked.connect(self._refresh_key)
        btn_row.addWidget(new_btn)

        close_btn = QPushButton("DISMISS")
        close_btn.setFixedHeight(32)
        close_btn.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 5px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self._do_close)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)

        self._ctimer = QTimer(self)
        self._ctimer.timeout.connect(self._tick)
        self._ctimer.start(1000)
        self._tick()

    def set_new_key_callback(self, fn) -> None:
        self._on_new_key = fn

    def _update_qr(self, url: str) -> None:
        if not url:
            self._qr_label.setText("—")
            return
        try:
            import qrcode as _qrmod
            from io import BytesIO
            qr = _qrmod.QRCode(
                box_size=5, border=2,
                error_correction=_qrmod.constants.ERROR_CORRECT_M,
            )
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = BytesIO()
            try:
                img.save(buf, format="PNG")
            except TypeError:
                # Pure-Python PyPNGImage.save takes (stream, kind=None) without a 'format' keyword
                img.save(buf)
            px = QPixmap()
            px.loadFromData(buf.getvalue())
            self._qr_label.setPixmap(
                px.scaled(170, 170,
                          Qt.AspectRatioMode.KeepAspectRatio,
                          Qt.TransformationMode.SmoothTransformation)
            )
        except ImportError:
            self._qr_label.setText("pip install\nqrcode[pil]")
            self._qr_label.setFont(QFont(F_HUD, 8))
            self._qr_label.setStyleSheet(
                "color: #888; background: white; border-radius: 10px; padding: 4px;"
            )
        except Exception:
            self._qr_label.setText(url[:28])
            self._qr_label.setFont(QFont(F_HUD, 7))
            self._qr_label.setStyleSheet(
                f"color: {C.PRI}; background: white; border-radius: 10px; padding: 4px;"
            )

    def _tick(self):
        remaining = max(0, int(self._expiry - time.time()))
        m, s = divmod(remaining, 60)
        self._timer_lbl.setText(f"Key expires in  {m:02d}:{s:02d}")
        if remaining == 0:
            self._do_close()

    def mark_connected(self) -> None:
        """Call from any thread when a phone successfully connects."""
        self._ctimer.stop()
        self._key_lbl.setText("CONNECTED")
        self._key_lbl.setStyleSheet(f"""
            color: {C.GREEN};
            background: rgba(34,197,94,0.08);
            border: 2px solid rgba(34,197,94,0.4);
            border-radius: 8px;
            padding: 6px 4px;
            letter-spacing: 4px;
        """)
        self._qr_label.setText("✓")
        self._qr_label.setFont(QFont(F_HUD, 54, QFont.Weight.Bold))
        self._qr_label.setStyleSheet(
            "color: #00ff88; background: #001a0d; border-radius: 10px;"
        )
        self._timer_lbl.setText("Phone connected — JARVIS ready")
        self._timer_lbl.setStyleSheet(f"color: {C.GREEN}; background: transparent;")

    def _refresh_key(self):
        if self._on_new_key:
            result = self._on_new_key()
            if result:
                url    = result[0]
                key    = result[1]
                auto   = result[2] if len(result) >= 3 else ""
                manual = result[3] if len(result) >= 4 else url
                self._manual_url     = manual or url
                self._url_lbl.setText(self._manual_url)
                self._key_lbl.setText(key)
                self._auto_login_url = auto
                self._update_qr(auto or url)
                self._expiry = time.time() + 600
                self._key_lbl.setStyleSheet(f"""
                    color: {C.ACC};
                    background: {C.PANEL2};
                    border: 1px solid {C.BORDER_B};
                    border-radius: 8px;
                    padding: 6px 4px;
                    letter-spacing: 10px;
                """)
                self._timer_lbl.setStyleSheet(
                    f"color: {C.TEXT_MED}; background: transparent;"
                )
                self._ctimer.start(1000)
                self._tick()

    def _do_close(self):
        self._ctimer.stop()
        self.hide()
        self.closed.emit()


# ── ChatGPT-Style UI Components ───────────────────────────────────────────────

def parse_markdown_chunks(text: str) -> list[tuple[str, str, str]]:
    """
    Split text into chunks of (type, language, content).
    type is either 'text' or 'code'.
    """
    parts: list[tuple[str, str, str]] = []
    lines = text.split("\n")
    in_code = False
    cur_lang = ""
    cur_buf: list[str] = []

    for line in lines:
        if line.strip().startswith("```"):
            if not in_code:
                if cur_buf:
                    parts.append(("text", "", "\n".join(cur_buf)))
                    cur_buf = []
                in_code = True
                cur_lang = line.strip().lstrip("`").strip()
            else:
                parts.append(("code", cur_lang or "CODE", "\n".join(cur_buf)))
                cur_buf = []
                in_code = False
                cur_lang = ""
        else:
            cur_buf.append(line)

    if cur_buf:
        if in_code:
            parts.append(("code", cur_lang or "CODE", "\n".join(cur_buf)))
        else:
            parts.append(("text", "", "\n".join(cur_buf)))

    return parts


class CodeBlockWidget(QFrame):
    """Monospace code block card with language header and 1-click Copy button."""
    def __init__(self, lang: str, code: str, parent=None):
        super().__init__(parent)
        self._code = code
        self.setStyleSheet(f"""
            CodeBlockWidget {{
                background: #040a10;
                border: 1px solid {C.BORDER};
                border-radius: 6px;
                margin: 4px 0;
            }}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 8)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        lbl = QLabel(lang.upper() or "CODE")
        lbl.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        hdr.addWidget(lbl)
        hdr.addStretch()

        copy_btn = QPushButton("📋 Copy Code")
        copy_btn.setFont(QFont("Segoe UI", 8))
        copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(10, 34, 48, 0.6); color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; padding: 2px 7px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; color: {C.WHITE}; }}
        """)
        copy_btn.clicked.connect(self._copy_code)
        self._copy_btn = copy_btn
        hdr.addWidget(copy_btn)
        lay.addLayout(hdr)

        edit = QTextEdit()
        edit.setReadOnly(True)
        edit.setFont(QFont("Consolas", 9))
        edit.setPlainText(code)
        edit.setStyleSheet(f"""
            QTextEdit {{
                background: transparent; color: #cfe6f0;
                border: none; selection-background-color: {C.PRI_GHO};
            }}
        """)
        doc_h = int(edit.document().size().height()) + 16
        edit.setFixedHeight(min(max(doc_h, 40), 280))
        lay.addWidget(edit)

    def _copy_code(self):
        QApplication.clipboard().setText(self._code)
        self._copy_btn.setText("✓ Copied")
        QTimer.singleShot(1500, lambda: self._copy_btn.setText("📋 Copy Code"))


class ChatMessageWidget(QFrame):
    """
    ChatGPT-style message card.
    Translucent glass styling that reveals the animated holographic HUD in background.
    """
    def __init__(self, role: str, content: str, timestamp: str = "", assistant_name: str = "JARVIS", parent=None):
        super().__init__(parent)
        self._role = role  # "user" | "assistant" | "system"
        self._content = content
        self._timestamp = timestamp or time.strftime("%H:%M:%S")
        self._assistant_name = assistant_name.upper()
        self.setProperty("role", role)          # lets a skin style user / assistant cards (ultimate/claude_skin.py)
        self._init_ui()

    def _init_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(8)

        if self._role == "user":
            self.setStyleSheet(f"""
                ChatMessageWidget {{
                    background: rgba(13, 29, 42, 0.82);
                    border: 1px solid rgba(147, 182, 198, 0.22);
                    border-right: 2px solid rgba(255, 169, 77, 0.70);
                    border-radius: 10px;
                    margin-left: 60px;
                    margin-right: 8px;
                }}
            """)
            name_lbl = QLabel("YOU")
            name_lbl.setFont(hud_font(9, bold=True, spacing=2.5))
            name_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent; border: none;")
            hdr.addWidget(name_lbl)
        elif self._role == "assistant":
            self.setStyleSheet(f"""
                ChatMessageWidget {{
                    background: rgba(6, 13, 20, 0.84);
                    border: 1px solid rgba(54, 208, 245, 0.16);
                    border-left: 2px solid {C.PRI};
                    border-radius: 10px;
                    margin-left: 8px;
                    margin-right: 60px;
                }}
            """)
            name_lbl = QLabel(f"◈  {self._assistant_name}")
            name_lbl.setFont(hud_font(9, bold=True, spacing=2.5))
            name_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
            hdr.addWidget(name_lbl)
        else:
            self.setStyleSheet(f"""
                ChatMessageWidget {{
                    background: rgba(8, 16, 24, 0.72);
                    border: 1px solid rgba(31, 125, 153, 0.28);
                    border-radius: 10px;
                    margin-left: 40px;
                    margin-right: 40px;
                }}
            """)
            name_lbl = QLabel("⚙  SYSTEM")
            name_lbl.setFont(hud_font(8, bold=True, spacing=2.0))
            name_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent; border: none;")
            hdr.addWidget(name_lbl)

        hdr.addStretch()

        ts_lbl = QLabel(self._timestamp)
        ts_lbl.setFont(hud_font(8, spacing=1.0))
        ts_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        hdr.addWidget(ts_lbl)

        copy_btn = QPushButton("📋 Copy")
        copy_btn.setFont(QFont("Segoe UI", 7))
        copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(8, 18, 27, 0.6); color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; padding: 2px 6px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; background: {C.PRI_GHO}; }}
        """)
        copy_btn.clicked.connect(self._do_copy)
        self._copy_btn = copy_btn
        hdr.addWidget(copy_btn)
        lay.addLayout(hdr)

        self._body_lay = lay
        self._body_widgets: list = []
        self._render_body()

    def _make_text_block(self, val: str) -> QTextEdit:
        txt = QTextEdit(self)
        txt.setReadOnly(True)
        txt.setFont(QFont("Segoe UI", 9))
        txt.setMarkdown(val)
        txt.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        txt.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        txt.setStyleSheet(f"""
            QTextEdit {{
                background: transparent; color: {C.TEXT};
                border: none; selection-background-color: {C.PRI_GHO};
            }}
        """)

        def _fit(_=None, t=txt):
            # The height must follow the REAL width: it used to be fixed once, before layout, which could
            # clip long answers or leave blank gaps.
            t.setFixedHeight(max(int(t.document().size().height()) + 10, 26))
        txt.document().documentLayout().documentSizeChanged.connect(_fit)
        _fit()
        return txt

    def _render_body(self):
        for w in self._body_widgets:
            self._body_lay.removeWidget(w)
            w.setParent(None)
            w.deleteLater()
        self._body_widgets = []
        for ctype, lang, val in parse_markdown_chunks(self._content):
            w = CodeBlockWidget(lang, val, self) if ctype == "code" else self._make_text_block(val)
            self._body_lay.addWidget(w)
            self._body_widgets.append(w)

    def set_content(self, content: str):
        """Replace the message text (used while an answer streams in)."""
        self._content = content
        self._render_body()

    def _do_copy(self):
        QApplication.clipboard().setText(self._content)
        self._copy_btn.setText("✓ Copied")
        QTimer.singleShot(1500, lambda: self._copy_btn.setText("📋 Copy"))


class ComposerTextEdit(QTextEdit):
    """Multiline input that expands dynamically and intercepts Enter to send."""
    send_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setPlaceholderText("Ask Jarvis anything, or speak... (Enter to send, Shift+Enter for newline)")
        self.setFont(QFont("Segoe UI", 9))
        self.setStyleSheet(f"""
            QTextEdit {{
                background: transparent; color: {C.WHITE};
                border: none; padding: 4px 6px;
                selection-background-color: {C.PRI_GHO};
            }}
            QScrollBar:vertical {{ width: 4px; background: transparent; }}
            QScrollBar::handle:vertical {{ background: {C.BORDER_B}; border-radius: 2px; }}
        """)
        self.document().contentsChanged.connect(self._adjust_height)
        self.setFixedHeight(38)

    def _adjust_height(self):
        h = int(self.document().size().height()) + 10
        self.setFixedHeight(min(max(h, 38), 120))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                text = self.toPlainText().strip()
                if text:
                    self.send_requested.emit(text)
                    self.clear()
                    self._adjust_height()
                return
        super().keyPressEvent(event)


class MessageComposer(QFrame):
    """
    ChatGPT-style floating composer bar at bottom center.
    Includes text input, file attachment, interactive glowing microphone, interrupt, and send button.
    """
    send_message = pyqtSignal(str)
    attach_file  = pyqtSignal()
    toggle_mic   = pyqtSignal()
    interrupt    = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._attached_file: str | None = None
        self._voice_state = "LISTENING"
        self._audio_level = 0.0
        self._init_ui()

    def _init_ui(self):
        self.setStyleSheet(f"""
            MessageComposer {{
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(10, 22, 32, 0.95), stop:1 rgba(4, 9, 14, 0.95));
                border: 1px solid rgba(54, 208, 245, 0.30);
                border-top: 1px solid rgba(54, 208, 245, 0.55);
                border-radius: 14px;
                margin: 0 16px 8px 16px;
            }}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(6)

        # File chip (shown when file is attached)
        self._chip_row = QHBoxLayout()
        self._chip_row.setContentsMargins(0, 0, 0, 0)
        self._file_chip = QLabel("")
        self._file_chip.setFont(QFont("Segoe UI", 8))
        self._file_chip.setStyleSheet(f"""
            background: rgba(79, 227, 166, 0.15); color: {C.GREEN};
            border: 1px solid {C.GREEN_D}; border-radius: 10px; padding: 2px 8px;
        """)
        self._file_chip.hide()
        self._chip_row.addWidget(self._file_chip)

        self._chip_x = QPushButton("✕")
        self._chip_x.setFixedSize(18, 18)
        self._chip_x.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._chip_x.setCursor(Qt.CursorShape.PointingHandCursor)
        self._chip_x.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_DIM}; border: none; }}
            QPushButton:hover {{ color: {C.RED}; }}
        """)
        self._chip_x.clicked.connect(self._clear_attached_file)
        self._chip_x.hide()
        self._chip_row.addWidget(self._chip_x)
        self._chip_row.addStretch()
        lay.addLayout(self._chip_row)

        # Main input row
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)

        # Attachment button
        self._attach_btn = QPushButton("📎")
        self._attach_btn.setFixedSize(32, 32)
        self._attach_btn.setFont(QFont("Segoe UI", 12))
        self._attach_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._attach_btn.setToolTip("Attach file for analysis")
        self._attach_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 16px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; background: {C.PRI_GHO}; }}
        """)
        self._attach_btn.clicked.connect(self.attach_file.emit)
        row.addWidget(self._attach_btn)

        # Multiline text input
        self.edit = ComposerTextEdit(self)
        self.edit.send_requested.connect(self._on_send)
        row.addWidget(self.edit, stretch=1)

        # Interrupt button (visible when assistant is speaking/thinking)
        self._intr_btn = QPushButton("✋ Stop")
        self._intr_btn.setFixedHeight(32)
        self._intr_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._intr_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._intr_btn.setToolTip("Interrupt Jarvis mid-speech [Esc]")
        self._intr_btn.setStyleSheet(f"""
            QPushButton {{
                background: #200010; color: {C.MUTED_C};
                border: 1px solid {C.MUTED_C}; border-radius: 16px; padding: 0 10px;
            }}
            QPushButton:hover {{ background: #38001c; border-color: #ff7a8a; }}
        """)
        self._intr_btn.clicked.connect(self.interrupt.emit)
        self._intr_btn.hide()
        row.addWidget(self._intr_btn)

        # Interactive glowing microphone button
        self._mic_btn = QPushButton("🎙")
        self._mic_btn.setFixedSize(32, 32)
        self._mic_btn.setFont(QFont("Segoe UI", 11, QFont.Weight.Bold))
        self._mic_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mic_btn.setToolTip("Microphone Active [F4 to Mute]")
        self._update_mic_btn_style()
        self._mic_btn.clicked.connect(self.toggle_mic.emit)
        row.addWidget(self._mic_btn)

        # Send button
        self._send_btn = QPushButton("↑")
        self._send_btn.setFixedSize(32, 32)
        self._send_btn.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
        self._send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_btn.setStyleSheet(f"""
            QPushButton {{
                background: {C.PRI}; color: {C.DARK};
                border: none; border-radius: 16px;
            }}
            QPushButton:hover {{ background: #7fe0f8; }}
            QPushButton:pressed {{ background: {C.PRI_DIM}; }}
        """)
        self._send_btn.clicked.connect(self._on_send_btn_clicked)
        row.addWidget(self._send_btn)

        lay.addLayout(row)

        # Bottom status bar: voice status pill and audio waveform meter
        stat_row = QHBoxLayout()
        stat_row.setContentsMargins(6, 0, 6, 0)
        stat_row.setSpacing(8)

        self._stat_pill = QLabel("●  LISTENING")
        self._stat_pill.setFont(hud_font(7, bold=True, spacing=1.5))
        self._stat_pill.setStyleSheet(f"color: {C.GREEN}; background: transparent;")
        stat_row.addWidget(self._stat_pill)
        stat_row.addStretch()

        self._wave_lbl = QLabel("")
        self._wave_lbl.setFont(QFont("Consolas", 7))
        self._wave_lbl.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        stat_row.addWidget(self._wave_lbl)
        lay.addLayout(stat_row)

    def _on_send_btn_clicked(self):
        text = self.edit.toPlainText().strip()
        if text:
            self._on_send(text)
            self.edit.clear()
            self.edit._adjust_height()

    def _on_send(self, text: str):
        self.send_message.emit(text)

    def set_attached_file(self, path: str):
        self._attached_file = path
        p = Path(path)
        self._file_chip.setText(f"📄 {p.name}")
        self._file_chip.show()
        self._chip_x.show()

    def _clear_attached_file(self):
        self._attached_file = None
        self._file_chip.hide()
        self._chip_x.hide()

    def set_voice_state(self, state: str, muted: bool = False):
        self._voice_state = "MUTED" if muted else state
        if muted:
            self._stat_pill.setText("⊘  MUTED  [F4 to unmute]")
            self._stat_pill.setStyleSheet(f"color: {C.MUTED_C};")
            self._intr_btn.hide()
        elif state == "SPEAKING":
            self._stat_pill.setText("●  SPEAKING  [Esc to stop]")
            self._stat_pill.setStyleSheet(f"color: {C.ACC};")
            self._intr_btn.show()
        elif state == "THINKING":
            self._stat_pill.setText("◈  THINKING...")
            self._stat_pill.setStyleSheet(f"color: {C.ACC2};")
            self._intr_btn.show()
        elif state == "LISTENING":
            self._stat_pill.setText("●  LISTENING")
            self._stat_pill.setStyleSheet(f"color: {C.GREEN};")
            self._intr_btn.hide()
        else:
            self._stat_pill.setText(f"●  {state}")
            self._stat_pill.setStyleSheet(f"color: {C.PRI};")
            self._intr_btn.hide()
        self._update_mic_btn_style()

    def _update_mic_btn_style(self):
        if self._voice_state == "MUTED":
            self._mic_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #200008; color: {C.MUTED_C};
                    border: 1px solid {C.MUTED_C}; border-radius: 16px;
                }}
            """)
        elif self._voice_state == "SPEAKING":
            self._mic_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #2a1a0a; color: {C.ACC};
                    border: 2px solid {C.ACC}; border-radius: 16px;
                }}
            """)
        elif self._voice_state == "THINKING":
            self._mic_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #262010; color: {C.ACC2};
                    border: 2px solid {C.ACC2}; border-radius: 16px;
                }}
            """)
        else:  # LISTENING
            self._mic_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #0a2219; color: {C.GREEN};
                    border: 2px solid {C.GREEN}; border-radius: 16px;
                }}
                QPushButton:hover {{ background: #0f3326; }}
            """)

    def set_audio_level(self, level: float):
        self._audio_level = level
        bars = int(min(1.0, max(0.0, level)) * 14)
        meter = " " + ("|" * bars).ljust(14, ".") + " "
        self._wave_lbl.setText(meter)


class ChatAreaWidget(QWidget):
    """
    Central scrollable conversation container with transparent background.
    Preserves continuous persistent chat history from memory/conversation_history.json.
    """
    HISTORY_PAGE = 32

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._message_widgets: list[ChatMessageWidget] = []
        self._older = {}
        self._loaded_rows = []
        self._query = ""
        self._assistant_name = "JARVIS"
        self._init_ui()

    def _init_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        # Header info badge
        top_hdr = QHBoxLayout()
        top_hdr.setContentsMargins(16, 6, 16, 4)
        dot = QLabel("◈")
        dot.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        top_hdr.addWidget(dot)

        title = QLabel("PRIMARY INTERACTION SESSION")
        title.setFont(hud_font(8, bold=True, spacing=2.5))
        title.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent; letter-spacing: 1px;")
        top_hdr.addWidget(title)
        top_hdr.addStretch()

        live_badge = QLabel("●  GEMINI LIVE · ACTIVE")
        live_badge.setFont(hud_font(7, bold=True, spacing=1.5))
        live_badge.setStyleSheet(f"color: {C.GREEN}; background: transparent;")
        top_hdr.addWidget(live_badge)
        self._live_badge = live_badge
        mood_badge = QLabel("")
        mood_badge.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        mood_badge.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        top_hdr.addWidget(mood_badge)
        self._mood_badge = mood_badge
        self._stream_w = None
        lay.addLayout(top_hdr)

        # Scroll area
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._scroll.setStyleSheet(f"""
            QScrollArea {{
                background: transparent;
                border: none;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 6px;
                border: none;
            }}
            QScrollBar::handle:vertical {{
                background: rgba(54, 208, 245, 0.25);
                border-radius: 3px;
                min-height: 24px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: {C.PRI};
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0; border: none;
            }}
        """)

        self._container = QWidget()
        self._container.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._container.setStyleSheet("background: transparent;")
        self._msg_lay = QVBoxLayout(self._container)
        self._msg_lay.setContentsMargins(12, 10, 12, 10)
        self._msg_lay.setSpacing(10)
        self._older_btn = QPushButton("Show earlier messages")
        self._older_btn.clicked.connect(self._load_earlier)
        self._older_btn.hide()
        self._msg_lay.addWidget(self._older_btn)
        self._msg_lay.addStretch(1)

        self._scroll.setWidget(self._container)
        lay.addWidget(self._scroll, stretch=1)

    # state -> (text, colour). Replaces the badge that always claimed "ACTIVE", even when offline.
    _CONN_STATES = {
        "connected":    ("●  GEMINI LIVE · ACTIVE",            "GREEN"),
        "connecting":   ("◌  GEMINI LIVE · CONNECTING…",       "ACC2"),
        "reconnecting": ("↻  GEMINI LIVE · RECONNECTING…",     "ACC2"),
        "offline":      ("●  OFFLINE · WAITING FOR NETWORK",   "RED"),
    }

    def set_connection(self, state: str):
        text, colour = self._CONN_STATES.get(state, self._CONN_STATES["connected"])
        badge = getattr(self, "_live_badge", None)
        if badge is not None:
            badge.setText(text)
            badge.setStyleSheet(f"color: {getattr(C, colour)}; background: transparent;")

    def load_persistent_history(self, assistant_name: str = "JARVIS"):
        self._assistant_name = assistant_name
        messages = load_conversation()
        self.clear_chat_view()
        if not messages:
            # Welcoming message for fresh thread
            welcome = f"Good day. I am {self._assistant_name}, your personal desktop assistant. Ready when you are."
            self.add_message("assistant", welcome)
        else:
            previous = None
            for index, msg in enumerate(messages):
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                key = (msg.get("role", "system"), content)
                if isinstance(content, str) and content.strip() and key != previous:
                    self._older[index] = msg
                    previous = key
            self._load_earlier()
            QTimer.singleShot(50, self._scroll_to_bottom)

    def _remaining_rows(self):
        if not self._query:
            return list(self._older)
        return [i for i, msg in self._older.items() if self._query in msg["content"].lower()]

    def _load_earlier(self):
        from bisect import bisect_left
        matches = self._remaining_rows()
        for index in matches[-self.HISTORY_PAGE:]:
            msg = self._older.pop(index)
            w = ChatMessageWidget(msg.get("role", "system"), msg["content"], msg.get("timestamp") or "",
                                  self._assistant_name, self._container)
            position = bisect_left(self._loaded_rows, index)
            self._loaded_rows.insert(position, index)
            self._message_widgets.insert(position, w)
            self._msg_lay.insertWidget(position + 1, w)  # after the paging button
        self._older_btn.setVisible(len(matches) > self.HISTORY_PAGE)

    def add_message(self, role: str, content: str, timestamp: str = "", persist: bool = True):
        if not content or not content.strip():
            return
        if not timestamp:
            timestamp = time.strftime("%H:%M:%S")

        # Clean consecutive duplicate check
        if self._message_widgets:
            last = self._message_widgets[-1]
            if last._role == role and last._content == content:
                return

        w = ChatMessageWidget(role, content, timestamp, self._assistant_name, self._container)
        self._message_widgets.append(w)
        # Insert before stretch
        idx = max(0, self._msg_lay.count() - 1)
        self._msg_lay.insertWidget(idx, w)
        w.setVisible(self._query in content.lower())

        if persist and role in ("user", "assistant"):
            append_message(role, content)

        # Smooth auto-scroll to bottom
        QTimer.singleShot(50, self._scroll_to_bottom)

    def _scroll_to_bottom(self):
        sb = self._scroll.verticalScrollBar()
        sb.setValue(sb.maximum())

    def set_mood(self, emoji: str, label: str, color: str):
        self._mood_badge.setText(f"   {emoji} {label}")
        self._mood_badge.setStyleSheet(f"color: {color}; background: transparent;")

    def stream_begin(self):
        """Start a live-updating assistant bubble (typed-chat answers stream into it)."""
        w = ChatMessageWidget("assistant", "…", time.strftime("%H:%M:%S"), self._assistant_name, self._container)
        self._message_widgets.append(w)
        self._msg_lay.insertWidget(max(0, self._msg_lay.count() - 1), w)
        self._stream_w = w
        QTimer.singleShot(50, self._scroll_to_bottom)

    def stream_update(self, text: str):
        w = self._stream_w
        if w is None:
            return
        sb = self._scroll.verticalScrollBar()
        stick = sb.value() >= sb.maximum() - 60
        w.set_content(text or "…")
        if stick:
            QTimer.singleShot(30, self._scroll_to_bottom)

    def stream_end(self, text: str):
        w, self._stream_w = self._stream_w, None
        if w is None:
            self.add_message("assistant", text)
            return
        if text and text.strip():
            w.set_content(text)
            append_message("assistant", text)
        else:
            self._message_widgets.remove(w)
            w.hide()
            w.deleteLater()
        QTimer.singleShot(50, self._scroll_to_bottom)

    def filter_messages(self, query: str):
        self._query = (query or "").strip().lower()
        visible = 0
        for w in self._message_widgets:
            match = not self._query or self._query in w._content.lower()
            w.setVisible(match)
            visible += match
        if self._query and visible < self.HISTORY_PAGE:
            self._load_earlier()
        else:
            self._older_btn.setVisible(bool(self._remaining_rows()))

    def clear_chat_view(self):
        self._older.clear()
        self._loaded_rows.clear()
        self._older_btn.hide()
        self._stream_w = None
        for w in self._message_widgets:
            w.hide()
            w.deleteLater()
        self._message_widgets.clear()


class SidebarWidget(QWidget):
    """
    ChatGPT-style collapsible left sidebar.
    Includes branding, + New Chat, message search, session history, system telemetry, and settings.
    """
    new_chat_clicked = pyqtSignal()
    search_changed   = pyqtSignal(str)
    settings_clicked = pyqtSignal()
    mute_clicked     = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(_SIDEBAR_W)
        self.setStyleSheet(f"""
            SidebarWidget {{
                background: {C.DARK};
                border-right: 1px solid {C.BORDER};
            }}
        """)
        self._init_ui()

    def _init_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 12, 10, 10)
        lay.setSpacing(8)

        # Header: Logo + App Name + Version + Collapse toggle
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 4)
        hdr.setSpacing(6)

        logo = QLabel("◈")
        logo.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
        logo.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(logo)

        title = QLabel("JARVIS")
        title.setFont(hud_font(13, bold=True, spacing=5.0))
        title.setStyleSheet(f"color: {C.WHITE}; background: transparent; letter-spacing: 2px;")
        hdr.addWidget(title)

        ver = QLabel(APP_PROTOCOL)
        ver.setFont(QFont(F_HUD, 7))
        ver.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        hdr.addWidget(ver)
        hdr.addStretch()

        self._collapse_btn = QPushButton("◧")
        self._collapse_btn.setFixedSize(26, 26)
        self._collapse_btn.setFont(QFont("Segoe UI", 10))
        self._collapse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._collapse_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 4px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; }}
        """)
        self._collapse_btn.clicked.connect(self._toggle_collapse)
        hdr.addWidget(self._collapse_btn)
        lay.addLayout(hdr)

        # "+ New Chat" Button
        self._new_chat_btn = QPushButton("+  New Chat")
        self._new_chat_btn.setFixedHeight(34)
        self._new_chat_btn.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        self._new_chat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._new_chat_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(54, 208, 245, 0.12);
                color: {C.PRI};
                border: 1px solid {C.PRI_DIM};
                border-radius: 8px;
                padding-left: 12px;
                text-align: left;
            }}
            QPushButton:hover {{
                background: rgba(54, 208, 245, 0.22);
                border-color: {C.PRI};
                color: {C.WHITE};
            }}
        """)
        self._new_chat_btn.clicked.connect(self.new_chat_clicked.emit)
        lay.addWidget(self._new_chat_btn)

        # Search Bar
        self._search_box = QLineEdit()
        self._search_box.setPlaceholderText("🔍  Search conversation...")
        self._search_box.setFont(QFont("Segoe UI", 8))
        self._search_box.setFixedHeight(28)
        self._search_box.setStyleSheet(f"""
            QLineEdit {{
                background: #050c13; color: {C.TEXT};
                border: 1px solid {C.BORDER}; border-radius: 6px; padding: 2px 8px;
            }}
            QLineEdit:focus {{ border-color: {C.PRI}; }}
        """)
        self._search_box.textChanged.connect(self.search_changed.emit)
        lay.addWidget(self._search_box)

        # Conversation Thread Item (Single Persistent Thread)
        sec_lbl = QLabel("CHATS")
        sec_lbl.setFont(hud_font(7, bold=True, spacing=2.0))
        sec_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; padding-top: 4px;")
        lay.addWidget(sec_lbl)

        self._thread_card = QFrame()
        self._thread_card.setObjectName("threadCard")
        self._thread_card.setStyleSheet(f"""
            QFrame#threadCard {{
                background: rgba(10, 34, 48, 0.55);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
                padding: 4px;
            }}
        """)
        tc_lay = QVBoxLayout(self._thread_card)
        tc_lay.setContentsMargins(6, 6, 6, 6)
        tc_lay.setSpacing(2)

        tc_top = QHBoxLayout()
        tc_dot = QLabel("●")
        tc_dot.setFont(QFont("Segoe UI", 7))
        tc_dot.setStyleSheet(f"color: {C.GREEN}; background: transparent;")
        tc_top.addWidget(tc_dot)

        tc_title = QLabel("Primary Session")
        tc_title.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        tc_title.setStyleSheet(f"color: {C.WHITE}; background: transparent;")
        tc_top.addWidget(tc_title)
        tc_top.addStretch()

        tc_badge = QLabel("Active")
        tc_badge.setFont(QFont("Segoe UI", 7))
        tc_badge.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        tc_top.addWidget(tc_badge)
        tc_lay.addLayout(tc_top)

        tc_sub = QLabel("General AI Computer-Use")
        tc_sub.setFont(QFont("Segoe UI", 7))
        tc_sub.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        tc_lay.addWidget(tc_sub)
        lay.addWidget(self._thread_card)

        # Telemetry / System Monitor
        lay.addSpacing(6)
        mon_lbl = QLabel("SYSTEM TELEMETRY")
        mon_lbl.setFont(hud_font(7, bold=True, spacing=2.0))
        mon_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border-bottom: 1px solid {C.BORDER}; padding-bottom: 2px;")
        lay.addWidget(mon_lbl)

        self._bar_cpu = MetricBar("CPU")
        self._bar_mem = MetricBar("MEM")
        self._bar_net = MetricBar("NET")
        self._bar_gpu = MetricBar("GPU")
        self._bar_tmp = MetricBar("TMP")

        for bar in [self._bar_cpu, self._bar_mem, self._bar_net, self._bar_gpu, self._bar_tmp]:
            lay.addWidget(bar)

        lay.addStretch(1)

        # Sidebar Footer: Settings Button + Mute Button
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        self._settings_btn = QPushButton("⚙  Settings")
        self._settings_btn.setFixedHeight(32)
        self._settings_btn.setFont(QFont("Segoe UI", 9))
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.WHITE};
                border: 1px solid {C.BORDER}; border-radius: 6px;
                text-align: left; padding-left: 10px;
            }}
            QPushButton:hover {{
                background: {C.PRI_GHO}; border-color: {C.PRI_DIM}; color: {C.PRI};
            }}
        """)
        self._settings_btn.clicked.connect(self.settings_clicked.emit)
        lay.addWidget(self._settings_btn)

    def _toggle_collapse(self):
        if self.width() > 60:
            self.setFixedWidth(52)
            self._new_chat_btn.setText("+")
            self._search_box.hide()
            self._thread_card.hide()
            for b in [self._bar_cpu, self._bar_mem, self._bar_net, self._bar_gpu, self._bar_tmp]:
                b.hide()
            self._settings_btn.setText("⚙")
        else:
            self.setFixedWidth(_SIDEBAR_W)
            self._new_chat_btn.setText("+  New Chat")
            self._search_box.show()
            self._thread_card.show()
            for b in [self._bar_cpu, self._bar_mem, self._bar_net, self._bar_gpu, self._bar_tmp]:
                b.show()
            self._settings_btn.setText("⚙  Settings")


class SettingsHubModal(QWidget):
    """
    ChatGPT-style comprehensive Settings Modal.
    Preserves 100% of all original settings in clean modern tabs:
    Memory, Customize, Audio Devices, Wake Word, Morning Briefing, Plugins,
    Plugin Settings, Remote Control, API Key Setup, Auto-Start, and Shortcuts.
    """
    closed = pyqtSignal()

    def __init__(self, parent=None, main_win=None):
        super().__init__(parent)
        self._main_win = main_win
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("""
            SettingsHubModal {
                background: rgba(2, 5, 9, 228);
            }
        """)
        self.hide()
        self._init_ui()

    def _init_ui(self):
        main_lay = QVBoxLayout(self)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # Modal Card Frame
        self._card = QFrame()
        self._card.setFixedSize(760, 560)
        self._card.setObjectName("settingsCard")
        self._card.setStyleSheet(f"""
            QFrame {{
                background: #060d14;
                border: 1px solid {C.BORDER_B};
                border-radius: 10px;
            }}
            QFrame#settingsCard {{
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {C.PANEL2}, stop:1 {C.BG});
                border: 1px solid {C.BORDER_B};
                border-top: 2px solid {C.PRI};
            }}
        """)
        card_lay = QVBoxLayout(self._card)
        card_lay.setContentsMargins(16, 14, 16, 14)
        card_lay.setSpacing(10)

        # Header: Title + Close Button
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 6)
        title = QLabel("⚙  SETTINGS  //  CONFIGURATION")
        title.setFont(hud_font(12, bold=True, spacing=3.0))
        title.setStyleSheet(f"color: {C.WHITE}; background: transparent; border: none;")
        hdr.addWidget(title)
        hdr.addStretch()

        close_btn = QPushButton("✕  CLOSE")
        close_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 4px; padding: 4px 10px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI}; background: {C.PRI_GHO}; }}
        """)
        close_btn.clicked.connect(self.close_modal)
        hdr.addWidget(close_btn)
        card_lay.addLayout(hdr)

        # Separator
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.NoFrame); sep.setFixedHeight(1)
        sep.setStyleSheet(f"QFrame {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {C.PRI}, "
                          f"stop:0.35 {C.BORDER_B}, stop:1 {C.BORDER}); border: none; border-radius: 0px; }}")
        card_lay.addWidget(sep)

        # Body Layout: Left Navigation + Right Stack
        body = QHBoxLayout()
        body.setContentsMargins(0, 6, 0, 0)
        body.setSpacing(12)

        # Left Tab Selector
        left_tabs = QVBoxLayout()
        left_tabs.setSpacing(4)

        self._tab_btns: list[QPushButton] = []
        tabs_meta = [
            ("🧠  Chat Memory", 0),
            ("⚙  Customise Assistant", 1),
            ("🎧  Audio Devices", 2),
            ("🎙  Wake Word", 3),
            ("🌅  Briefing && Startup", 4),
            ("🧩  Plugins", 5),
            ("🔧  Plugin Settings", 6),
            ("📱  Remote Control", 7),
            ("🔑  API Key && Setup", 8),
            ("🖐  Air Cursor", 9),
            ("🎓  Desktop Skills", 10),
            ("🔌  Integrations", 11),
            ("🛡  Self-Healing", 12),
        ]

        for label, idx in tabs_meta:
            btn = QPushButton(label)
            btn.setFixedHeight(34)
            btn.setFont(QFont("Segoe UI", 9))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(self._tab_style(False))
            btn.clicked.connect(lambda _, i=idx: self._select_tab(i))
            left_tabs.addWidget(btn)
            self._tab_btns.append(btn)

        left_tabs.addStretch(1)
        body.addLayout(left_tabs, stretch=1)

        # Right Stacked Pages
        self._stack = QStackedWidget()
        self._stack.setStyleSheet("background: transparent; border: none;")

        # Page 0: Memory Panel container
        self._page_memory = QWidget()
        self._stack.addWidget(self._page_memory)

        # Page 1: Customize container
        self._page_customize = QWidget()
        self._stack.addWidget(self._page_customize)

        # Page 2: Audio devices container
        self._page_audio = QWidget()
        self._stack.addWidget(self._page_audio)

        # Page 3: Wake Word container
        self._page_wake = self._build_wake_page()
        self._stack.addWidget(self._page_wake)

        # Page 4: Briefing & Startup container
        self._page_startup = self._build_startup_page()
        self._stack.addWidget(self._page_startup)

        # Page 5: Plugins container
        self._page_plugins = QWidget()
        self._stack.addWidget(self._page_plugins)

        # Page 6: Plugin Settings container
        self._page_plugin_settings = QWidget()
        self._stack.addWidget(self._page_plugin_settings)

        # Page 7: Remote Control container
        self._page_remote = QWidget()
        self._stack.addWidget(self._page_remote)

        # Page 8: API Key Setup container
        self._page_setup = QWidget()
        self._stack.addWidget(self._page_setup)

        # Page 9: Air Cursor (hand-gesture mouse; core/air_cursor_ui.py)
        self._page_air = QWidget()
        self._stack.addWidget(self._page_air)

        # Page 10: Desktop Skills (Teach Mode and learned skills; core/skills/ui.py)
        self._page_skills = QWidget()
        self._stack.addWidget(self._page_skills)

        # Page 11: Integrations (service connectors, MCP servers, AI providers; integrations/ui.py)
        self._page_integrations = QWidget()
        self._stack.addWidget(self._page_integrations)

        # Page 12: Self-Healing (core/self_healing/ui.py)
        self._page_selfheal = QWidget()
        self._stack.addWidget(self._page_selfheal)

        body.addWidget(self._stack, stretch=3)
        card_lay.addLayout(body, stretch=1)
        main_lay.addWidget(self._card)

        self._select_tab(0)

    @staticmethod
    def _tab_style(selected: bool) -> str:
        if selected:
            return f"""
                QPushButton {{
                    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                        stop:0 rgba(54, 208, 245, 0.20), stop:1 rgba(54, 208, 245, 0.02));
                    color: {C.WHITE}; border: none; border-left: 2px solid {C.PRI};
                    border-radius: 0px; text-align: left; padding-left: 12px; font-weight: bold;
                }}
            """
        return f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: none; border-left: 2px solid transparent; border-radius: 0px;
                text-align: left; padding-left: 12px;
            }}
            QPushButton:hover {{
                color: {C.WHITE}; background: rgba(54, 208, 245, 0.06); border-left: 2px solid {C.BORDER_B};
            }}
        """

    def _select_tab(self, idx: int):
        self._stack.setCurrentIndex(idx)
        for i, btn in enumerate(self._tab_btns):
            btn.setStyleSheet(self._tab_style(i == idx))
        self._load_tab_content(idx)

    def _load_tab_content(self, idx: int):
        if not self._main_win:
            return

        if idx == 0:  # Memory
            lay = self._page_layout(self._page_memory)
            self._clear_layout(lay)
            ov = MemoryOverlay(parent=self._page_memory)
            lay.addWidget(ov)

        elif idx == 1:  # Customize
            lay = self._page_layout(self._page_customize)
            self._clear_layout(lay)
            cfg = _read_full_config()
            ov = CustomizeOverlay(
                cfg.get("assistant_name", "JARVIS") or "JARVIS",
                cfg.get("user_name", ""),
                cfg.get("ui_color", "") or DEFAULT_UI_COLOR,
                cfg.get("voice_name", ""),
                parent=self._page_customize,
            )
            ov.on_preview = self._main_win._preview_ui_color
            ov.saved.connect(self._main_win._apply_name_update)
            # Natural height of the form: if the card is shorter, scroll instead of squashing
            # the colour wheel underneath the hex box and the buttons.
            ov.setMinimumHeight(ov.layout().sizeHint().height())
            sa = QScrollArea(self._page_customize)
            sa.setWidgetResizable(True)
            sa.setFrameShape(QFrame.Shape.NoFrame)
            sa.setStyleSheet(
                "QScrollArea { background: transparent; border: none; }"
                "QScrollBar:vertical { background: transparent; width: 6px; border: none; }"
                "QScrollBar::handle:vertical { background: rgba(54, 208, 245, 0.35); border-radius: 3px; min-height: 24px; }"
                "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; }"
            )
            sa.setWidget(ov)
            lay.addWidget(sa)

        elif idx == 2:  # Audio Devices
            lay = self._page_layout(self._page_audio)
            self._clear_layout(lay)
            ov = AudioDeviceOverlay(parent=self._page_audio)
            ov.picked.connect(self._main_win._on_audio_devices_applied)
            lay.addWidget(ov)

        elif idx == 5:  # Plugins
            lay = self._page_layout(self._page_plugins)
            self._clear_layout(lay)
            plugins = self._main_win.get_plugins() if self._main_win.get_plugins else []
            ov = PluginManagerOverlay(plugins, parent=self._page_plugins)
            lay.addWidget(ov)

        elif idx == 6:  # Plugin Settings
            lay = self._page_layout(self._page_plugin_settings)
            self._clear_layout(lay)
            sections = self._main_win.get_plugin_settings() if self._main_win.get_plugin_settings else []
            ov = PluginSettingsOverlay(sections, parent=self._page_plugin_settings)
            lay.addWidget(ov)

        elif idx == 7:  # Remote Control
            lay = self._page_layout(self._page_remote)
            self._clear_layout(lay)
            if self._main_win.on_remote_clicked:
                res = self._main_win.on_remote_clicked()
                if res:
                    url, key = res[0], res[1]
                    auto = res[2] if len(res) >= 3 else ""
                    manual = res[3] if len(res) >= 4 else url
                    ov = RemoteKeyOverlay(url, key, auto_login_url=auto, manual_url=manual, expiry_secs=600, parent=self._page_remote)
                    ov.set_new_key_callback(self._main_win.on_remote_clicked)
                    lay.addWidget(ov)

        elif idx == 8:  # Setup Overlay
            lay = self._page_layout(self._page_setup)
            self._clear_layout(lay)
            ov = SetupOverlay(parent=self._page_setup)
            ov.done.connect(self._main_win._on_setup_done)
            ov.setMinimumHeight(540)
            sc = QScrollArea(); sc.setWidgetResizable(True); sc.setFrameShape(QFrame.Shape.NoFrame)
            sc.setStyleSheet("background: transparent;")
            sc.setWidget(ov)
            lay.addWidget(sc)

        elif idx == 9:  # Air Cursor
            lay = self._page_layout(self._page_air)
            self._clear_layout(lay)
            try:
                from core import air_cursor
                from core.air_cursor_ui import AirCursorPage
                lay.addWidget(AirCursorPage(air_cursor.service(), parent=self._page_air))
            except Exception as e:                      # optional feature: a problem here must not break Settings
                lbl = QLabel(f"Air Cursor is not available: {type(e).__name__}: {e}")
                lbl.setWordWrap(True)
                lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                lay.addWidget(lbl)

        elif idx == 10:  # Desktop Skills
            lay = self._page_layout(self._page_skills)
            self._clear_layout(lay)
            try:
                from core.skills.engine import engine as _skill_engine
                from core.skills.ui import SkillsPage
                sc = QScrollArea(); sc.setWidgetResizable(True); sc.setFrameShape(QFrame.Shape.NoFrame)
                sc.setStyleSheet("background: transparent;")
                sc.setWidget(SkillsPage(_skill_engine(), parent=self._page_skills))
                lay.addWidget(sc)
            except Exception as e:                      # optional feature: a problem here must not break Settings
                lbl = QLabel(f"Desktop Skills are not available: {type(e).__name__}: {e}")
                lbl.setWordWrap(True)
                lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                lay.addWidget(lbl)

        elif idx == 12:  # Self-Healing
            lay = self._page_layout(self._page_selfheal)
            self._clear_layout(lay)
            try:
                from core.self_healing.ui import SelfHealingPage
                lay.addWidget(SelfHealingPage(parent=self._page_selfheal))
            except Exception as e:                      # optional feature: a problem here must not break Settings
                lbl = QLabel(f"Self-Healing is not available: {type(e).__name__}: {e}")
                lbl.setWordWrap(True)
                lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                lay.addWidget(lbl)

        elif idx == 11:  # Integrations
            lay = self._page_layout(self._page_integrations)
            self._clear_layout(lay)
            try:
                from integrations.ui import IntegrationsPage
                sc = QScrollArea(); sc.setWidgetResizable(True); sc.setFrameShape(QFrame.Shape.NoFrame)
                sc.setStyleSheet("background: transparent;")
                sc.setWidget(IntegrationsPage(parent=self._page_integrations))
                lay.addWidget(sc)
            except Exception as e:                      # optional feature: a problem here must not break Settings
                lbl = QLabel(f"Integrations are not available: {type(e).__name__}: {e}")
                lbl.setWordWrap(True)
                lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                lay.addWidget(lbl)

    def _build_wake_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(12)

        hdr = QLabel("🎙  WAKE WORD DETECTION")
        hdr.setFont(QFont("Consolas", 10, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI};")
        lay.addWidget(hdr)

        desc = QLabel("Control offline voice activation ('Hey Jarvis'). When enabled, Jarvis listens passively in the background without transmitting audio to the server until the wake phrase is spoken.")
        desc.setFont(QFont("Segoe UI", 8))
        desc.setStyleSheet(f"color: {C.TEXT_MED};")
        desc.setWordWrap(True)
        lay.addWidget(desc)

        self._wake_toggle_btn = QPushButton("🎙  WAKE WORD: DISABLED")
        self._wake_toggle_btn.setFixedHeight(36)
        self._wake_toggle_btn.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        self._wake_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wake_toggle_btn.setStyleSheet(f"""
            QPushButton {{
                background: #001f2e; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 6px;
            }}
            QPushButton:hover {{ background: rgba(54, 208, 245, 0.2); }}
        """)
        self._wake_toggle_btn.clicked.connect(self._tap_wake_toggle)
        lay.addWidget(self._wake_toggle_btn)

        self._wake_sleep_action_btn = QPushButton("💤  MANUAL SLEEP / WAKE TOGGLE")
        self._wake_sleep_action_btn.setFixedHeight(32)
        self._wake_sleep_action_btn.setFont(QFont("Segoe UI", 8))
        self._wake_sleep_action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wake_sleep_action_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 6px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; }}
        """)
        self._wake_sleep_action_btn.clicked.connect(self._tap_wake_manual)
        lay.addWidget(self._wake_sleep_action_btn)
        lay.addStretch(1)
        return w

    def _tap_wake_toggle(self):
        if self._main_win and self._main_win.on_wake_toggle:
            cur_state = self._main_win.wake_get_state() if self._main_win.wake_get_state else {}
            new_en = not cur_state.get("enabled", False)
            res = self._main_win.on_wake_toggle(new_en)
            txt = "ENABLED" if new_en else "DISABLED"
            self._wake_toggle_btn.setText(f"🎙  WAKE WORD: {txt}")

    def _tap_wake_manual(self):
        if self._main_win and self._main_win.on_wake_manual:
            self._main_win.on_wake_manual()

    def _build_startup_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(12)

        hdr = QLabel("🌅  BRIEFING & STARTUP AUTOMATION")
        hdr.setFont(QFont("Consolas", 10, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI};")
        lay.addWidget(hdr)

        desc = QLabel("Configure daily automated briefings and Windows system boot behavior.")
        desc.setFont(QFont("Segoe UI", 8))
        desc.setStyleSheet(f"color: {C.TEXT_MED};")
        lay.addWidget(desc)

        # Briefing Button
        self._brief_toggle_btn = QPushButton("🌅  MORNING BRIEFING: ENABLED")
        self._brief_toggle_btn.setFixedHeight(34)
        self._brief_toggle_btn.setFont(QFont("Segoe UI", 9))
        self._brief_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._brief_toggle_btn.setStyleSheet(f"""
            QPushButton {{
                background: #001f2e; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 6px;
            }}
            QPushButton:hover {{ background: rgba(54, 208, 245, 0.2); }}
        """)
        self._brief_toggle_btn.clicked.connect(self._tap_brief_toggle)
        lay.addWidget(self._brief_toggle_btn)

        # Auto-start Button
        self._autostart_toggle_btn = QPushButton("◉  AUTO-START ON WINDOWS BOOT: OFF")
        self._autostart_toggle_btn.setFixedHeight(34)
        self._autostart_toggle_btn.setFont(QFont("Segoe UI", 9))
        self._autostart_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._autostart_toggle_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 6px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; }}
        """)
        self._autostart_toggle_btn.clicked.connect(self._tap_autostart_toggle)
        lay.addWidget(self._autostart_toggle_btn)

        # Desktop Shortcut Button
        sc_btn = QPushButton("⊞  CREATE DESKTOP SHORTCUT")
        sc_btn.setFixedHeight(34)
        sc_btn.setFont(QFont("Segoe UI", 9))
        sc_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sc_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 6px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; }}
        """)
        sc_btn.clicked.connect(lambda: self._main_win._create_desktop_shortcut() if self._main_win else None)
        lay.addWidget(sc_btn)
        lay.addStretch(1)
        return w

    def _tap_brief_toggle(self):
        if self._main_win:
            self._main_win._toggle_brief()
            from memory.config_manager import get_brief_enabled
            txt = "ENABLED" if get_brief_enabled() else "DISABLED"
            self._brief_toggle_btn.setText(f"🌅  MORNING BRIEFING: {txt}")

    def _tap_autostart_toggle(self):
        if self._main_win:
            self._main_win._toggle_autostart()
            on = self._main_win._check_autostart()
            txt = "ON" if on else "OFF"
            self._autostart_toggle_btn.setText(f"◉  AUTO-START ON WINDOWS BOOT: {txt}")

    def _clear_layout(self, lay):
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w:
                w.hide()
                w.deleteLater()

    @staticmethod
    def _page_layout(page: QWidget) -> QVBoxLayout:
        """The page's layout, created once. Building a new QVBoxLayout(page) on every
        tab visit fails ("already has a layout"), so a revisited tab kept stale
        content or showed nothing."""
        lay = page.layout()
        if lay is None:
            lay = QVBoxLayout(page)
        return lay

    def open_modal(self):
        self.reposition()
        self.show()
        self.raise_()

    def close_modal(self):
        self.hide()
        self.closed.emit()

    def reposition(self):
        p = self.parentWidget()
        if p:
            self.setGeometry(0, 0, p.width(), p.height())
            # Use the extra height of a tall window so long pages (Customise: colour wheel +
            # buttons) fit without scrolling; never smaller than the original 560.
            card = getattr(self, "_card", None)
            if card is not None:
                card.setFixedSize(760, max(560, min(720, p.height() - 24)))


class _ScanRule(QWidget):
    """The 2 px rule under the header: a hairline with a bright pulse that glides
    across it. Repaints a 2 px strip at 25 Hz — negligible, and paused while the
    window is hidden or minimised."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(2)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._pos = 0.0
        self._tmr = QTimer(self)
        self._tmr.timeout.connect(self._advance)

    def showEvent(self, event):
        super().showEvent(event)
        self._tmr.start(40)

    def hideEvent(self, event):
        self._tmr.stop()
        super().hideEvent(event)

    def _advance(self):
        self._pos = (self._pos + 0.006) % 1.3
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        W, H = self.width(), self.height()
        base = QLinearGradient(0, 0, W, 0)
        base.setColorAt(0.0, qcol(C.BORDER, 255))
        base.setColorAt(0.5, qcol(C.BORDER_B, 255))
        base.setColorAt(1.0, qcol(C.BORDER, 255))
        p.fillRect(0, 0, W, H, base)
        x = (self._pos - 0.15) * W
        g = QLinearGradient(x - W * 0.15, 0, x + W * 0.15, 0)
        g.setColorAt(0.0, qcol(C.PRI, 0))
        g.setColorAt(0.5, qcol(C.PRI, 230))
        g.setColorAt(1.0, qcol(C.PRI, 0))
        p.fillRect(QRectF(x - W * 0.15, 0, W * 0.3, H), g)
        p.end()


class _CenterOverlayContainer(QWidget):
    """Container that layers the holographic HUD canvas in the background and the chat overlay on top."""
    def __init__(self, hud: QWidget, overlay: QWidget, parent=None):
        super().__init__(parent)
        self._hud = hud
        self._overlay = overlay
        hud.setParent(self)
        overlay.setParent(self)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        w, h = self.width(), self.height()
        if w > 0 and h > 0:
            self._hud.setGeometry(0, 0, w, h)
            self._overlay.setGeometry(0, 0, w, h)
            self._sync_hud_insets()

    def _sync_hud_insets(self):
        """Header row height above the chat, message-box height below it (plus layout margins)."""
        try:
            lay = self._overlay.layout()
            chat = lay.itemAt(0).widget()
            composer = lay.itemAt(1).widget()
            hdr_h = chat.layout().itemAt(0).sizeHint().height()
            top = lay.contentsMargins().top() + hdr_h + chat.layout().spacing()
            bot = (lay.contentsMargins().bottom() + lay.spacing()
                   + max(composer.height(), composer.sizeHint().height()))
            if hasattr(self._hud, "set_safe_insets"):
                self._hud.set_safe_insets(top, bot)
        except Exception:
            pass


class MainWindow(QMainWindow):
    _log_sig        = pyqtSignal(str)
    _state_sig      = pyqtSignal(str)
    _mute_changed_sig = pyqtSignal()
    _conn_sig       = pyqtSignal(str)        # connection badge (thread-safe)
    _content_sig    = pyqtSignal(str, str)   # (title, text) — thread-safe content display
    _reconfig_sig   = pyqtSignal()           # trigger setup overlay from any thread
    _camera_sig     = pyqtSignal(bytes)      # show camera frame preview (small overlay)
    _cam_stream_sig = pyqtSignal(bool)       # True=start live stream, False=stop
    _cam_frame_sig  = pyqtSignal(bytes)      # live camera frame → HUD area
    _clipboard_sig  = pyqtSignal(str)        # clipboard text changed (thread-safe)
    _confirm_sig    = pyqtSignal(str, str)   # (title, detail) — irreversible-action gate
    _confirm_hide_sig = pyqtSignal()
    _wake_dl_sig    = pyqtSignal(bool, str)  # wake-word install finished (ok, message)
    _transcript_sig = pyqtSignal(str)        # live speech-to-text transcript into chat box
    _ui_evt_sig     = pyqtSignal(dict)       # popups / chat streaming / file chooser / emotion (any thread)
    _key_check_sig  = pyqtSignal(str, bool)  # (result sentence, ok) after API keys are saved
    _capture_sig    = pyqtSignal(bool, object)  # hide (True) / restore (False) JARVIS windows around a screenshot
    _phone_sig      = pyqtSignal()           # phone paired: the dashboard calls from its network thread

    def __init__(self, face_path: str):
        super().__init__()
        self._face_path = face_path

        # Load customization from config
        _cfg = _read_full_config()
        self._assistant_name: str = (_cfg.get("assistant_name") or "JARVIS").strip()
        _display = self._assistant_name.upper()

        # Apply the saved UI colour BEFORE panels/stylesheets are built
        _ui_color = (_cfg.get("ui_color") or "").strip()
        if _ui_color and _ui_color.lower() != DEFAULT_UI_COLOR:
            apply_ui_accent(_ui_color)
        apply_app_stylesheet()

        self.setWindowTitle(f"{_display} — {APP_VERSION}")
        self.setMinimumSize(_MIN_W, _MIN_H)
        self.resize(_DEFAULT_W, _DEFAULT_H)

        screen = QApplication.primaryScreen().availableGeometry()
        self.move(
            (screen.width()  - _DEFAULT_W) // 2,
            (screen.height() - _DEFAULT_H) // 2,
        )

        self.on_text_command   = None
        self.on_followup       = None
        self.on_file_action    = None
        self._evt_router       = None
        self._cap_was_max      = False
        self.on_remote_clicked = None   # callable: () -> (url, key) | None
        self.on_interrupt      = None   # callable: () -> None — stop JARVIS mid-speech
        self.on_voice_change   = None   # callable: () -> None — rebuild session with new voice
        self.on_audio_device_change = None  # callable: () -> None — reopen audio streams
        self._confirm_overlay  = None   # live ConfirmBanner, if one is on screen
        self.get_plugins       = None   # callable: () -> list[dict], set by JarvisLive
        self.get_plugin_settings = None # callable: () -> list[dict] settings schemas, set by JarvisLive
        self.on_wake_toggle    = None   # callable: (enable: bool) -> str, set by JarvisLive
        self.on_wake_manual    = None   # callable: () -> None — manual sleep/wake
        self.wake_get_state    = None   # callable: () -> dict {enabled, awake, ready}
        self._mute_lock        = threading.Lock()
        self._mute_file        = CONFIG_DIR / "microphone.muted"
        self._muted            = self._mute_file.exists()
        self._current_file: str | None = None
        self._remote_overlay: RemoteKeyOverlay | None = None
        self._customize_overlay: CustomizeOverlay | None = None

        central = QWidget()
        central.setStyleSheet(f"background: {C.BG};")
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_header())
        self._scan_rule = _ScanRule(central)
        root.addWidget(self._scan_rule)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        # 1. Left Collapsible Modern Sidebar
        self._sidebar = SidebarWidget(self)
        self._sidebar.new_chat_clicked.connect(self._start_new_chat)
        self._sidebar.search_changed.connect(self._on_search_changed)
        self._sidebar.settings_clicked.connect(self._open_settings_hub)
        self._sidebar.mute_clicked.connect(self._toggle_mute)
        body.addWidget(self._sidebar, stretch=0)

        # Wire up system metric bars to sidebar gauges
        self._bar_cpu = self._sidebar._bar_cpu
        self._bar_mem = self._sidebar._bar_mem
        self._bar_net = self._sidebar._bar_net
        self._bar_gpu = self._sidebar._bar_gpu
        self._bar_tmp = self._sidebar._bar_tmp
        self._uptime_lbl = QLabel("UP  --:--")
        self._proc_lbl = QLabel("PROC  --")

        # 2. Center Column: Holographic HUD + Chat Area + Floating Composer
        # Create HUD Canvas in background
        self.hud = HudCanvas(face_path, _display)
        self.hud.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        # Create Chat Area and Composer
        self._chat_overlay = QWidget()
        self._chat_overlay.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        co_lay = QVBoxLayout(self._chat_overlay)
        co_lay.setContentsMargins(14, 6, 14, 10)
        co_lay.setSpacing(8)

        self._chat_area = ChatAreaWidget(self._chat_overlay)
        co_lay.addWidget(self._chat_area, stretch=1)

        self._composer = MessageComposer(self._chat_overlay)
        self._composer.send_message.connect(self._on_composer_send)
        self._composer.attach_file.connect(self._browse_attach_file)
        self._composer.toggle_mic.connect(self._toggle_mute)
        self._composer.interrupt.connect(self._do_interrupt)
        co_lay.addWidget(self._composer, stretch=0)

        # Center Composite Container (manages geometry of HUD + Chat Overlay)
        self._center_container = _CenterOverlayContainer(self.hud, self._chat_overlay)
        self._center_container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        # Live camera container — replaces HUD when camera stream is active
        _cam_cont = QWidget()
        _cam_cont.setStyleSheet("background: #020509;")
        _cam_v = QVBoxLayout(_cam_cont)
        _cam_v.setContentsMargins(0, 0, 0, 0)
        _cam_v.setSpacing(0)
        _cam_hdr = QHBoxLayout()
        _cam_hdr.setContentsMargins(8, 5, 8, 5)
        _cam_title = QLabel("◈  CAMERA FEED")
        _cam_title.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
        _cam_title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        _cam_hdr.addWidget(_cam_title)
        _cam_hdr.addStretch()
        _cam_x = QPushButton("✕  CLOSE")
        _cam_x.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
        _cam_x.setCursor(Qt.CursorShape.PointingHandCursor)
        _cam_x.setStyleSheet(f"""
            QPushButton {{
                color: {C.TEXT_DIM}; background: transparent;
                border: none; padding: 2px 6px;
            }}
            QPushButton:hover {{ color: {C.PRI}; }}
        """)
        _cam_x.clicked.connect(self.stop_camera_stream)
        _cam_hdr.addWidget(_cam_x)
        _cam_v.addLayout(_cam_hdr)
        self._cam_live_lbl = QLabel()
        self._cam_live_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._cam_live_lbl.setStyleSheet("background: transparent;")
        self._cam_live_lbl.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        _cam_v.addWidget(self._cam_live_lbl, stretch=1)

        # Stack: 0 = Center Container (HUD + Chat + Composer), 1 = Live Camera
        self._hud_cam_stack = QStackedWidget()
        self._hud_cam_stack.addWidget(self._center_container)
        self._hud_cam_stack.addWidget(_cam_cont)

        # Preserved content panel (for briefings and search results via show_content())
        self._content_panel = self._build_content_panel()

        self._center_split = QSplitter(Qt.Orientation.Vertical)
        self._center_split.setStyleSheet(f"""
            QSplitter::handle {{
                background: {C.BORDER};
                height: 4px;
            }}
            QSplitter::handle:hover {{
                background: {C.PRI_DIM};
            }}
        """)
        self._center_split.addWidget(self._hud_cam_stack)
        self._center_split.addWidget(self._content_panel)
        self._center_split.setStretchFactor(0, 5)
        self._center_split.setStretchFactor(1, 1)
        self._center_split.setCollapsible(0, False)
        body.addWidget(self._center_split, stretch=1)

        # Internal activity logger and dropzone retained for backward compatibility
        self._log = LogWidget()
        self._drop_zone = FileDropZone()
        self._drop_zone.file_selected.connect(self._on_file_selected)
        self._file_hint = QLabel("No file loaded")
        self._input = QLineEdit()
        self._interrupt_btn = QPushButton()
        self._mute_btn = QPushButton()

        root.addLayout(body, stretch=1)
        self._footer = self._build_footer()
        root.addWidget(self._footer)

        # Settings Hub Modal (Centered modern modal with all preserved settings)
        self._settings_modal = SettingsHubModal(self.centralWidget(), self)

        # Quick drawer retained
        self._quick_drawer = self._build_quick_drawer()
        self._update_autostart_btn(self._check_autostart())
        from memory.config_manager import get_brief_enabled as _gbe
        self._update_brief_btn(_gbe())

        self._clock_tmr = QTimer(self)
        self._clock_tmr.timeout.connect(self._tick_clock)
        self._clock_tmr.start(1000)
        self._tick_clock()

        self._metric_tmr = QTimer(self)
        self._metric_tmr.timeout.connect(self._update_metrics)
        self._metric_tmr.start(2000)
        self._update_metrics()

        self._log_sig.connect(self._on_log_received)
        self._key_check_sig.connect(self._on_key_checked)
        self._ui_evt_sig.connect(self._on_ui_event)
        self._capture_sig.connect(self._on_capture_toggle)
        self._state_sig.connect(self._apply_state)
        self._mute_changed_sig.connect(self._render_microphone_state)
        self._conn_sig.connect(self._apply_connection)
        self._content_sig.connect(self._show_content)
        self._reconfig_sig.connect(self._show_setup)
        self._phone_sig.connect(self.notify_phone_connected)
        self._camera_sig.connect(self._show_camera_frame)
        self._confirm_sig.connect(self._show_confirm_banner)
        self._confirm_hide_sig.connect(self._hide_confirm_banner)
        self._cam_stream_sig.connect(self._on_cam_stream)
        self._cam_frame_sig.connect(self._on_cam_frame)
        self._clipboard_sig.connect(self._show_clipboard_panel)
        self._wake_dl_sig.connect(self._on_wake_install_done)
        self._transcript_sig.connect(self._on_transcript_received)
        self._cam_stop = threading.Event()

        # Camera preview overlay
        self._cam_preview = _CameraPreview(self.centralWidget())

        # Clipboard panel
        self._clipboard_panel = ClipboardPanel(self.centralWidget())
        self._clipboard_panel.action_requested.connect(self._on_clipboard_action)
        QApplication.clipboard().dataChanged.connect(self._on_clipboard_changed)

        self._overlay: SetupOverlay | None = None
        self._ready = self._check_config()
        if not self._ready:
            self._show_setup()

        # Load persistent conversation history on boot
        self._chat_area.load_persistent_history(self._assistant_name)

        sc_mute = QShortcut(QKeySequence("F4"), self)
        sc_mute.activated.connect(self._toggle_mute)
        sc_full = QShortcut(QKeySequence("F11"), self)
        sc_full.activated.connect(self._toggle_fullscreen)
        sc_intr = QShortcut(QKeySequence("Escape"), self)
        sc_intr.activated.connect(self._do_interrupt)

        # Air Cursor: only the status pill and the calibration hook are set up here. Nothing starts, the camera stays
        # off, and the hand model is not even loaded until the user starts Air Cursor.
        self._air_bridge = None
        try:
            from core import air_cursor, air_cursor_ui
            self._air_bridge = air_cursor_ui.install(air_cursor.service())
        except Exception as e:
            print(f"[AirCursor] not installed in the window: {type(e).__name__}: {e}")

        # Desktop Skills: only the "Teach Mode is recording / skill running" pill. Nothing records until the user asks.
        self._skills_bridge = None
        try:
            from core.skills import ui as _skills_ui
            from core.skills.engine import engine as _skill_engine
            self._skills_bridge = _skills_ui.install(_skill_engine())
        except Exception as e:
            print(f"[Skills] not installed in the window: {type(e).__name__}: {e}")

        from ultimate.panel import Panel
        self._ultimate = Panel(self, self._ultimate_button)
        self._apply_connection("connecting")
        if self._muted:
            self._render_microphone_state()
        else:
            self._apply_state("IDLE")

    def _on_transcript_received(self, text: str):
        if not text:
            return
        if not self._composer.edit.toPlainText().strip() or getattr(self, "_transcript_active", False):
            self._transcript_active = True
            self._composer.edit.setPlainText(text)
            self._composer.edit._adjust_height()

    def _on_log_received(self, text: str):
        self._log.append_log(text)
        if text.startswith("You: "):
            u_text = text[5:].strip()
            self._chat_area.add_message("user", u_text)
            self._transcript_active = False
            if self._composer.edit.toPlainText().strip() == u_text:
                self._composer.edit.clear()
                self._composer.edit._adjust_height()
        elif text.startswith(f"{self._assistant_name}: ") or text.startswith("JARVIS: "):
            a_text = text.split(":", 1)[1].strip()
            self._chat_area.add_message("assistant", a_text)
        elif text.startswith("FILE: "):
            self._chat_area.add_message("system", text)
        elif text.startswith("SYS: ") or text.startswith("ERR: "):
            if any(k in text for k in ("Awake", "Sleeping", "Reconnected", "online", "Shutdown", "failed", "offline", "Ready")):
                self._chat_area.add_message("system", text)

    def _on_composer_send(self, text: str):
        if not text:
            return
        from core.prime.registry import VERSIONS
        command = text.strip().rstrip(".!?").casefold()
        if command == "return to jarvis" or (command.startswith("talk to ") and command[8:] in VERSIONS):
            agent = command[8:] if command.startswith("talk to ") else None
            self._prime_agent, self._prime_scope = agent, None
            label = agent.upper() if agent else "JARVIS"
            self._composer.edit.setPlaceholderText("Message " + label)
            self._chat_area.add_message("system", "Chatting with " + label + ".")
            return
        specialist = getattr(self, "_prime_agent", None)
        self._chat_area.add_message("user", (specialist.upper() + " · " if specialist else "") + text)
        if specialist and self.on_text_command:
            scope = getattr(self, "_prime_scope", None)
            self._prime_scope = None
            self._apply_state("THINKING")
            threading.Thread(target=self.on_text_command, args=(text,), kwargs={
                "specialist": specialist, "scope": scope}, daemon=True).start()
            return
        from core.presentation import current_task_progress, is_task_progress_question
        from core.prime.router import PREFIX, PROJECT_LIST
        if PREFIX.sub("",command) not in PROJECT_LIST and is_task_progress_question(text):
            # A status check can arrive while the current reply is still streaming.
            self._chat_area.add_message("assistant", current_task_progress())
            return
        self._apply_state("THINKING")
        if self.on_text_command:
            threading.Thread(target=self.on_text_command, args=(text,), daemon=True).start()

    def _browse_attach_file(self):
        fn, _ = QFileDialog.getOpenFileName(self, "Attach File for Analysis", "", "All Files (*.*)")
        if fn:
            self._on_file_selected(fn)
            self._composer.set_attached_file(fn)

    def _start_new_chat(self):
        if getattr(self, "_prime_agent", None):
            self._prime_agent = self._prime_scope = None
            self._composer.edit.setPlaceholderText("Message JARVIS")
        self._chat_area.clear_chat_view()
        self._chat_area.add_message(
            "assistant",
            f"Good day. I am {self._assistant_name}. How can I assist you?",
            persist=False,
        )

    def _on_search_changed(self, query: str):
        self._chat_area.filter_messages(query)

    def _open_settings_hub(self):
        if hasattr(self, '_settings_modal'):
            self._settings_modal.open_modal()

    def _show_camera_frame(self, img_bytes: bytes):
        """Slot — display camera preview overlay (main thread)."""
        self._cam_preview.show_frame(img_bytes)
        cw = self.centralWidget()
        pw = _CameraPreview._W
        ph = self._cam_preview.height()
        self._cam_preview.setGeometry(
            cw.width() - _RIGHT_W - pw - 12,
            cw.height() - ph - 28,
            pw, ph,
        )

    # --- Live camera stream in HUD area ------------------------------------
    def _on_cam_stream(self, start: bool) -> None:
        if start:
            self._hud_cam_stack.setCurrentIndex(1)
        else:
            self._hud_cam_stack.setCurrentIndex(0)
            self._cam_live_lbl.clear()

    def _on_cam_frame(self, data: bytes) -> None:
        px = QPixmap()
        px.loadFromData(data)
        if not px.isNull():
            w, h = self._cam_live_lbl.width(), self._cam_live_lbl.height()
            if w > 1 and h > 1:
                self._cam_live_lbl.setPixmap(
                    px.scaled(w, h,
                              Qt.AspectRatioMode.KeepAspectRatio,
                              Qt.TransformationMode.SmoothTransformation)
                )

    def start_camera_stream(self) -> None:
        self._cam_stop.clear()
        self._cam_stream_sig.emit(True)
        t = threading.Thread(target=self._cam_loop, daemon=True, name="cam-stream")
        t.start()

    def _cam_loop(self) -> None:
        # The camera itself is owned by core/camera_manager.py (14 Nov 2026), so this feed and Air Cursor can run at
        # the same time instead of fighting over the device. Same camera_index setting as before.
        sub = None
        try:
            import cv2
            from core.camera_manager import CAMERA
            sub = CAMERA.subscribe("live-feed")
            skipped = 0
            while not self._cam_stop.is_set():
                frame, _ts, _seq = sub.wait(timeout=0.5)
                if frame is None:
                    if CAMERA.status()["state"] == "error" and skipped == 0:
                        print(f"[Camera] {CAMERA.status()['error']}")
                        skipped = 1
                    continue
                if skipped < 5:                     # warm-up frames, as before
                    skipped = max(skipped, 1) + 1
                    continue
                _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 65])
                self._cam_frame_sig.emit(buf.tobytes())
        except Exception as e:
            print(f"[Camera] Stream error: {e}")
        finally:
            if sub is not None:
                sub.close()
            self._cam_stream_sig.emit(False)

    def stop_camera_stream(self) -> None:
        self._cam_stop.set()

    # ------------------------------------------------------------------
    # Icon generation — arc-reactor style, rendered with Pillow
    # ------------------------------------------------------------------
    @staticmethod
    def _build_jarvis_icon(out_path: Path) -> bool:
        """
        Render a JARVIS arc-reactor icon at 4× resolution and downsample
        for crisp results at all sizes. Saves a multi-res .ico to out_path.
        Returns True on success.
        """
        try:
            import math
            import PIL.Image
            import PIL.ImageDraw
            import PIL.ImageFilter
        except ImportError:
            return False

        CYAN   = (0, 212, 255)
        DIM    = (0, 100, 140)
        DARK   = (0, 6, 10)
        GLOW   = (0, 160, 200)
        WHITE  = (220, 240, 255)

        def _render(sz: int) -> PIL.Image.Image:
            S  = sz * 4                     # draw at 4× then downscale
            img = PIL.Image.new("RGBA", (S, S), (0, 0, 0, 0))
            d   = PIL.ImageDraw.Draw(img)
            cx = cy = S // 2

            # ── filled background circle ──────────────────────────────────
            R = S // 2 - 2
            d.ellipse([cx-R, cy-R, cx+R, cy+R], fill=(*DARK, 255))

            # ── outer border ring ─────────────────────────────────────────
            lw = max(2, S // 40)
            d.ellipse([cx-R, cy-R, cx+R, cy+R],
                      outline=(*CYAN, 220), width=lw)

            # ── mid decorative ring ───────────────────────────────────────
            R2 = int(R * 0.72)
            d.ellipse([cx-R2, cy-R2, cx+R2, cy+R2],
                      outline=(*DIM, 180), width=max(1, lw // 2))

            # ── 6 radial spokes (hex bolt) ────────────────────────────────
            R_inner = int(R * 0.30)
            R_outer = int(R * 0.62)
            spoke_w = max(1, S // 80)
            for i in range(6):
                angle = math.radians(i * 60 - 30)
                x1 = cx + int(R_inner * math.cos(angle))
                y1 = cy + int(R_inner * math.sin(angle))
                x2 = cx + int(R_outer * math.cos(angle))
                y2 = cy + int(R_outer * math.sin(angle))
                d.line([x1, y1, x2, y2], fill=(*GLOW, 200), width=spoke_w)

            # ── 6 tick marks on outer ring ────────────────────────────────
            for i in range(6):
                angle = math.radians(i * 60)
                for dr in range(lw * 2):
                    rx = (R - lw - dr)
                    d.point(
                        [cx + int(rx * math.cos(angle)),
                         cy + int(rx * math.sin(angle))],
                        fill=(*WHITE, 220),
                    )

            # ── inner glowing ring ────────────────────────────────────────
            Ri = int(R * 0.26)
            d.ellipse([cx-Ri, cy-Ri, cx+Ri, cy+Ri],
                      outline=(*CYAN, 255), width=max(2, lw))

            # ── bright glow soft blur applied before core ─────────────────
            # (draw a slightly larger cyan circle on a separate layer)
            glow_layer = PIL.Image.new("RGBA", (S, S), (0, 0, 0, 0))
            gd = PIL.ImageDraw.Draw(glow_layer)
            Rc = int(R * 0.13)
            gd.ellipse([cx-Rc*2, cy-Rc*2, cx+Rc*2, cy+Rc*2],
                       fill=(*CYAN, 110))
            glow_layer = glow_layer.filter(PIL.ImageFilter.GaussianBlur(S // 14))
            img = PIL.Image.alpha_composite(img, glow_layer)
            d   = PIL.ImageDraw.Draw(img)

            # ── core dot ──────────────────────────────────────────────────
            d.ellipse([cx-Rc, cy-Rc, cx+Rc, cy+Rc], fill=(*WHITE, 255))

            # ── downscale to target size ──────────────────────────────────
            return img.resize((sz, sz), PIL.Image.LANCZOS)

        try:
            sizes  = [256, 128, 64, 48, 32, 16]
            frames = [_render(s) for s in sizes]
            frames[0].save(
                out_path,
                format="ICO",
                append_images=frames[1:],
                sizes=[(s, s) for s in sizes],
            )
            return True
        except Exception as e:
            print(f"[Shortcut] ⚠️  Icon generation failed: {e}")
            return False

    @staticmethod
    def _create_lnk_windows(lnk: str, target: str, args: str,
                             work_dir: str, icon_loc: str) -> None:
        """
        Create a Windows .lnk shortcut WITHOUT launching PowerShell or cmd.
        Tries win32com (pywin32) first; falls back to wscript.exe + VBScript.
        wscript.exe is a GUI-mode host — it never opens a console window.
        """
        # ── Option 1: pywin32 (pure Python COM, zero subprocess) ──────────
        try:
            from win32com.client import Dispatch   # type: ignore
            sh = Dispatch("WScript.Shell")
            sc = sh.CreateShortCut(lnk)
            sc.TargetPath       = target
            sc.Arguments        = f'"{args}"'
            sc.WorkingDirectory = work_dir
            sc.Description      = "J.A.R.V.I.S AI Assistant"
            sc.IconLocation     = icon_loc
            sc.save()
            return
        except ImportError:
            pass

        # ── Option 2: wscript.exe + VBScript (always available on Windows,
        #    GUI-mode executable — never opens a console window) ────────────
        vbs = "\n".join([
            'Set ws = CreateObject("WScript.Shell")',
            f'Set sc = ws.CreateShortcut("{lnk}")',
            f'sc.TargetPath = "{target}"',
            f'sc.Arguments = Chr(34) & "{args}" & Chr(34)',
            f'sc.WorkingDirectory = "{work_dir}"',
            'sc.Description = "J.A.R.V.I.S AI Assistant"',
            f'sc.IconLocation = "{icon_loc}"',
            'sc.Save',
        ])
        import tempfile
        fd, tmp = tempfile.mkstemp(suffix=".vbs")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(vbs)
            proc = subprocess.Popen(
                ["wscript.exe", "/nologo", tmp],
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW,
            )
            proc.wait(timeout=10)
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass

    @staticmethod
    def _get_desktop_dir() -> Path:
        """
        Resolve the user's REAL desktop directory instead of assuming
        ~/Desktop, which breaks when:
          • OneDrive "Known Folder Move" relocates the desktop
            (C:/Users/x/OneDrive/Desktop) — very common on Win 10/11;
          • the XDG desktop is localized on Linux (~/Masaüstü,
            ~/Schreibtisch, ~/Bureau, …).
        Falls back to ~/Desktop only as a last resort.
        """
        home = Path.home()
        _os = platform.system()

        if _os == "Windows":
            # ── 1) SHGetKnownFolderPath(FOLDERID_Desktop) — the canonical
            #       answer; follows OneDrive redirection. No dependencies. ──
            try:
                import ctypes
                from ctypes import wintypes

                class _GUID(ctypes.Structure):
                    _fields_ = [("Data1", wintypes.DWORD),
                                ("Data2", wintypes.WORD),
                                ("Data3", wintypes.WORD),
                                ("Data4", ctypes.c_ubyte * 8)]

                # FOLDERID_Desktop {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
                fid = _GUID(0xB4BFCC3A, 0xDB2C, 0x424C,
                            (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9,
                                                 0x9A, 0x87, 0xC6, 0x41))
                buf = ctypes.c_wchar_p()
                if ctypes.windll.shell32.SHGetKnownFolderPath(
                        ctypes.byref(fid), 0, None, ctypes.byref(buf)) == 0:
                    p = Path(buf.value)
                    ctypes.windll.ole32.CoTaskMemFree(buf)
                    if p.is_dir():
                        return p
            except Exception:
                pass

            # ── 2) Registry: User Shell Folders (may contain %VARS%) ──────
            try:
                import winreg
                with winreg.OpenKey(
                        winreg.HKEY_CURRENT_USER,
                        r"Software\Microsoft\Windows\CurrentVersion"
                        r"\Explorer\User Shell Folders") as key:
                    val, _t = winreg.QueryValueEx(key, "Desktop")
                p = Path(os.path.expandvars(val))
                if p.is_dir():
                    return p
            except Exception:
                pass

        elif _os == "Linux":
            # ── xdg-user-dir honours localized names (~/Masaüstü, …) ──────
            try:
                out = subprocess.run(["xdg-user-dir", "DESKTOP"],
                                     capture_output=True, text=True, timeout=5)
                p = Path(out.stdout.strip())
                if out.stdout.strip() and p != home and p.is_dir():
                    return p
            except Exception:
                pass
            try:
                cfg = home / ".config" / "user-dirs.dirs"
                for line in cfg.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("XDG_DESKTOP_DIR"):
                        val = line.split("=", 1)[1].strip().strip('"')
                        p = Path(val.replace("$HOME", str(home)))
                        if p != home and p.is_dir():
                            return p
            except Exception:
                pass

        # macOS: ~/Desktop is always the real path (localization is
        # display-only). Everything else lands here as a last resort.
        return home / "Desktop"

    def _create_desktop_shortcut(self):
        """
        Create a desktop shortcut on Windows / macOS / Linux.
        Never opens a terminal, console, or PowerShell window on any platform.
        """
        import stat as _stat
        script  = Path(__file__).resolve().parent / "main.py"
        python  = Path(sys.executable)
        desktop = self._get_desktop_dir()

        # Arc-reactor icon (.ico — also exported as .png for Linux/macOS)
        ico_path = Path(__file__).resolve().parent / "config" / "jarvis.ico"
        if not ico_path.exists():
            self._build_jarvis_icon(ico_path)

        try:
            _os = platform.system()

            # ── Windows ───────────────────────────────────────────────────────
            if _os == "Windows":
                pythonw  = python.parent / "pythonw.exe"
                target   = str(pythonw if pythonw.exists() else python)
                lnk      = str(desktop / "J.A.R.V.I.S.lnk")
                icon_loc = str(ico_path) if ico_path.exists() else f"{target},0"
                self._create_lnk_windows(lnk, target, str(script),
                                         str(script.parent), icon_loc)

            # ── macOS — proper .app bundle (no Terminal window) ───────────────
            elif _os == "Darwin":
                app     = desktop / "J.A.R.V.I.S.app"
                mac_dir = app / "Contents" / "MacOS"
                res_dir = app / "Contents" / "Resources"
                mac_dir.mkdir(parents=True, exist_ok=True)
                res_dir.mkdir(exist_ok=True)

                # Launcher executable (bash — runs as background process,
                # macOS does NOT open Terminal for executables inside .app bundles)
                launcher = mac_dir / "JARVIS"
                launcher.write_text(
                    "#!/usr/bin/env bash\n"
                    f'cd "{script.parent}"\n'
                    f'exec "{python}" "{script}"\n'
                )
                launcher.chmod(launcher.stat().st_mode
                               | _stat.S_IEXEC | _stat.S_IXGRP | _stat.S_IXOTH)

                # Minimal Info.plist (required for .app recognition)
                (app / "Contents" / "Info.plist").write_text(
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                    '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                    '<plist version="1.0"><dict>\n'
                    '  <key>CFBundleExecutable</key><string>JARVIS</string>\n'
                    '  <key>CFBundleIdentifier</key>'
                    '<string>com.jarvis.assistant</string>\n'
                    '  <key>CFBundleName</key><string>J.A.R.V.I.S</string>\n'
                    '  <key>CFBundlePackageType</key><string>APPL</string>\n'
                    '  <key>CFBundleVersion</key><string>1.0</string>\n'
                    '</dict></plist>\n'
                )

                # Optional: copy icon as .icns (skip silently if Pillow is missing)
                try:
                    import PIL.Image
                    icns = res_dir / "AppIcon.icns"
                    PIL.Image.open(ico_path).save(icns, format="ICNS")
                    # Inject icon reference into plist
                    plist = app / "Contents" / "Info.plist"
                    txt = plist.read_text()
                    plist.write_text(
                        txt.replace(
                            '</dict></plist>',
                            '  <key>CFBundleIconFile</key>'
                            '<string>AppIcon</string>\n</dict></plist>\n',
                        )
                    )
                except Exception:
                    pass  # icon is optional

            # ── Linux — .desktop file (Terminal=false, no console) ────────────
            else:
                # Export .ico → .png for better desktop integration
                png_path = ico_path.with_suffix(".png")
                if not png_path.exists() and ico_path.exists():
                    try:
                        import PIL.Image
                        PIL.Image.open(ico_path).resize(
                            (256, 256), PIL.Image.LANCZOS
                        ).save(png_path, format="PNG")
                    except Exception:
                        png_path = ico_path  # fallback to .ico

                icon_line = f"Icon={png_path}\n" if png_path.exists() else ""
                desk = desktop / "J.A.R.V.I.S.desktop"
                desk.write_text(
                    "[Desktop Entry]\n"
                    "Name=J.A.R.V.I.S\n"
                    f"Exec={python} {script}\n"
                    f"Path={script.parent}\n"
                    "Type=Application\n"
                    "Terminal=false\n"
                    "Categories=Utility;\n"
                    + icon_line
                )
                desk.chmod(desk.stat().st_mode | 0o755)

            self._log.append_log("SYS: Desktop shortcut created.")
        except Exception as e:
            self._log.append_log(f"ERR: Shortcut failed — {e}")

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cw = self.centralWidget()
        if self._overlay and self._overlay.isVisible():
            ow, oh = 460, 390
            self._overlay.setGeometry(
                (cw.width()  - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
        if self._remote_overlay and self._remote_overlay.isVisible():
            ow, oh = RemoteKeyOverlay._OW, RemoteKeyOverlay._OH
            self._remote_overlay.setGeometry(
                (cw.width()  - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
        if self._customize_overlay and self._customize_overlay.isVisible():
            ow, oh = CustomizeOverlay._OW, CustomizeOverlay._OH
            self._customize_overlay.setGeometry(
                (cw.width()  - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
        # Camera preview — bottom-right corner of the center/HUD area
        pw = _CameraPreview._W
        ph = self._cam_preview.height() or _CameraPreview._H
        self._cam_preview.setGeometry(
            cw.width() - _RIGHT_W - pw - 12,
            cw.height() - ph - 28,
            pw, ph,
        )
        # Clipboard panel — bottom-center
        if hasattr(self, '_clipboard_panel') and self._clipboard_panel.isVisible():
            self._position_clipboard_panel()
        # Quick drawer — reposition if open
        if hasattr(self, '_quick_drawer') and self._quick_drawer.isVisible():
            self._position_quick_drawer()

    def _update_metrics(self):
        snap = _metrics.snapshot()

        # CPU
        cpu = snap["cpu"]
        self._bar_cpu.set_value(cpu, f"{cpu:.0f}%")

        # MEM
        mem = snap["mem"]
        self._bar_mem.set_value(mem, f"{mem:.0f}%")

        # NET
        net = snap["net"]
        if net < 1.0:
            net_str = f"{net*1024:.0f}KB/s"
        else:
            net_str = f"{net:.1f}MB/s"
        net_pct = min(100, net * 10)  # 10 MB/s = %100
        self._bar_net.set_value(net_pct, net_str)

        # GPU
        gpu = snap["gpu"]
        if gpu >= 0:
            self._bar_gpu.set_value(gpu, f"{gpu:.0f}%")
        else:
            self._bar_gpu.set_value(0, "N/A")

        # TMP
        tmp = snap["tmp"]
        if tmp >= 0:
            tmp_pct = min(100, (tmp / 100) * 100)
            self._bar_tmp.set_value(tmp_pct, f"{tmp:.0f}°C")
        else:
            self._bar_tmp.set_value(0, "N/A")

        try:
            boot_t  = psutil.boot_time()
            elapsed = time.time() - boot_t
            h = int(elapsed // 3600)
            m = int((elapsed % 3600) // 60)
            self._uptime_lbl.setText(f"UP  {h:02d}:{m:02d}")
        except Exception:
            self._uptime_lbl.setText("UP  --:--")

        try:
            proc_count = len(psutil.pids())
            self._proc_lbl.setText(f"PROC  {proc_count}")
        except Exception:
            self._proc_lbl.setText("PROC  --")


    def _build_header(self) -> QWidget:
        w = QWidget()
        w.setFixedHeight(54)
        w.setStyleSheet(f"background: qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                        f"stop:0 {C.PANEL2}, stop:1 {C.DARK}); border: none;")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(16, 0, 16, 0)

        def _badge(txt, color=C.TEXT_MED):
            l = QLabel(txt)
            l.setFont(hud_font(8, bold=True, spacing=2.0))
            l.setStyleSheet(f"color: {color}; background: transparent;")
            return l

        lay.addWidget(_badge(APP_VERSION, C.PRI_DIM))
        lay.addSpacing(8)
        self._drawer_btn = QPushButton("⚙")
        self._drawer_btn.setFixedSize(26, 26)
        self._drawer_btn.setFont(QFont(F_HUD, 11))
        self._drawer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._drawer_btn.setToolTip("Settings & Controls")
        self._drawer_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 4px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; }}
            QPushButton:checked {{ color: {C.PRI}; border-color: {C.PRI}; background: {C.PRI_GHO}; }}
        """)
        self._drawer_btn.setCheckable(True)
        self._drawer_btn.clicked.connect(self._toggle_drawer)
        lay.addWidget(self._drawer_btn)
        lay.addStretch()

        mid = QVBoxLayout(); mid.setSpacing(1)
        _disp = self._assistant_name.upper()
        self._title_lbl = QLabel(_disp)
        self._title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._title_lbl.setFont(hud_font(18, bold=True, spacing=9.0))
        self._title_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent;")
        mid.addWidget(self._title_lbl)
        _sub_text = ("Just A Rather Very Intelligent System"
                     if _disp in ("JARVIS", "J.A.R.V.I.S")
                     else "Personal AI Assistant")
        self._sub_lbl = QLabel(_sub_text)
        self._sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._sub_lbl.setFont(hud_font(7, spacing=2.4))
        self._sub_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        mid.addWidget(self._sub_lbl)
        lay.addLayout(mid)
        lay.addStretch()

        right_col = QVBoxLayout(); right_col.setSpacing(2)
        self._clock_lbl = QLabel("00:00:00")
        self._clock_lbl.setFont(hud_font(16, bold=True, spacing=2.0))
        self._clock_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._clock_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        right_col.addWidget(self._clock_lbl)
        self._date_lbl = QLabel("")
        self._date_lbl.setFont(hud_font(7, spacing=1.6))
        self._date_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        self._date_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        right_col.addWidget(self._date_lbl)
        lay.addLayout(right_col)
        self._ultimate_button = QPushButton("Ultimate")
        self._ultimate_button.setStyleSheet(f"color:{C.PRI}; background:{C.PANEL2}; border:1px solid {C.BORDER}; border-radius:5px; padding:4px 8px;")
        self._ultimate_button.setToolTip("Jarvis Ultimate features and experience settings")
        lay.addWidget(self._ultimate_button)
        return w

    def _tick_clock(self):
        self._clock_lbl.setText(time.strftime("%H:%M:%S"))
        self._date_lbl.setText(time.strftime("%a %d %b %Y"))

    def _build_quick_drawer(self) -> QWidget:
        """Floating overlay panel shown when the ⚙ header button is toggled."""
        _BTN_STYLE_PRI = f"""
            QPushButton {{
                background: #071420; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px;
                text-align: left; padding: 0 8px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """
        _BTN_STYLE_DIM = f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
                text-align: left; padding: 0 8px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.BORDER_B}; }}
        """

        w = QWidget(self.centralWidget())
        w.setObjectName("QuickDrawer")
        w.setStyleSheet(f"""
            QWidget#QuickDrawer {{
                background: {C.DARK};
                border: 1px solid {C.BORDER_B};
                border-top: none;
                border-radius: 0 0 6px 6px;
            }}
        """)
        w.hide()

        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(5)

        hdr = QLabel("◈ CONTROLS")
        hdr.setFont(QFont(F_HUD, 7, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent; "
                          f"border-bottom: 1px solid {C.BORDER}; padding-bottom: 4px;")
        lay.addWidget(hdr)

        remote_btn = QPushButton("◉  REMOTE CONTROL")
        remote_btn.setFixedHeight(30)
        remote_btn.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
        remote_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        remote_btn.setStyleSheet(_BTN_STYLE_PRI)
        remote_btn.clicked.connect(self._open_remote)
        lay.addWidget(remote_btn)

        fs_btn = QPushButton("⛶  FULLSCREEN  [F11]")
        fs_btn.setFixedHeight(26)
        fs_btn.setFont(QFont(F_HUD, 7))
        fs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        fs_btn.setStyleSheet(_BTN_STYLE_DIM)
        fs_btn.clicked.connect(self._toggle_fullscreen)
        lay.addWidget(fs_btn)

        sc_btn = QPushButton("⊞  CREATE DESKTOP SHORTCUT")
        sc_btn.setFixedHeight(26)
        sc_btn.setFont(QFont(F_HUD, 7))
        sc_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sc_btn.setStyleSheet(_BTN_STYLE_DIM)
        sc_btn.clicked.connect(self._create_desktop_shortcut)
        lay.addWidget(sc_btn)

        self._autostart_btn = QPushButton("◉  AUTO-START: OFF")
        self._autostart_btn.setFixedHeight(26)
        self._autostart_btn.setFont(QFont(F_HUD, 7))
        self._autostart_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._autostart_btn.clicked.connect(self._toggle_autostart)
        lay.addWidget(self._autostart_btn)

        cust_btn = QPushButton("⚙  CUSTOMISE ASSISTANT")
        cust_btn.setFixedHeight(26)
        cust_btn.setFont(QFont(F_HUD, 7))
        cust_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cust_btn.setStyleSheet(_BTN_STYLE_DIM)
        cust_btn.clicked.connect(self._open_customize)
        lay.addWidget(cust_btn)

        self._brief_btn = QPushButton()
        self._brief_btn.setFixedHeight(26)
        self._brief_btn.setFont(QFont(F_HUD, 7))
        self._brief_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._brief_btn.clicked.connect(self._toggle_brief)
        lay.addWidget(self._brief_btn)

        # ── Wake word ──────────────────────────────────────────────────────────
        self._wake_btn = QPushButton()
        self._wake_btn.setFixedHeight(26)
        self._wake_btn.setFont(QFont(F_HUD, 7))
        self._wake_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wake_btn.clicked.connect(self._toggle_wake_word)
        lay.addWidget(self._wake_btn)

        self._wake_sleep_btn = QPushButton()
        self._wake_sleep_btn.setFixedHeight(26)
        self._wake_sleep_btn.setFont(QFont(F_HUD, 7))
        self._wake_sleep_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wake_sleep_btn.clicked.connect(self._tap_wake_manual)
        lay.addWidget(self._wake_sleep_btn)
        # Neutral placeholder now; the real state (which may load the model to
        # check readiness) is resolved lazily the first time the drawer opens.
        self._wake_btn.setText("🎙  WAKE WORD")
        self._wake_btn.setStyleSheet(_BTN_STYLE_DIM)
        self._wake_sleep_btn.hide()

        audio_btn = QPushButton("🎧  AUDIO DEVICES")
        audio_btn.setFixedHeight(26)
        audio_btn.setFont(QFont(F_HUD, 7))
        audio_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        audio_btn.setStyleSheet(_BTN_STYLE_DIM)
        audio_btn.clicked.connect(self._open_audio_devices)
        lay.addWidget(audio_btn)

        mem_btn = QPushButton("🧠  MEMORY")
        mem_btn.setFixedHeight(26)
        mem_btn.setFont(QFont(F_HUD, 7))
        mem_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        mem_btn.setStyleSheet(_BTN_STYLE_DIM)
        mem_btn.clicked.connect(self._open_memory_panel)
        lay.addWidget(mem_btn)

        plugin_btn = QPushButton("🧩  PLUGINS")
        plugin_btn.setFixedHeight(26)
        plugin_btn.setFont(QFont(F_HUD, 7))
        plugin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        plugin_btn.setStyleSheet(_BTN_STYLE_DIM)
        plugin_btn.clicked.connect(self._open_plugin_manager)
        lay.addWidget(plugin_btn)

        settings_btn = QPushButton("⚙  PLUGIN SETTINGS")
        settings_btn.setFixedHeight(26)
        settings_btn.setFont(QFont(F_HUD, 7))
        settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        settings_btn.setStyleSheet(_BTN_STYLE_DIM)
        settings_btn.clicked.connect(self._open_plugin_settings)
        lay.addWidget(settings_btn)

        w.adjustSize()
        return w

    def _toggle_drawer(self, checked: bool = True):
        self._open_settings_hub()

    def _position_quick_drawer(self):
        if not hasattr(self, '_quick_drawer'):
            return
        _W = 220
        self._quick_drawer.setFixedWidth(_W)
        self._quick_drawer.adjustSize()
        self._quick_drawer.setGeometry(12, 54, _W, self._quick_drawer.sizeHint().height())

    def _build_content_panel(self) -> QWidget:
        """
        Collapsible panel below the HUD — shows search results, news, briefings.
        Hidden by default; appears when show_content() is called.
        """
        w = QWidget()
        w.setObjectName("ContentPanel")
        w.setStyleSheet(f"""
            QWidget#ContentPanel {{
                background: {C.PANEL};
                border-top: 1px solid {C.BORDER_B};
            }}
        """)
        w.hide()

        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 7, 12, 8)
        lay.setSpacing(5)

        # ── header row ───────────────────────────────────────────────────────
        hdr = QHBoxLayout(); hdr.setSpacing(6)

        dot = QLabel("◈")
        dot.setFont(QFont(F_HUD, 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(dot)

        self._content_title_lbl = QLabel("BRIEFING")
        self._content_title_lbl.setFont(QFont(F_HUD, 8, QFont.Weight.Bold))
        self._content_title_lbl.setStyleSheet(
            f"color: {C.PRI}; background: transparent; letter-spacing: 1px;"
        )
        hdr.addWidget(self._content_title_lbl)
        hdr.addStretch()

        self._content_ts_lbl = QLabel("")
        self._content_ts_lbl.setFont(QFont(F_HUD, 7))
        self._content_ts_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        hdr.addWidget(self._content_ts_lbl)

        dismiss = QPushButton("DISMISS  ✕")
        dismiss.setFont(QFont(F_HUD, 7))
        dismiss.setFixedHeight(18)
        dismiss.setCursor(Qt.CursorShape.PointingHandCursor)
        dismiss.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 2px; padding: 0 5px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        dismiss.clicked.connect(w.hide)
        hdr.addWidget(dismiss)
        lay.addLayout(hdr)

        # ── separator ─────────────────────────────────────────────────────────
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER};"); lay.addWidget(sep)

        # ── text display ──────────────────────────────────────────────────────
        self._content_display = QTextEdit()
        self._content_display.setReadOnly(True)
        self._content_display.setFont(QFont(F_HUD, 8))
        self._content_display.setMinimumHeight(60)
        self._content_display.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._content_display.setStyleSheet(f"""
            QTextEdit {{
                background: {C.DARK};
                color: {C.TEXT};
                border: 1px solid {C.BORDER};
                border-radius: 3px;
                padding: 6px 8px;
                selection-background-color: {C.PRI_GHO};
            }}
            QScrollBar:vertical {{
                background: {C.BG}; width: 6px; border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {C.BORDER_B}; border-radius: 3px; min-height: 16px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0; border: none;
            }}
        """)
        lay.addWidget(self._content_display)

        return w

    def _show_content(self, title: str, text: str):
        """Slot — runs on Qt main thread. Updates and shows the content panel."""
        import time as _time
        self._content_title_lbl.setText(title.upper()[:48])
        self._content_ts_lbl.setText(_time.strftime("%H:%M:%S"))
        self._content_display.setPlainText(text)
        self._content_display.moveCursor(
            self._content_display.textCursor().MoveOperation.Start
        )
        first_show = not self._content_panel.isVisible()
        self._content_panel.show()
        if first_show:
            total = self._center_split.height()
            self._center_split.setSizes([max(total - 220, 120), 220])

    def _build_footer(self) -> QWidget:
        w = QWidget()
        w.setFixedHeight(22)
        w.setStyleSheet(f"background: {C.DARK}; border-top: 1px solid {C.BORDER};")
        lay = QHBoxLayout(w); lay.setContentsMargins(14, 0, 14, 0)

        def _fl(txt, color=C.TEXT_MED):
            l = QLabel(txt); l.setFont(hud_font(7, spacing=1.4))
            l.setStyleSheet(f"color: {color}; background: transparent;")
            return l

        lay.addWidget(_fl("[F4] Mute  ·  [F11] Fullscreen"))
        lay.addStretch()
        lay.addWidget(_fl("By FatihMakes", C.PRI_DIM))
        return w

    def _on_file_selected(self, path: str):
        self._current_file = path
        p    = Path(path)
        cat  = _file_category(p)
        icon, _ = _FILE_ICONS.get(cat, _FILE_ICONS["unknown"])
        size = _fmt_size(p.stat().st_size)
        self._file_hint.setText(f"{icon}  {p.name}  ·  {size}  ·  Tell {self._assistant_name} what to do with it")
        self._log.append_log(f"FILE: {p.name} ({size}) loaded")
        if self.on_text_command:
            msg = (
                f"[FILE_UPLOADED] path={path} | name={p.name} | "
                f"type={p.suffix.lstrip('.')} | size={size} | "
                f"Briefly tell the user you can see the file '{p.name}' "
                f"({size}) has been uploaded and ask what they'd like to do with it."
            )
            threading.Thread(target=self.on_text_command, args=(msg,), daemon=True).start()

    def notify_phone_connected(self) -> None:
        if self._remote_overlay and self._remote_overlay.isVisible():
            self._remote_overlay.mark_connected()

    def _open_remote(self):
        if not self.on_remote_clicked:
            self._log.append_log("SYS: Dashboard not running — remote unavailable.")
            return
        result = self.on_remote_clicked()
        if not result:
            self._log.append_log("SYS: Could not generate remote key.")
            return
        url    = result[0]
        key    = result[1]
        auto   = result[2] if len(result) >= 3 else ""
        manual = result[3] if len(result) >= 4 else url
        if self._remote_overlay:
            self._remote_overlay._do_close()
        cw  = self.centralWidget()
        ow, oh = RemoteKeyOverlay._OW, RemoteKeyOverlay._OH
        ov  = RemoteKeyOverlay(url, key, auto_login_url=auto, manual_url=manual,
                               expiry_secs=600, parent=cw)
        ov.set_new_key_callback(self.on_remote_clicked)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.closed.connect(lambda: setattr(self, '_remote_overlay', None))
        ov.show()
        self._remote_overlay = ov
        self._log.append_log(f"SYS: Remote key generated — manual: {manual or url}")

    # ── Auto-start ──────────────────────────────────────────────────────────────

    def _check_autostart(self) -> bool:
        """Returns True if auto-start is currently registered on this OS."""
        try:
            if _OS == "Windows":
                import winreg
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ)
                try:
                    winreg.QueryValueEx(key, "JARVIS_AI")
                    return True
                except FileNotFoundError:
                    return False
                finally:
                    winreg.CloseKey(key)
            elif _OS == "Darwin":
                return (Path.home() / "Library" / "LaunchAgents"
                        / "com.jarvis.assistant.plist").exists()
            else:
                return (Path.home() / ".config" / "autostart" / "jarvis.desktop").exists()
        except Exception:
            return False

    def _toggle_autostart(self):
        currently_on = self._check_autostart()
        try:
            script = str(Path(__file__).resolve().parent / "main.py")
            if _OS == "Windows":
                import winreg
                reg = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_ALL_ACCESS)
                if currently_on:
                    winreg.DeleteValue(reg, "JARVIS_AI")
                else:
                    pythonw = Path(sys.executable).parent / "pythonw.exe"
                    exe = str(pythonw if pythonw.exists() else sys.executable)
                    winreg.SetValueEx(reg, "JARVIS_AI", 0, winreg.REG_SZ,
                                      f'"{exe}" "{script}"')
                winreg.CloseKey(reg)
            elif _OS == "Darwin":
                plist_dir = Path.home() / "Library" / "LaunchAgents"
                plist_dir.mkdir(parents=True, exist_ok=True)
                plist = plist_dir / "com.jarvis.assistant.plist"
                if currently_on:
                    plist.unlink(missing_ok=True)
                else:
                    plist.write_text(
                        '<?xml version="1.0" encoding="UTF-8"?>\n'
                        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                        '<plist version="1.0"><dict>\n'
                        '  <key>Label</key><string>com.jarvis.assistant</string>\n'
                        '  <key>ProgramArguments</key><array>\n'
                        f'    <string>{sys.executable}</string>\n'
                        f'    <string>{script}</string>\n'
                        '  </array>\n'
                        '  <key>RunAtLoad</key><true/>\n'
                        '</dict></plist>\n'
                    )
            else:
                desk_dir = Path.home() / ".config" / "autostart"
                desk_dir.mkdir(parents=True, exist_ok=True)
                desk = desk_dir / "jarvis.desktop"
                if currently_on:
                    desk.unlink(missing_ok=True)
                else:
                    desk.write_text(
                        "[Desktop Entry]\n"
                        f"Name={self._assistant_name}\n"
                        f"Exec={sys.executable} {script}\n"
                        "Type=Application\nTerminal=false\n"
                        "X-GNOME-Autostart-enabled=true\n"
                    )
            enabled = not currently_on
            self._update_autostart_btn(enabled)
            self._log.append_log(
                f"SYS: Auto-start {'enabled' if enabled else 'disabled'}.")
        except Exception as e:
            self._log.append_log(f"ERR: Auto-start failed — {e}")

    def _update_autostart_btn(self, enabled: bool):
        if not hasattr(self, '_autostart_btn'):
            return
        if enabled:
            self._autostart_btn.setText("◉  AUTO-START: ON")
            self._autostart_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 3px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            self._autostart_btn.setText("◉  AUTO-START: OFF")
            self._autostart_btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
            """)

    def _toggle_brief(self):
        from memory.config_manager import get_brief_enabled, save_brief_enabled
        new_val = not get_brief_enabled()
        save_brief_enabled(new_val)
        self._update_brief_btn(new_val)

    # ── Wake word settings ───────────────────────────────────────────────────

    def _wake_state(self) -> dict:
        """Combined state for the two wake-word buttons. Readiness is a cheap,
        deterministic on-disk check now (see core.wake_word.is_ready), so there
        is nothing to cache — the button never flickers to a stale value."""
        if self.wake_get_state:
            try:
                s = self.wake_get_state()
                return {"ready": bool(s.get("ready")),
                        "enabled": bool(s.get("enabled")),
                        "awake": bool(s.get("awake"))}
            except Exception:
                pass
        # Before JarvisLive has wired its callback (drawer built at startup).
        ready, enabled = False, False
        try:
            from core.wake_word import is_ready
            from memory.config_manager import get_wake_word_enabled
            ready, enabled = is_ready(), get_wake_word_enabled()
        except Exception:
            pass
        return {"ready": ready, "enabled": enabled, "awake": True}

    def _refresh_wake_btns(self):
        if not hasattr(self, '_wake_btn'):
            return
        st = self._wake_state()
        _on = f"""
            QPushButton {{ background: #001a08; color: {C.GREEN};
                border: 1px solid {C.GREEN_D}; border-radius: 3px;
                text-align: left; padding: 0 8px; }}
            QPushButton:hover {{ background: #002010; }}"""
        _off = f"""
            QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 3px;
                text-align: left; padding: 0 8px; }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}"""
        self._wake_btn.setEnabled(True)
        if not st["ready"]:
            self._wake_btn.setText("⬇  WAKE WORD: DOWNLOAD")
            self._wake_btn.setStyleSheet(_off)
            self._wake_sleep_btn.hide()
        elif st["enabled"]:
            self._wake_btn.setText("🎙  WAKE WORD: ON")
            self._wake_btn.setStyleSheet(_on)
            self._wake_sleep_btn.show()
            self._wake_sleep_btn.setText("😴  SLEEP NOW" if st["awake"] else "👂  WAKE NOW")
            self._wake_sleep_btn.setStyleSheet(_off)
        else:
            self._wake_btn.setText("🎙  WAKE WORD: OFF")
            self._wake_btn.setStyleSheet(_off)
            self._wake_sleep_btn.hide()

    def _toggle_wake_word(self):
        st = self._wake_state()
        if not st["ready"]:
            # First time: download openwakeword + model in a worker thread.
            self._wake_btn.setText("⬇  DOWNLOADING… (one-time)")
            self._wake_btn.setEnabled(False)
            def _work():
                try:
                    from core.wake_word import install_and_download
                    ok, msg = install_and_download(
                        logger=lambda m: self._log_sig.emit(f"SYS: {m}"))
                except Exception as e:
                    ok, msg = False, str(e)
                if ok and self.on_wake_toggle:
                    try:
                        self.on_wake_toggle(True)   # auto-enable after a successful download
                    except Exception:
                        pass
                self._wake_dl_sig.emit(ok, msg)
            threading.Thread(target=_work, daemon=True).start()
            return
        # Already downloaded → just flip enabled/disabled through JarvisLive.
        if self.on_wake_toggle:
            try:
                self.on_wake_toggle(not st["enabled"])
            except Exception:
                pass
        self._refresh_wake_btns()

    def _on_wake_install_done(self, ok: bool, msg: str):
        self._log_sig.emit(f"SYS: {'Wake word ready.' if ok else 'Wake word setup failed: ' + msg}")
        self._refresh_wake_btns()

    def _tap_wake_manual(self):
        if self.on_wake_manual:
            try:
                self.on_wake_manual()
            except Exception:
                pass
        self._refresh_wake_btns()

    def _update_brief_btn(self, enabled: bool):
        if not hasattr(self, '_brief_btn'):
            return
        if enabled:
            self._brief_btn.setText("☀  MORNING BRIEF: ON")
            self._brief_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 3px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            self._brief_btn.setText("☀  MORNING BRIEF: OFF")
            self._brief_btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
            """)

    # ── Customization ────────────────────────────────────────────────────────────

    def _open_customize(self):
        cfg = _read_full_config()
        if self._customize_overlay:
            self._customize_overlay.hide()
        cw = self.centralWidget()
        ov = CustomizeOverlay(
            cfg.get("assistant_name", "JARVIS") or "JARVIS",
            cfg.get("user_name", ""),
            cfg.get("ui_color", "") or DEFAULT_UI_COLOR,
            cfg.get("voice_name", ""),
            parent=cw,
        )
        ow, oh = CustomizeOverlay._OW, CustomizeOverlay._OH
        oh = min(oh, cw.height() - 16)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.on_preview = self._preview_ui_color
        ov.saved.connect(self._apply_name_update)
        ov.show()
        self._customize_overlay = ov

    def _preview_ui_color(self, hex_color: str):
        """Live preview — paints the whole interface the new colour (does NOT write to config)."""
        old = current_palette()
        if apply_ui_accent(hex_color):
            retheme_all_widgets(old, current_palette())

    def _apply_name_update(self, name: str, user_name: str, ui_color: str = "",
                           voice: str = ""):
        """Update all name/theme-dependent UI elements and persist to config."""
        self._assistant_name = name.strip() or "JARVIS"
        display = self._assistant_name.upper()
        self.setWindowTitle(f"{display} — {APP_VERSION}")
        self._title_lbl.setText(display)
        if display in ("JARVIS", "J.A.R.V.I.S"):
            self._sub_lbl.setText("Just A Rather Very Intelligent System")
        else:
            self._sub_lbl.setText("Personal AI Assistant")
        self._log._ai_name_lc = self._assistant_name.lower()
        self.hud._assistant_name = display

        color_changed = False
        if ui_color:
            old = current_palette()
            if apply_ui_accent(ui_color):
                # Live-paint the whole interface (panels, buttons, borders, HUD)
                retheme_all_widgets(old, current_palette())
                color_changed = old["PRI"] != C.PRI

        # Voice change → persist and, if it actually changed, rebuild the Live
        # session so the new voice takes effect (it's fixed at connect time).
        voice_changed = False
        if voice:
            from memory.config_manager import get_voice, save_voice
            if voice != get_voice():
                save_voice(voice)
                voice_changed = True

        try:
            data = _read_full_config()
            data["assistant_name"] = self._assistant_name
            data["user_name"] = user_name.strip()
            if ui_color:
                data["ui_color"] = ui_color.strip().lower()
            API_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
            self._log.append_log(f"SYS: Identity updated — {display}")
            if color_changed:
                self._log.append_log(f"SYS: UI colour applied — {ui_color}")
            if voice_changed:
                self._log.append_log(f"SYS: Voice set — {voice}")
        except Exception as e:
            self._log.append_log(f"ERR: Config save failed — {e}")

        if voice_changed and self.on_voice_change:
            self.on_voice_change()

    def _centre_overlay(self, ov) -> None:
        """Place a floating overlay in the middle of the HUD and show it."""
        cw = self.centralWidget()
        ov.adjustSize()
        ov.setGeometry(
            max(0, (cw.width()  - ov.width())  // 2),
            max(0, (cw.height() - ov.height()) // 2),
            ov.width(), ov.height(),
        )
        ov.show()
        ov.raise_()

    # ── Audio devices ────────────────────────────────────────────────────────

    def _open_audio_devices(self):
        ov = AudioDeviceOverlay(parent=self.centralWidget())
        ov.picked.connect(self._on_audio_devices_applied)
        self._centre_overlay(ov)
        self._audio_overlay = ov            # keep a reference so it isn't GC'd

    def _on_audio_devices_applied(self):
        self._log.append_log("SYS: Audio devices updated.")
        if self.on_audio_device_change:
            self.on_audio_device_change()

    # ── Memory panel ─────────────────────────────────────────────────────────

    def _open_memory_panel(self):
        ov = MemoryOverlay(parent=self.centralWidget())
        self._centre_overlay(ov)
        self._memory_overlay = ov

    # ── Irreversible-action confirmation ─────────────────────────────────────

    def _show_confirm_banner(self, title: str, detail: str):
        self._hide_confirm_banner()
        ov = ConfirmBanner(title, detail[:300], parent=self.centralWidget())
        ov.answered.connect(self._on_confirm_answered)
        self._centre_overlay(ov)
        self._confirm_overlay = ov
        # The banner lives inside the JARVIS window. When the user is in WhatsApp or a PDF they would never see it.
        if not self.isActiveWindow():
            try:
                from ui_extras import ConfirmCard
                card = ConfirmCard(title, detail)
                card.answered.connect(self._on_confirm_answered)
                card.present()
                self._confirm_card = card
            except Exception as e:
                print(f"[UI] floating confirmation failed: {e}")

    def _hide_confirm_banner(self):
        ov = getattr(self, "_confirm_overlay", None)
        if ov is not None:
            ov.hide()
            ov.deleteLater()
            self._confirm_overlay = None
        card = getattr(self, "_confirm_card", None)
        if card is not None:
            card.hide()
            card.deleteLater()
            self._confirm_card = None

    def _on_confirm_answered(self, accepted: bool):
        # Tear the banner down first: core.confirm.resolve() may be about to
        # shut the machine down, and a live widget mid-callback is not where you
        # want to be when that happens.
        self._hide_confirm_banner()
        try:
            from core.confirm import resolve
            resolve(bool(accepted))
        except Exception as e:
            self._log.append_log(f"ERR: Confirmation failed — {e}")

    def _open_plugin_manager(self):
        plugins = self.get_plugins() if self.get_plugins else []
        cw = self.centralWidget()
        ov = PluginManagerOverlay(plugins, parent=cw)
        ov.adjustSize()
        ov.setGeometry(
            (cw.width()  - ov.width())  // 2,
            (cw.height() - ov.height()) // 2,
            ov.width(), ov.height(),
        )
        ov.show()
        ov.raise_()
        self._plugin_manager_overlay = ov   # keep a reference so it isn't GC'd

    def _open_plugin_settings(self):
        sections = self.get_plugin_settings() if self.get_plugin_settings else []
        cw = self.centralWidget()
        ov = PluginSettingsOverlay(sections, parent=cw)
        ow = PluginSettingsOverlay._OW
        oh = min(560, cw.height() - 16)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.show()
        ov.raise_()
        self._plugin_settings_overlay = ov   # keep a reference so it isn't GC'd

    # ── Clipboard intelligence ───────────────────────────────────────────────────

    def _on_clipboard_changed(self):
        try:
            text = QApplication.clipboard().text().strip()
            if len(text) >= 10:
                self._clipboard_sig.emit(text)
        except Exception:
            pass

    def _show_clipboard_panel(self, text: str):
        self._clipboard_panel.show_clipboard(text)
        self._position_clipboard_panel()

    def _position_clipboard_panel(self):
        cw = self.centralWidget()
        pw = ClipboardPanel._W
        ph = self._clipboard_panel.sizeHint().height() or ClipboardPanel._H
        x = (cw.width() - pw) // 2
        y = cw.height() - ph - 6
        self._clipboard_panel.setGeometry(x, y, pw, ph)
        self._clipboard_panel.raise_()

    def _on_clipboard_action(self, cmd: str):
        if self.on_text_command:
            threading.Thread(target=self.on_text_command, args=(cmd,), daemon=True).start()

    # ────────────────────────────────────────────────────────────────────────────

    def _do_interrupt(self):
        if hasattr(self, "_ultimate"):
            self._ultimate.abort()
        if self.on_interrupt:
            self.on_interrupt()

    def _toggle_mute(self):
        self.set_microphone_muted(not self._muted)

    def set_microphone_muted(self, muted):
        with self._mute_lock:
            if muted == self._muted:
                return
            if not muted:
                try:
                    self._mute_file.unlink(missing_ok=True)
                except OSError:
                    self._log_sig.emit("SYS: Microphone is still muted. The saved mute setting could not be cleared.")
                    return
            self._muted = muted
            if callback := getattr(self, "on_mute_changed", None):
                callback(muted)
            if muted:
                try:
                    self._mute_file.touch()
                except OSError:
                    self._log_sig.emit("SYS: Muted for this session. The mute setting could not be saved for the next launch.")
        self._mute_changed_sig.emit()

    def _render_microphone_state(self):
        self.hud.muted = self._muted
        ultimate = getattr(self, "_ultimate", None)
        if ultimate:
            ultimate.state.muted = self._muted
            if self._muted:
                ultimate.abort()
        self._style_mute_btn()
        if self._muted:
            self._apply_state("MUTED")
            self._log.append_log("SYS: Microphone muted. Press F4 or click the microphone to resume.")
        else:
            self._apply_state("LISTENING")
            self._log.append_log("SYS: Microphone active.")

    def _style_mute_btn(self):
        if self._muted:
            self._mute_btn.setText("🔇  MICROPHONE MUTED")
            self._mute_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #140006; color: {C.MUTED_C};
                    border: 1px solid {C.MUTED_C}; border-radius: 3px;
                }}
            """)
        else:
            self._mute_btn.setText("🎙  MICROPHONE ACTIVE")
            self._mute_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #00140a; color: {C.GREEN};
                    border: 1px solid {C.GREEN}; border-radius: 3px;
                }}
                QPushButton:hover {{ background: #001f10; }}
            """)

    def _send(self):
        txt = self._input.text().strip()
        if not txt: return
        self._input.clear()
        self._log.append_log(f"You: {txt}")
        if self.on_text_command:
            threading.Thread(target=self.on_text_command, args=(txt,), daemon=True).start()

    def _apply_connection(self, state: str):
        self._chat_area.set_connection(state)
        if hasattr(self, "_ultimate"):
            self._ultimate.state.connection = state

    def _apply_state(self, state: str):
        if hasattr(self, "_ultimate"):
            self._ultimate.state.voice = state
        self.hud.state    = state
        self.hud.speaking = (state == "SPEAKING")
        if hasattr(self, '_composer'):
            self._composer.set_voice_state(state, self._muted)

        # Thinking watchdog: prevent UI from getting stuck in THINKING
        if state == "THINKING":
            if not hasattr(self, '_thinking_timer'):
                from PyQt6.QtCore import QTimer
                self._thinking_timer = QTimer(self)
                self._thinking_timer.setSingleShot(True)
                self._thinking_timer.timeout.connect(self._on_thinking_timeout)
            self._thinking_timer.start(5000)
        elif hasattr(self, '_thinking_timer'):
            self._thinking_timer.stop()

    def _on_thinking_timeout(self):
        if self.hud.state == "THINKING" and not self._muted:
            self.hud.state = "LISTENING"
            if hasattr(self, "_ultimate") and self._ultimate.state.voice == "THINKING":
                self._ultimate.state.voice = "LISTENING"
            if hasattr(self, '_composer'):
                self._composer.set_voice_state("LISTENING", False)

    def _router(self):
        if self._evt_router is None:
            from ui_extras import UiEventRouter
            self._evt_router = UiEventRouter(
                self,
                on_followup=lambda t: self.on_followup(t) if self.on_followup else None,
                on_file_action=lambda a, p: threading.Thread(target=self.on_file_action, args=(a, p), daemon=True).start()
                if self.on_file_action else None)
        return self._evt_router

    def _on_ui_event(self, ev: dict):
        if ev.get("kind") == "project_notice":
            self._chat_area.add_message("assistant", ev["text"])
            if ev.get("acknowledged"):
                self._apply_state("IDLE")
            return
        ultimate = getattr(self, "_ultimate", None)
        if ultimate:
            kind = ev.get("type")
            if kind == "ultimate_planning":
                ultimate.state.planning = bool(ev.get("active"))
                return
            if kind == "ultimate_voice_notice":
                ultimate.notify(ev["text"])
                return
            if kind in {"end", "done", "error"}:
                ultimate.state.thinking = False
                from time import monotonic
                if kind == "error":
                    ultimate.state._error_until = monotonic() + 4
            elif kind == "begin":
                ultimate.state.thinking = True
        self._router().handle(ev)

    def closeEvent(self, e):
        if hasattr(self, "_ultimate"):
            self._ultimate.close()
        e.accept()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _on_capture_toggle(self, hide: bool, evt):
        if hasattr(self, "_ultimate"):
            self._ultimate._capture_hidden = hide
            self._ultimate.refresh()
        r = self._router()
        if hide:
            r.hide_popups()
            if self.isVisible() and not self.isMinimized():
                self._cap_was_max = self.isMaximized()
                self.showMinimized()
        else:
            if self.isMinimized():
                self.showMaximized() if self._cap_was_max else self.showNormal()
            r.restore_popups()
        QTimer.singleShot(200, evt.set)

    def _check_config(self) -> bool:
        """The key screen is shown ONCE: until keys_setup_done is saved, then never again."""
        if not API_FILE.exists():
            return False
        try:
            d = json.loads(API_FILE.read_text(encoding="utf-8"))
            return bool(d.get("gemini_api_key")) and bool(d.get("os_system")) and bool(d.get("keys_setup_done"))
        except Exception:
            return False

    def _show_setup(self):
        if self._overlay is not None and self._overlay.isVisible():
            self._overlay.raise_()
            return
        ov = SetupOverlay(self.centralWidget())
        cw = self.centralWidget()
        ow = 480
        oh = max(300, min(590, cw.height() - 16))
        ov.setGeometry((cw.width() - ow) // 2, max(4, (cw.height() - oh) // 2), ow, oh)
        ov.done.connect(self._on_setup_done)
        ov.show()
        ov.raise_()
        self._overlay = ov

    def _on_setup_done(self, data):
        """MERGE the keys into the config (the old code rewrote the whole file with just the key + OS,
        wiping the voice, name, colours and plugin settings)."""
        from memory import config_manager as cm
        data = data if isinstance(data, dict) else {"gemini": str(data or "")}
        cm.save_provider_keys(gemini=data.get("gemini"), deepseek=data.get("deepseek"), openai=data.get("openai"),
                              anthropic=data.get("anthropic"))
        os_name = data.get("os") or "windows"
        cm.save_pref("os_system", os_name)
        cm.mark_keys_setup_done()
        try:
            from core import llm_router
            llm_router.reset_health()
        except Exception:
            pass
        self._ready = True
        if self._overlay:
            self._overlay.hide()
            self._overlay = None
        self._apply_state("LISTENING")
        self._assistant_name = _read_full_config().get("assistant_name", "JARVIS") or "JARVIS"
        have = ", ".join(f"{n} {'✓' if cm.get_api_key(k) else '✗'}" for k, n in (("gemini", "Gemini"), ("deepseek", "DeepSeek"), ("openai", "OpenAI")))
        self._log.append_log(f"SYS: Initialised. OS={os_name.upper()}. Keys: {have}. {self._assistant_name} online.")
        self._check_saved_keys([p for p in ("openai", "gemini", "deepseek", "anthropic") if str(data.get(p) or "").strip()])

    def _check_saved_keys(self, providers: list) -> None:
        """Saving a key used to say nothing, so a wrong key looked like a save that did not work. Check each key the user
        just entered (shape, then one real call) and say plainly whether it works. Keys are never shown or logged."""
        if not providers:
            return
        self._log.append_log("SYS: Checking the saved key(s)…")

        def work():
            from memory import config_manager as cm
            from core import llm_router
            for p in providers:
                try:
                    ok, text = llm_router.verify_saved_key(p, cm.get_api_key(p))
                except Exception as e:
                    ok, text = False, f"{p} key could not be checked: {type(e).__name__}"
                self._key_check_sig.emit(text, ok)
        threading.Thread(target=work, daemon=True, name="key-check").start()

    def _on_key_checked(self, text: str, ok: bool) -> None:
        self._log.append_log(f"SYS: {'✓' if ok else '✗'} {text}")
        if not ok:
            try:                               # not modal: a warning must never freeze the window (or a headless test) waiting for OK
                box = QMessageBox(QMessageBox.Icon.Warning, "API key not accepted", text + "\n\nThe key was saved, but JARVIS cannot "
                                  "use it. Paste the full secret key (OpenAI: platform.openai.com/api-keys → Create new secret key).",
                                  QMessageBox.StandardButton.Ok, self)
                box.setModal(False)
                box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
                box.show()
            except Exception:
                pass

class _RootShim:
    def __init__(self, app: QApplication):
        self._app = app
    def mainloop(self):
        self._app.exec()
    def protocol(self, *_):
        pass


class JarvisUI:
    def __init__(self, face_path_or_win, size=None):
        if isinstance(face_path_or_win, MainWindow):
            self._win = face_path_or_win
            self._app = QApplication.instance()
            self.root = _RootShim(self._app)
        else:
            self._app = QApplication.instance() or QApplication(sys.argv)
            self._app.setStyle("Fusion")
            # Only closing the main window ends JARVIS. Hiding it or a popup for a moment must never end the app.
            self._app.setQuitOnLastWindowClosed(False)
            self._win = MainWindow(face_path_or_win)
            self.root = _RootShim(self._app)
            self._win.show()

    @property
    def muted(self) -> bool:
        return self._win._muted

    @muted.setter
    def muted(self, v: bool):
        self._win.set_microphone_muted(v)

    @property
    def on_mute_changed(self):
        return getattr(self._win, "on_mute_changed", None)

    @on_mute_changed.setter
    def on_mute_changed(self, callback):
        self._win.on_mute_changed = callback

    @property
    def current_file(self) -> str | None:
        return self._win._drop_zone.current_file()

    @property
    def on_text_command(self):
        return self._win.on_text_command

    @on_text_command.setter
    def on_text_command(self, cb):
        self._win.on_text_command = cb

    @property
    def on_remote_clicked(self):
        return self._win.on_remote_clicked

    @on_remote_clicked.setter
    def on_remote_clicked(self, cb):
        self._win.on_remote_clicked = cb

    @property
    def on_interrupt(self):
        return self._win.on_interrupt

    @on_interrupt.setter
    def on_interrupt(self, cb):
        self._win.on_interrupt = cb

    @property
    def on_voice_change(self):
        return self._win.on_voice_change

    @on_voice_change.setter
    def on_voice_change(self, cb):
        self._win.on_voice_change = cb

    @property
    def on_audio_device_change(self):
        return self._win.on_audio_device_change

    @on_audio_device_change.setter
    def on_audio_device_change(self, cb):
        self._win.on_audio_device_change = cb

    def show_confirm(self, title: str, detail: str) -> None:
        """Thread-safe: raise the irreversible-action gate. Called from action
        handlers running in executor threads, so it goes through a signal."""
        d = str(detail)
        shown = d if len(d) <= 1500 else f"{d[:1500]}… ({len(d) - 1500} more characters)"
        self._win._confirm_sig.emit(str(title)[:120], shown)

    def hide_confirm(self) -> None:
        """Thread-safe: take the gate down."""
        self._win._confirm_hide_sig.emit()

    @property
    def get_plugins(self):
        return self._win.get_plugins

    @get_plugins.setter
    def get_plugins(self, cb):
        self._win.get_plugins = cb

    @property
    def get_plugin_settings(self):
        return self._win.get_plugin_settings

    @get_plugin_settings.setter
    def get_plugin_settings(self, cb):
        self._win.get_plugin_settings = cb

    @property
    def on_wake_toggle(self):
        return self._win.on_wake_toggle

    @on_wake_toggle.setter
    def on_wake_toggle(self, cb):
        self._win.on_wake_toggle = cb

    @property
    def on_wake_manual(self):
        return self._win.on_wake_manual

    @on_wake_manual.setter
    def on_wake_manual(self, cb):
        self._win.on_wake_manual = cb

    @property
    def wake_get_state(self):
        return self._win.wake_get_state

    @wake_get_state.setter
    def wake_get_state(self, cb):
        self._win.wake_get_state = cb

    def set_audio_level(self, level: float, output: bool = False) -> None:
        """Thread-safe: feed a 0.0–1.0 live audio level to the HUD waveform.
        Called from the audio threads; a plain float store is atomic under the
        GIL, so no signal/lock is needed for this cosmetic value."""
        try:
            ultimate = getattr(self._win, "_ultimate", None)
            if ultimate:
                ultimate.state.audio(level, output=output)
            self._win.hud.set_audio_level(level)
            if hasattr(self._win, '_composer'):
                self._win._composer.set_audio_level(level)
        except Exception:
            pass

    def notify_phone_connected(self) -> None:
        self._win._phone_sig.emit()              # widgets may only be touched on the Qt thread

    def set_state(self, state: str):
        self._win._state_sig.emit(state)

    def set_connection_status(self, state: str):
        """'connected' | 'connecting' | 'reconnecting' | 'offline' — safe to call from any thread."""
        self._win._conn_sig.emit(state)

    def write_log(self, text: str):
        self._win._log_sig.emit(text)

    # ── new: popups, streaming, emotion (safe from any thread) ──────────────
    def ui_event(self, ev: dict):
        try:
            self._win._ui_evt_sig.emit(dict(ev))
        except Exception:
            pass

    def set_emotion(self, name: str, level: float = 0.6):
        self.ui_event({"type": "emotion", "name": name, "level": level})

    def hide_for_capture(self):
        """Minimise JARVIS (and its popups) so a screenshot shows the user's own window. Blocks briefly."""
        ev = threading.Event()
        self._win._capture_sig.emit(True, ev)
        ev.wait(2.5)

    def restore_after_capture(self):
        self._win._capture_sig.emit(False, threading.Event())

    @property
    def on_followup(self):
        return self._win.on_followup

    @on_followup.setter
    def on_followup(self, fn):
        self._win.on_followup = fn

    @property
    def on_file_action(self):
        return self._win.on_file_action

    @on_file_action.setter
    def on_file_action(self, fn):
        self._win.on_file_action = fn

    def set_transcript(self, text: str):
        """Thread-safe: stream live speech-to-text transcript into composer."""
        self._win._transcript_sig.emit(text)

    def wait_for_api_key(self):
        while not self._win._ready:
            time.sleep(0.1)

    def show_content(self, title: str, text: str):
        """Thread-safe: display content in the panel below the HUD."""
        self._win._content_sig.emit(title[:48], text[:4000])

    def prompt_reconfig(self):
        """Thread-safe: show the API key setup overlay (e.g. after an auth error)."""
        self._win._ready = False
        self._win._reconfig_sig.emit()

    def show_camera_frame(self, img_bytes: bytes):
        """Thread-safe: show a webcam frame in the small overlay (screen captures)."""
        self._win._camera_sig.emit(img_bytes)

    def start_camera_stream(self) -> None:
        """Thread-safe: start live camera feed in the full HUD area."""
        self._win.start_camera_stream()

    def stop_camera_stream(self) -> None:
        """Thread-safe: stop the live camera feed."""
        self._win.stop_camera_stream()

    @property
    def assistant_name(self) -> str:
        return self._win._assistant_name

    def start_speaking(self):
        self.set_state("SPEAKING")

    def stop_speaking(self):
        if not self.muted:
            self.set_state("LISTENING")
