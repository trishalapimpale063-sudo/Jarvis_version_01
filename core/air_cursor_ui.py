"""
core/air_cursor_ui.py — Air Cursor's parts of the JARVIS window.

    AirCursorPage        Settings → Air Cursor: start/stop, preview-only, camera, live preview, sliders, gesture choices
    AirCursorIndicator   a small pill at the top of the screen while Air Cursor runs (camera on, hand, gesture, FPS);
                         it never takes clicks and hides itself when Air Cursor stops
    CalibrationOverlay   the full-screen calibration: two corner targets and a pinch, with the hand preview

The service calls back from its worker thread; everything here reaches Qt through signals only.
"""
from __future__ import annotations

import threading
import time
from typing import Optional

from PyQt6.QtCore import QObject, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
                             QScrollArea, QSlider, QVBoxLayout, QWidget)

def _theme() -> dict:
    """Colours from the main window's palette (ui.C) when it is loaded, so this page
    follows the user's accent; otherwise the same defaults ui.py ships with.
    sys.modules is checked instead of importing ui, which would start its
    telemetry thread just to read a few colour strings."""
    import sys as _sys
    c = getattr(_sys.modules.get("ui"), "C", None)
    g = (lambda n, d: getattr(c, n, d)) if c is not None else (lambda n, d: d)
    return {"PRI": g("PRI", "#36d0f5"), "TEXT": g("TEXT", "#d3ecf5"), "DIM": g("TEXT_DIM", "#5f8193"),
            "BORDER": g("BORDER_B", "#1d4a63"), "AMBER": g("ACC", "#ffa94d"), "RED": g("RED", "#ff5a6e"),
            "GREEN": g("GREEN", "#4fe3a6"), "BG": g("PANEL", "#060d14")}


_T = _theme()
PRI, TEXT, DIM, BORDER, AMBER, RED, GREEN, BG = (_T[k] for k in ("PRI", "TEXT", "DIM", "BORDER", "AMBER", "RED", "GREEN", "BG"))


def _btn(text: str, primary: bool = False) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setFixedHeight(30)
    b.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold if primary else QFont.Weight.Normal))
    b.setStyleSheet(f"""
        QPushButton {{ background: {'rgba(54,208,245,0.14)' if primary else 'transparent'}; color: {PRI if primary else TEXT};
            border: 1px solid {PRI if primary else BORDER}; border-radius: 5px; padding: 0 12px; }}
        QPushButton:hover {{ background: rgba(54,208,245,0.22); color: white; }}
        QPushButton:disabled {{ color: {DIM}; border-color: {BORDER}; }}""")
    return b


def _lbl(text: str, size: int = 9, color: str = TEXT, bold: bool = False) -> QLabel:
    l = QLabel(text)
    l.setFont(QFont("Segoe UI", size, QFont.Weight.Bold if bold else QFont.Weight.Normal))
    l.setStyleSheet(f"color: {color}; background: transparent; border: none;")
    l.setWordWrap(True)
    return l


def _to_pixmap(img) -> QPixmap:
    import cv2
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    h, w = rgb.shape[:2]
    return QPixmap.fromImage(QImage(rgb.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy())


class _Bridge(QObject):
    status_sig = pyqtSignal(dict)
    frame_sig = pyqtSignal(object)
    calibrate_sig = pyqtSignal()


# ═════════════════════════════════════════════════════════════════════════════
#  Settings page
# ═════════════════════════════════════════════════════════════════════════════
class AirCursorPage(QWidget):
    def __init__(self, svc, parent=None):
        super().__init__(parent)
        self.svc = svc
        self._bridge = _Bridge()
        self._bridge.status_sig.connect(self._on_status)
        self._bridge.frame_sig.connect(self._on_frame)
        self._unframe = None
        self._alive = True
        unstatus = svc.on_status(self._status_from_worker)
        self.destroyed.connect(lambda *_: unstatus())        # the settings page is rebuilt each time its tab opens
        self._unstatus = unstatus
        self._build()
        self._on_status(svc.status())

    # thread-safe entry points from the worker
    def _status_from_worker(self, st: dict) -> None:
        if self._alive:
            try:
                self._bridge.status_sig.emit(st)
            except RuntimeError:
                self._alive = False

    def _frame_from_worker(self, img) -> None:
        if self._alive:
            try:
                self._bridge.frame_sig.emit(img)
            except RuntimeError:
                self._alive = False

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        sa.setStyleSheet("QScrollArea { background: transparent; border: none; }"
                         "QScrollBar:vertical { background: transparent; width: 6px; }"
                         "QScrollBar::handle:vertical { background: rgba(54,208,245,0.35); border-radius: 3px; min-height: 24px; }")
        body = QWidget()
        body.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(4, 0, 8, 8)
        lay.setSpacing(8)
        sa.setWidget(body)
        outer.addWidget(sa)

        lay.addWidget(_lbl("🖐  AIR CURSOR", 11, PRI, True))
        lay.addWidget(_lbl("Move and click the mouse with your hand in front of the webcam. Off whenever JARVIS starts; "
                           "everything is processed on this PC and no camera picture is saved or sent anywhere.", 8, DIM))

        self._status = _lbl("", 9, TEXT)
        self._status.setStyleSheet(f"color: {TEXT}; background: rgba(54,208,245,0.06); border: 1px solid {BORDER}; "
                                   "border-radius: 5px; padding: 6px;")
        lay.addWidget(self._status)

        row = QHBoxLayout()
        self._start_btn = _btn("START AIR CURSOR", primary=True)
        self._start_btn.clicked.connect(self._toggle)
        self._pause_btn = _btn("Pause")
        self._pause_btn.clicked.connect(self._pause)
        self._cal_btn = _btn("Calibrate…")
        self._cal_btn.clicked.connect(self._calibrate)
        row.addWidget(self._start_btn, 2)
        row.addWidget(self._pause_btn, 1)
        row.addWidget(self._cal_btn, 1)
        lay.addLayout(row)

        row2 = QHBoxLayout()
        self._allow_box = QCheckBox("Allow Air Cursor")
        self._allow_box.setChecked(bool(self.svc.settings.get("allowed", True)))
        self._allow_box.toggled.connect(self._allow)
        self._preview_box = QCheckBox("Preview only (track, don't move the mouse)")
        for b in (self._allow_box, self._preview_box):
            b.setStyleSheet(f"color: {TEXT}; background: transparent;")
            b.setFont(QFont("Segoe UI", 9))
        self._palm_box = QCheckBox("Open palm pauses")
        self._palm_box.setChecked(bool(self.svc.settings.get("palm_pause", False)))
        self._palm_box.toggled.connect(lambda on: self.svc.update_settings(palm_pause=bool(on)))
        self._palm_box.setStyleSheet(f"color: {TEXT}; background: transparent;")
        self._palm_box.setFont(QFont("Segoe UI", 9))
        row2.addWidget(self._allow_box)
        row2.addWidget(self._preview_box)
        row2.addWidget(self._palm_box)
        row2.addStretch()
        lay.addLayout(row2)

        cam = QHBoxLayout()
        cam.addWidget(_lbl("Webcam", 9, DIM))
        self._cam_combo = QComboBox()
        from core.camera_manager import configured_index
        cur = configured_index()
        for i in range(4):
            self._cam_combo.addItem(f"Camera {i}", i)
        self._cam_combo.setCurrentIndex(min(3, max(0, cur)))
        self._cam_combo.currentIndexChanged.connect(self._camera_changed)
        self._cam_combo.setStyleSheet(f"color: {TEXT}; background: {BG}; border: 1px solid {BORDER}; padding: 3px;")
        cam.addWidget(self._cam_combo)
        self._detect_btn = _btn("Find cameras")
        self._detect_btn.clicked.connect(self._detect)
        cam.addWidget(self._detect_btn)
        cam.addStretch()
        lay.addLayout(cam)

        self._preview = QLabel("Preview appears here while Air Cursor runs.")
        self._preview.setFixedSize(320, 240)
        self._preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview.setStyleSheet(f"color: {DIM}; background: #03070b; border: 1px solid {BORDER}; border-radius: 4px;")
        lay.addWidget(self._preview, alignment=Qt.AlignmentFlag.AlignHCenter)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        s = self.svc.settings
        self._sens = self._slider(grid, 0, "Sensitivity", 50, 200, int(s["sensitivity"] * 100), "sensitivity", 100)
        self._smooth = self._slider(grid, 1, "Smoothing", 0, 100, int(s["smoothing"] * 100), "smoothing", 100)
        self._speed = self._slider(grid, 2, "Cursor speed (acceleration)", 50, 200, int(s["speed"] * 100), "speed", 100)
        self._pinch = self._slider(grid, 3, "Pinch threshold", 8, 40, int(s["pinch_on"] * 100), "pinch_on", 100)
        self._dbl = self._slider(grid, 4, "Double-click time (s)", 25, 80, int(s["double_window"] * 100), "double_window", 100)
        self._hold = self._slider(grid, 5, "Drag without moving after (s)", 40, 200, int(s["click_max"] * 100), "click_max", 100)
        self._scroll = self._slider(grid, 6, "Scroll speed (notches/s)", 200, 2500, int(s["scroll_gain"] * 100), "scroll_gain", 100)
        lay.addLayout(grid)

        combos = QGridLayout()
        combos.addWidget(_lbl("Monitor", 9, DIM), 3, 0)
        self._monitor = QComboBox()
        self._monitor.addItem("Primary display", "")
        from core.cursor_controller import monitors
        for name, (left, top, right, bottom) in monitors().items():
            self._monitor.addItem(f"{name.split(chr(92))[-1]} · {right-left} × {bottom-top}", name)
        self._monitor.setCurrentIndex(max(0,self._monitor.findData(s.get("monitor",""))))
        self._monitor.currentIndexChanged.connect(lambda _: self.svc.update_settings(monitor=self._monitor.currentData()))
        combos.addWidget(self._monitor,3,1)
        combos.addWidget(_lbl("Pointer", 9, DIM), 2, 0)
        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Finger: move just your index finger, the hand can rest", ("relative", "finger"))
        self._mode_combo.addItem("Hand (touchpad style): moves by how your whole hand moves", ("relative", "hand"))
        self._mode_combo.addItem("Direct: goes where you point inside the calibrated box", ("absolute", s["steer"]))
        self._mode_combo.setCurrentIndex(2 if s["pointer_mode"] == "absolute" else 0 if s["steer"] == "finger" else 1)
        self._mode_combo.currentIndexChanged.connect(self._pointer_changed)
        combos.addWidget(self._mode_combo, 2, 1)
        self._mode_combo.setStyleSheet(f"color: {TEXT}; background: {BG}; border: 1px solid {BORDER}; padding: 3px;")
        combos.addWidget(_lbl("Right click", 9, DIM), 0, 0)
        self._right_combo = QComboBox()
        self._right_combo.addItem("Thumb + middle finger pinch", "thumb_middle")
        self._right_combo.addItem("Thumb + ring finger pinch (not with the V scroll if your thumb rests on the ring finger)", "thumb_ring")
        self._right_combo.setCurrentIndex(0 if s["right_gesture"] == "thumb_middle" else 1)
        self._right_combo.currentIndexChanged.connect(lambda _i: self.svc.update_settings(right_gesture=self._right_combo.currentData()))
        combos.addWidget(self._right_combo, 0, 1)
        combos.addWidget(_lbl("Hand", 9, DIM), 1, 0)
        self._hand_combo = QComboBox()
        for label, val in (("Either hand", "any"), ("Right hand", "right"), ("Left hand", "left")):
            self._hand_combo.addItem(label, val)
        self._hand_combo.setCurrentIndex(["any", "right", "left"].index(s["active_hand"]))
        self._hand_combo.currentIndexChanged.connect(lambda _i: self.svc.update_settings(active_hand=self._hand_combo.currentData()))
        combos.addWidget(self._hand_combo, 1, 1)
        for cbx in (self._right_combo, self._hand_combo):
            cbx.setStyleSheet(f"color: {TEXT}; background: {BG}; border: 1px solid {BORDER}; padding: 3px;")
        lay.addLayout(combos)
        easy = QCheckBox("Easy mode · one hand")
        easy.setChecked(s.get("easy", False))
        easy.toggled.connect(lambda value: self.svc.update_settings(easy=value))
        lay.addWidget(easy)
        lay.addWidget(_lbl("Point to move. Pinch and release to click. Hold two fingers up and move vertically "
                           "to scroll. Open your palm to reposition. Ctrl+Alt+X stops Air Cursor.", 8, TEXT))
        reverse = QCheckBox("Reverse one-hand scrolling")
        reverse.setChecked(s.get("reverse_scroll", False))
        reverse.toggled.connect(lambda value: self.svc.update_settings(reverse_scroll=value))
        lay.addWidget(reverse)
        defaults = _btn("Restore pointer and gesture defaults")
        def restore():
            from core.air_cursor import DEFAULTS
            self._mode_combo.setCurrentIndex(0)
            self._hand_combo.setCurrentIndex(0)
            self._right_combo.setCurrentIndex(0)
            self._monitor.setCurrentIndex(0)
            easy.setChecked(DEFAULTS["easy"])
            reverse.setChecked(False)
            self._palm_box.setChecked(False)
            for slider, key in ((self._sens,"sensitivity"),(self._smooth,"smoothing"),(self._speed,"speed"),
                                (self._pinch,"pinch_on"),(self._dbl,"double_window"),(self._hold,"click_max"),(self._scroll,"scroll_gain")):
                slider.setValue(round(DEFAULTS[key]*100))
            self.svc.update_settings(**{k:v for k,v in DEFAULTS.items() if k!="allowed"})
        defaults.clicked.connect(restore)
        lay.addWidget(defaults)

        lay.addWidget(_lbl(
            "<b>Advanced mode gestures</b><br>☝ Index finger out: move the pointer. With <i>Finger</i> steering just move the finger "
            "(rest your hand or elbow); with <i>Hand</i> move the hand. Slow = fine control, quick = far. Hold still and "
            "it locks in place. Reached the edge of the screen? The pointer waits there; carry on.<br>✊ Hand steering: "
            "make a fist to move your hand back without moving the pointer (like lifting a mouse)"
            "<br>🤏 Thumb + index pinch: click · two pinches: double click (the pointer goes back to where it was before "
            "your finger bent toward the thumb, so clicks land where you pointed)"
            "<br>🤏 Pinch, then move: drag and drop<br>🖖 Keep pointing, bend the middle finger down to the thumb, let go: right click (index and middle both straight = the V for scrolling)"
            "<br>✌ Make a V, then hold your hand a little higher to scroll up, lower to scroll down; further = faster; "
            "back to where you started = stop<br>✋ Open hand: steers like pointing. (\"Open palm pauses\" makes it pause instead.)"
            "<br>🪟 <b>Window mode:</b> index and middle up, thumb on the tip of your ring or little finger (your V), and "
            "hold the hand <i>completely still</i> for 2 seconds until the preview says WINDOW MODE. Still touching, move "
            "your hand up = maximize / restore, or down = minimize, and stay there half a second before letting go; "
            "right / left = switch windows (one window per step, like Alt+Tab), let go to switch. Let go without moving "
            "to cancel. Raising or lowering the V right away scrolls as always."
            "<br><br><b>Stop at once:</b> Ctrl+Alt+X, the Stop button, say \"stop Air Cursor\", or push the real mouse into a "
            "screen corner.", 8, TEXT))
        lay.addStretch()

    def _pointer_changed(self, _i: int) -> None:
        mode, steer = self._mode_combo.currentData()
        self.svc.update_settings(pointer_mode=mode, steer=steer)

    def _slider(self, grid, row, label, lo, hi, val, key, div) -> QSlider:
        grid.addWidget(_lbl(label, 9, DIM), row, 0)
        sl = QSlider(Qt.Orientation.Horizontal)
        sl.setRange(lo, hi)
        sl.setValue(max(lo, min(hi, val)))
        value = _lbl(f"{sl.value() / div:.2f}", 9, PRI)
        value.setFixedWidth(40)

        def changed(v, key=key, value=value):
            value.setText(f"{v / div:.2f}")
            changes = {key: v / div}
            if key == "pinch_on":
                changes["pinch_off"] = v / div + 0.06            # as the defaults 0.23 / 0.29 (0.17 left pinches never let go)
            self.svc.update_settings(**changes)
        sl.valueChanged.connect(changed)
        sl.setStyleSheet(f"QSlider::groove:horizontal {{ height: 4px; background: {BORDER}; border-radius: 2px; }}"
                         f"QSlider::handle:horizontal {{ width: 12px; margin: -5px 0; background: {PRI}; border-radius: 6px; }}")
        grid.addWidget(sl, row, 1)
        grid.addWidget(value, row, 2)
        return sl

    # ── actions ──────────────────────────────────────────────────────────────
    def _toggle(self) -> None:
        if self.svc.running:
            threading.Thread(target=self.svc.stop, daemon=True).start()
            self._start_btn.setEnabled(False)
            QTimer.singleShot(400, lambda: self._start_btn.setEnabled(True))
        else:
            msg = self.svc.start(preview=self._preview_box.isChecked())
            if not self.svc.running:
                self._status.setText(msg)

    def _pause(self) -> None:
        self.svc.resume() if self.svc.engine.paused else self.svc.pause()

    def _allow(self, on: bool) -> None:
        self.svc.update_settings(allowed=bool(on))
        if not on and self.svc.running:
            threading.Thread(target=self.svc.stop, daemon=True).start()

    def _calibrate(self) -> None:
        fn = self.svc.ui_hooks.get("calibrate")
        if fn:
            fn()
        else:
            open_calibration(self.svc)

    def _camera_changed(self, _i: int) -> None:
        idx = int(self._cam_combo.currentData())
        try:
            from memory.config_manager import save_pref
            save_pref("camera_index", idx)
        except Exception:
            pass
        if self.svc.running:                    # move the running stream to the new camera
            preview = self.svc.preview
            threading.Thread(target=lambda: (self.svc.stop(), self.svc.start(preview=preview)), daemon=True).start()

    def _detect(self) -> None:
        self._detect_btn.setEnabled(False)
        self._detect_btn.setText("Looking…")

        def work():
            from core.camera_manager import list_cameras
            try:
                found = list_cameras()
            except Exception:
                found = []
            self._bridge.status_sig.emit({"_cameras": found})
        threading.Thread(target=work, daemon=True).start()

    # ── updates ──────────────────────────────────────────────────────────────
    def _on_status(self, st: dict) -> None:
        if "_cameras" in st:
            found = st["_cameras"]
            self._detect_btn.setEnabled(True)
            self._detect_btn.setText("Find cameras")
            for i in range(self._cam_combo.count()):
                n = self._cam_combo.itemData(i)
                self._cam_combo.setItemText(i, f"Camera {n}" + ("  ✓" if n in found else "  (not found)"))
            return
        run = st.get("running")
        self._start_btn.setText("STOP AIR CURSOR" if run else "START AIR CURSOR")
        self._pause_btn.setEnabled(bool(run))
        self._pause_btn.setText("Resume" if st.get("paused") else "Pause")
        if run:
            bits = ["<b style='color:%s'>%s</b>" % (GREEN, "AIR CURSOR ACTIVE" if not st.get("preview") else "PREVIEW (NO MOUSE)")]
            cam = st.get("camera", "off")
            bits.append("CAMERA CONNECTED" if cam == "running" else f"CAMERA {cam.upper()}")
            bits.append("PAUSED" if st.get("paused") else ("HAND DETECTED" if st.get("hand") else "<span style='color:%s'>TRACKING LOST</span>" % AMBER))
            bits.append(f"GESTURE {str(st.get('gesture', 'none')).upper()}")
            bits.append(f"MODE {str(st.get('mode', 'idle')).upper()}")
            bits.append(f"{st.get('fps', 0):.0f} FPS · {st.get('latency_ms', 0):.0f} ms")
            bits.append("CALIBRATED" if st.get("calibrated") else "<span style='color:%s'>NOT CALIBRATED</span>" % AMBER)
            if st.get("camera_error"):
                bits.append(f"<span style='color:{AMBER}'>{st['camera_error']}</span>")
            self._status.setText("  ·  ".join(bits))
            if self._unframe is None and self.isVisible():
                self._unframe = self.svc.on_frame(self._frame_from_worker)
        else:
            err = st.get("error") or ""
            self._status.setText("Air Cursor is off." + (f"  <span style='color:{AMBER}'>{err}</span>" if err else "")
                                 + ("  Calibrated." if st.get("calibrated") else "  Not calibrated yet: press Calibrate."))
            self._preview.setText("Preview appears here while Air Cursor runs.")
            self._preview.setPixmap(QPixmap())

    def _on_frame(self, img) -> None:
        if self.isVisible():
            self._preview.setPixmap(_to_pixmap(img).scaled(320, 240, Qt.AspectRatioMode.KeepAspectRatio,
                                                           Qt.TransformationMode.SmoothTransformation))

    def showEvent(self, e):
        super().showEvent(e)
        if self.svc.running and self._unframe is None:
            self._unframe = self.svc.on_frame(self._frame_from_worker)

    def hideEvent(self, e):                       # no preview work at all while the page is not shown
        super().hideEvent(e)
        if self._unframe is not None:
            self._unframe()
            self._unframe = None

    def closeEvent(self, e):
        self._alive = False
        self._unstatus()
        if self._unframe is not None:
            self._unframe()
            self._unframe = None
        super().closeEvent(e)


# ═════════════════════════════════════════════════════════════════════════════
#  Status pill
# ═════════════════════════════════════════════════════════════════════════════
class AirCursorIndicator(QLabel):
    """Small, always on top, ignores the mouse. The visible sign that the camera is on."""

    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
                            | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFont(QFont("Consolas", 9, QFont.Weight.Bold))
        self.setStyleSheet(f"color: {PRI}; background: rgba(6,13,20,215); border: 1px solid {PRI}; border-radius: 11px; padding: 3px 12px;")
        self.hide()

    def show_status(self, st: dict) -> None:
        if not st.get("running"):
            self.hide()
            return
        if st.get("paused"):
            hand = "PAUSED"
        elif st.get("hand"):
            hand = "HAND DETECTED"
        else:
            hand = "TRACKING LOST"
        head = "◉ AIR CURSOR ACTIVE" if not st.get("preview") else "◉ AIR CURSOR PREVIEW"
        cam = "CAMERA CONNECTED" if st.get("camera") == "running" else f"CAMERA {str(st.get('camera', 'off')).upper()}"
        act = st.get("last_action") or str(st.get("mode", "idle")).upper()
        text = f"{head}  ·  {cam}  ·  {hand}  ·  {str(act).upper()}  ·  {st.get('fps', 0):.0f} FPS"
        self.setText(text)
        color = PRI if st.get("hand") and not st.get("paused") else AMBER
        self.setStyleSheet(f"color: {color}; background: rgba(6,13,20,215); border: 1px solid {color}; border-radius: 11px; padding: 3px 12px;")
        self.adjustSize()
        scr = QGuiApplication.primaryScreen()
        if scr is not None:
            g = scr.availableGeometry()
            self.move(g.x() + (g.width() - self.width()) // 2, g.y() + 6)
        if not self.isVisible():
            self.show()


# ═════════════════════════════════════════════════════════════════════════════
#  Calibration
# ═════════════════════════════════════════════════════════════════════════════
class CalibrationOverlay(QWidget):
    def __init__(self, svc):
        super().__init__()
        from core.hand_calibration import Calibration
        self.svc = svc
        self.cal = Calibration()
        self._bridge = _Bridge()
        self._bridge.frame_sig.connect(self._on_frame)
        self._pix: Optional[QPixmap] = None
        self._was_running, self._was_preview = svc.running, svc.preview
        self._unhand = self._unframe = None
        self._done_at = 0.0
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        monitor = svc.settings.get("monitor","").split(chr(92))[-1]
        scr = next((s for s in QGuiApplication.screens() if monitor and s.name().split(chr(92))[-1]==monitor),
                   QGuiApplication.primaryScreen())
        if scr:
            self.setScreen(scr)
        self.setGeometry(scr.geometry() if scr else QRect(0, 0, 1366, 768))
        self._cancel = _btn("Cancel (Esc)")
        self._cancel.setParent(self)
        self._cancel.clicked.connect(self.close)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)

    def begin(self) -> str:
        msg = self.svc.start(preview=True)          # the mouse is never moved while calibrating
        if not self.svc.running:
            return msg
        self._unhand = self.svc.on_hand(lambda hand, _info: self.cal.feed(hand, time.monotonic()))
        self._unframe = self.svc.on_frame(lambda img: self._bridge.frame_sig.emit(img))
        self.showFullScreen()
        self.activateWindow()
        self._cancel.move(self.width() // 2 - 60, self.height() - 70)
        self._cancel.resize(120, 32)
        self._timer.start(80)
        return "Calibration started."

    def _on_frame(self, img) -> None:
        self._pix = _to_pixmap(img)

    def _tick(self) -> None:
        if self.cal.result is not None:
            if not self._done_at:
                self.svc.update_settings(**self.cal.result)
                self._done_at = time.monotonic()
            elif time.monotonic() - self._done_at > 1.2:
                self.close()
                return
        self.update()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e):
        self._timer.stop()
        for f in (self._unhand, self._unframe):
            if f:
                f()
        self._unhand = self._unframe = None
        svc, was_running, was_preview = self.svc, self._was_running, self._was_preview

        def restore():
            if not was_running:
                svc.stop()
            elif not was_preview:
                svc.start(preview=False)            # back to live control, now with the new calibration
        threading.Thread(target=restore, daemon=True).start()
        super().closeEvent(e)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(0, 6, 10, 225))
        w, h = self.width(), self.height()
        step = self.cal.name
        for name, (x, y) in {"top_left": (60, 60), "bottom_right": (w - 60, h - 60)}.items():
            active = name == step
            done = name in self.cal.corners
            col = QColor(GREEN) if done else (QColor(AMBER) if active else QColor(DIM))
            p.setPen(QPen(col, 3))
            r = 26 + (int(10 * self.cal.progress) if active else 0)
            p.drawEllipse(x - r, y - r, 2 * r, 2 * r)
            p.drawLine(x - 40, y, x + 40, y)
            p.drawLine(x, y - 40, x, y + 40)
        if self._pix is not None:
            pw, ph = 480, 360
            p.drawPixmap(QRect((w - pw) // 2, (h - ph) // 2 - 40, pw, ph), self._pix)
            p.setPen(QPen(QColor(BORDER), 1))
            p.drawRect(QRect((w - pw) // 2, (h - ph) // 2 - 40, pw, ph))
        p.setPen(QColor(PRI))
        p.setFont(QFont("Consolas", 18, QFont.Weight.Bold))
        p.drawText(QRect(0, h // 2 + 150, w, 40), Qt.AlignmentFlag.AlignCenter, "AIR CURSOR CALIBRATION")
        p.setPen(QColor(TEXT))
        p.setFont(QFont("Segoe UI", 13))
        n = min(3, self.cal.step + 1)
        p.drawText(QRect(0, h // 2 + 190, w, 34), Qt.AlignmentFlag.AlignCenter,
                   (f"Step {n} of 3:  " if self.cal.result is None else "") + self.cal.message)
        bw = 360
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(BORDER))
        p.drawRoundedRect((w - bw) // 2, h // 2 + 232, bw, 8, 4, 4)
        p.setBrush(QColor(PRI))
        p.drawRoundedRect((w - bw) // 2, h // 2 + 232, int(bw * self.cal.progress), 8, 4, 4)
        p.end()


_open: list = []


def open_calibration(svc) -> str:
    """Show the calibration screen (Qt thread only)."""
    for w in list(_open):
        try:
            if w.isVisible():
                w.raise_()
                return "Calibration is already open."
        except RuntimeError:
            pass
    _open.clear()
    ov = CalibrationOverlay(svc)
    msg = ov.begin()
    if svc.running:
        _open.append(ov)
    else:
        ov.deleteLater()
    return msg


def install(svc) -> _Bridge:
    """Wire Air Cursor into the running JARVIS window: the status pill and the calibration hook. Call on the Qt thread."""
    bridge = _Bridge()
    ind = AirCursorIndicator()
    bridge.status_sig.connect(ind.show_status)
    bridge.calibrate_sig.connect(lambda: open_calibration(svc))
    svc.on_status(lambda st: bridge.status_sig.emit(st))
    svc.ui_hooks["calibrate"] = lambda: bridge.calibrate_sig.emit()
    bridge._indicator = ind                       # keep both alive with the window
    return bridge
