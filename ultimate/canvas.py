"""Original paced QPainter visualizer. Shares the session's real input/output envelopes."""
import math
from time import monotonic

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRadialGradient
from PyQt6.QtWidgets import QWidget

from core.emotion import chip
from core.presentation import task_snapshot
from .preferences import PALETTES, POWER, Preferences


COLORS = {"LISTENING": "#54e8d1", "THINKING": "#829cff", "PLANNING": "#9aafff", "EXECUTING": "#64c1ff",
          "SPEAKING": "#99f2f7", "RECOVERING": "#f3c781", "ERROR": "#fb92a2", "DISCONNECTED": "#8192a7"}


def ink(color, alpha):
    color = QColor(color)
    color.setAlpha(alpha)
    return color


class CoreCanvas(QWidget):
    def __init__(self, state, parent=None, *, compact=False, track_tasks=True):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.state = state
        self.prefs = Preferences()
        self.compact = compact
        self.track_tasks = track_tasks
        self._origin = monotonic()
        self._mix = 0.0
        self._accent = QColor(PALETTES[self.prefs.palette])
        self._insets = (0, 0)
        self.frame_count = 0
        self._backdrop = None
        self._backdrop_key = None
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.update)

    def configure(self, prefs):
        self.prefs = prefs
        self.pace()
        self.update()

    def set_safe_insets(self, top, bottom):
        self._insets = (top, bottom)

    def showEvent(self, event):
        super().showEvent(event)
        self.pace()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def pace(self):
        active = self.isVisible() and not self.window().isMinimized()
        ms = POWER[self.prefs.power] if active else 0
        if ms and self._timer.interval() != ms:
            self._timer.stop()
        if ms and not self._timer.isActive():
            self._timer.start(ms)
        elif not ms:
            self._timer.stop()

    def paintEvent(self, event):
        self.frame_count += 1
        t = 0 if self.prefs.power == "Still" else monotonic() - self._origin
        task, recovery = task_snapshot() if self.track_tasks else (None, False)
        state = self.state.state(task, recovery)
        amplitude = self.state.amplitude(state)
        self._mix += (amplitude - self._mix) * (1 if self.prefs.power == "Still" else .32)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        top, bottom = self._insets
        radius = max(9, min(w * .29, (h - top - bottom) * .34, 169))
        x, y = w * .5, (h + top - bottom) * .5
        color = QColor(COLORS.get(state, PALETTES[self.prefs.palette]))
        old = self._accent
        self._accent = color = QColor(*(round(getattr(old, c)() * .81 + getattr(color, c)() * .19)
                                       for c in ("red", "green", "blue"))) if t else color
        if not self.compact:
            self._paint_backdrop(p, w, h, x, y, radius)
        p.translate(x, y)
        p.scale(radius / 100, radius / 100)
        self._draw_core(p, t, color, state)
        mood, strength = self.state.emotion
        if mood != "neutral" and strength:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(ink(chip(mood)[2], round(210 * strength)), 2.8))
            p.drawEllipse(QPointF(0, 0), 98, 98)
        if task and task.total and state == "EXECUTING":
            p.setPen(QPen(ink(color, 210), 2))
            p.drawArc(QRectF(-96, -96, 192, 192), 90 * 16, -round(min(1, task.finished / task.total) * 5760))
        if not self.compact and h >= 270:
            p.resetTransform()
            p.setPen(ink(color, 175))
            font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3)
            p.setFont(font)
            label = "MIC MUTED" if self.state.muted and state == "IDLE" else state
            p.drawText(QRectF(0, y + radius + 5, w, 20), Qt.AlignmentFlag.AlignCenter, label)
        p.end()

    def _paint_backdrop(self, painter, w, h, x, y, radius):
        dpr = self.devicePixelRatioF()
        k = (w, h, dpr, self.prefs.palette, self.prefs.background, radius, y)
        if k != self._backdrop_key:
            self._backdrop_key = k
            image = self._backdrop = QPixmap(max(1, round(w * dpr)), max(1, round(h * dpr)))
            image.setDevicePixelRatio(dpr)
            p = QPainter(image)
            gradient = QLinearGradient(0, 0, w, h)
            gradient.setColorAt(0, QColor("#081521"))
            gradient.setColorAt(1, QColor("#04080f"))
            p.fillRect(self.rect(), gradient)
            if self.prefs.background:
                color = PALETTES[self.prefs.palette]
                p.setPen(ink(color, 23))
                for xx in range(12, w, 26):
                    for yy in range(14, h, 26):
                        p.drawPoint(xx, yy)
                glow = QRadialGradient(QPointF(x, y), radius * 1.75)
                glow.setColorAt(0, ink(color, 36))
                glow.setColorAt(.5, ink(color, 15))
                glow.setColorAt(1, ink(color, 0))
                p.fillRect(self.rect(), glow)
            p.end()
        painter.drawPixmap(0, 0, self._backdrop)

    def _draw_core(self, p, t, color, state):
        preset = self.prefs.preset
        amp = self._mix
        pace = .55 if state in {"PLANNING", "THINKING", "RECOVERING"} else .22
        if preset == "Voice dots":
            p.setPen(Qt.PenStyle.NoPen)
            busy = state in {"PLANNING", "THINKING", "EXECUTING", "RECOVERING"}
            for i in range(4):
                x = (i - 1.5) * 38
                lift = -9 * max(0, math.sin(t * 5 - i * .8)) if busy else 0
                strength = amp if state in {"LISTENING", "SPEAKING"} else 0
                height = 23 + strength * (60 + 24 * math.sin(t * 7 + i * 1.7))
                p.setBrush(ink(color, 125 if self.state.muted and state == "IDLE" else 235))
                p.drawRoundedRect(QRectF(x - 11.5, lift - height / 2, 23, height), 11.5, 11.5)
            return
        if preset == "Minimal AI":
            path = QPainterPath()
            for i in range(65):
                x = (i - 32) * 2.6
                wave = math.sin(i * .47 - t * 4) * (3 + 27 * amp) * math.sin(math.pi * i / 64) ** 2
                (path.moveTo if i == 0 else path.lineTo)(x, wave)
            p.setPen(QPen(ink(color, 47), 6))
            p.drawPath(path)
            p.setPen(QPen(color, 1.5))
            p.drawPath(path)
            return
        if preset == "Neural Intelligence":
            points = []
            for i in range(19 if self.prefs.power == "Normal" else 12):
                a = i * 2.39996 + t * pace
                r = (21 + (i * 19) % 65) * (1 + .13 * amp)
                points.append(QPointF(math.cos(a) * r, math.sin(a) * r))
            for i, point in enumerate(points):
                for other in points[:i]:
                    if (other - point).manhattanLength() < 62:
                        p.setPen(QPen(ink(color, 57), .7))
                        p.drawLine(point, other)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(ink(color, 185))
                p.drawEllipse(point, 1.7 + amp * 2, 1.7 + amp * 2)
            return
        p.setPen(QPen(ink(color, 48), .9))
        for r in (54, 69, 86):
            p.drawEllipse(QPointF(0, 0), r, r)
        for i in range(3):
            r = 86 - 17 * i
            angle = (t * pace * 70 * (-1 if i % 2 else 1) + i * 82) % 360
            p.setPen(QPen(ink(color, 155 - i * 25), 1.3 + amp))
            for a in (angle, angle + 153):
                p.drawArc(QRectF(-r, -r, 2 * r, 2 * r), round(a * 16), (37 + i * 17) * 16)
        p.save()
        p.rotate(t * pace * 36)
        blob = QPainterPath()
        for i in range(6):
            ang = i * math.tau / 6
            r = (39 if i % 2 else 31) + amp * 10
            (blob.moveTo if not i else blob.lineTo)(math.cos(ang) * r, math.sin(ang) * r)
        blob.closeSubpath()
        p.setBrush(ink(color, 27))
        p.setPen(QPen(ink(color, 215), 1.25))
        p.drawPath(blob)
        p.restore()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ink(color, 205))
        for i in range(5):
            a = t * pace + i * math.tau / 5
            p.drawEllipse(QPointF(math.cos(a) * 85, math.sin(a) * 85), 1.8, 1.8)
        p.drawEllipse(QPointF(0, 0), 4 + amp * 7, 4 + amp * 7)
