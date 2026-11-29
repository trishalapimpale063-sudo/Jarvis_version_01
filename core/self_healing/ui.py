"""
core/self_healing/ui.py — Settings → Self-Healing: mode, limits, recent recoveries, clear history, reset.

Modes: Off (JARVIS exactly as before) · Safe (automatic recovery only where the risk policy allows) · Supervised
(every correction that could change something is shown for your OK first).
"""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (QComboBox, QFormLayout, QHBoxLayout, QLabel, QPushButton, QSpinBox, QTextEdit, QVBoxLayout,
                             QWidget)

from core.self_healing import policies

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
PRI, TEXT, DIM, BORDER = (_T[k] for k in ("PRI", "TEXT", "DIM", "BORDER"))
_FIELD = f"background: rgba(0,0,0,0.25); color: {TEXT}; border: 1px solid {BORDER}; border-radius: 4px; padding: 3px;"


def _lbl(text: str, size: int = 9, color: str = TEXT, bold: bool = False) -> QLabel:
    lab = QLabel(text)
    lab.setFont(QFont("Segoe UI", size, QFont.Weight.Bold if bold else QFont.Weight.Normal))
    lab.setStyleSheet(f"color: {color}; background: transparent; border: none;")
    lab.setWordWrap(True)
    return lab


def _btn(text: str) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setFixedHeight(28)
    b.setStyleSheet(f"QPushButton {{ background: transparent; color: {TEXT}; border: 1px solid {BORDER}; border-radius: 4px; padding: 0 10px; }}"
                    "QPushButton:hover { background: rgba(54,208,245,0.2); }")
    return b


class SelfHealingPage(QWidget):
    def __init__(self, parent=None, manager=None):
        super().__init__(parent)
        from core.self_healing.recovery_manager import manager as get
        self.mgr = manager or get()
        lay = QVBoxLayout(self)
        lay.addWidget(_lbl("Self-Healing", 12, PRI, True))
        lay.addWidget(_lbl("When an action fails or cannot be confirmed, JARVIS works out why and corrects it if that is safe — "
                           "waiting for an app that is still starting, bringing the right window to the front, trying a read "
                           "again after a network hiccup. It never repeats a send, delete or publish, never clicks a remembered "
                           "screen position and never clicks unknown dialogs. A recovery counts only when the result is verified.", 8, DIM))
        s = policies.settings()
        form = QFormLayout()
        self.mode = QComboBox()
        self.mode.addItems(["off", "safe", "supervised"])
        self.mode.setCurrentText(s["mode"])
        self.retries = QSpinBox()
        self.retries.setRange(0, 5)
        self.retries.setValue(int(s["max_retries"]))
        self.deadline = QSpinBox()
        self.deadline.setRange(5, 300)
        self.deadline.setSuffix(" s")
        self.deadline.setValue(int(s["step_deadline"]))
        for w in (self.mode, self.retries, self.deadline):
            w.setStyleSheet(_FIELD)
        form.addRow(_lbl("Mode"), self.mode)
        form.addRow(_lbl("Automatic retries per action"), self.retries)
        form.addRow(_lbl("Recovery time limit per step"), self.deadline)
        lay.addLayout(form)
        lay.addWidget(_lbl("Off = JARVIS exactly as before. Safe = corrects automatically where the risk policy allows. "
                           "Supervised = asks you before any correction that could change something.", 8, DIM))
        self.mode.currentTextChanged.connect(lambda v: self._save(mode=v))
        self.retries.valueChanged.connect(lambda v: self._save(max_retries=v))
        self.deadline.valueChanged.connect(lambda v: self._save(step_deadline=float(v)))
        lay.addWidget(_lbl("Recent recoveries", 10, PRI, True))
        self.stats = _lbl("", 8, DIM)
        lay.addWidget(self.stats)
        self.recent = QTextEdit()
        self.recent.setReadOnly(True)
        self.recent.setMinimumHeight(160)
        self.recent.setStyleSheet(_FIELD + "font-family: Consolas, monospace; font-size: 8pt;")
        lay.addWidget(self.recent)
        row = QHBoxLayout()
        for text, fn in (("Refresh", self.refresh), ("Clear history", self._clear), ("Reset settings", self._reset)):
            b = _btn(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addStretch(1)
        self.refresh()

    def _save(self, **kw) -> None:
        policies.save_settings(**kw)

    def refresh(self) -> None:
        m = self.mgr.log.metrics()
        rate = "—" if m["recovery_rate"] is None else f"{m['recovery_rate']:.0%}"
        self.stats.setText(f"{m['incidents']} incidents · {m['recovered_verified']} recovered (verified) · {m['stopped_safely']} stopped "
                           f"safely · {m['recovery_failed']} failed · {m['uncertain']} uncertain · rate {rate} · mean {m['mean_ms'] or '—'} ms")
        rows = self.mgr.log.recent(40)
        lines = [f"{r.get('ts', '')}  {r.get('final', ''):<9} {r.get('code', ''):<22} {r.get('tool', ''):<18} "
                 f"strategy={r.get('strategy') or '-'} attempts={r.get('attempts', 0)} {r.get('ms', 0)} ms" for r in reversed(rows)]
        self.recent.setPlainText("\n".join(lines) or "No recoveries yet.")

    def _clear(self) -> None:
        self.mgr.log.clear()
        self.mgr.memory.clear()
        self.mgr.ledger.clear()
        self.refresh()

    def _reset(self) -> None:
        s = policies.reset_settings()
        self.mode.setCurrentText(s["mode"])
        self.retries.setValue(int(s["max_retries"]))
        self.deadline.setValue(int(s["step_deadline"]))
