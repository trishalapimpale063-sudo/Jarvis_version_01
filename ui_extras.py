"""
ui_extras.py — the new on-screen pieces, kept out of the 6,000-line ui.py.

  AnswerPopup      small frameless always-on-top card that appears OVER the user's study window (not the
                   whole JARVIS window), streams a formatted answer, has Copy / Pin / 🔊 / follow-up box.
                   It never steals keyboard focus from the window underneath. Drag the header to move it and any
                   edge or corner to resize it; it comes back where you left it, even after a restart.
  FileChoicePopup  "Found 3 matches — is this the one?" with Open / Show buttons.
  UiEventRouter    receives dict events from any thread (via MainWindow's signal) and drives the popup,
                   the streaming chat bubble, the file chooser and the emotion glow / mood chip.

Imported lazily from ui.py (after ui.C exists), so there is no import cycle.
"""
from __future__ import annotations

from PyQt6.QtCore import QEvent, QObject, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QCursor, QFont, QGuiApplication, QPainter, QPalette
from PyQt6.QtWidgets import (QApplication, QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QLabel,
                             QLineEdit, QPushButton, QTextBrowser, QVBoxLayout, QWidget)

from core import emotion


def _pal() -> dict:
    try:
        from ui import C
        g = lambda n, d: getattr(C, n, d)           # noqa: E731
    except Exception:
        g = lambda n, d: d                          # noqa: E731
    return {"pri": g("PRI", "#36d0f5"), "text": g("TEXT", "#d3ecf5"), "dim": g("TEXT_DIM", "#5f8193"),
            "border": g("BORDER", "#13283a"), "green": g("GREEN", "#4fe3a6"), "red": g("RED", "#ff5a6e")}


def _elide(text: str, n: int = 58) -> str:
    text = text or ""
    return text if len(text) <= n else text[: n // 2 - 1] + "…" + text[-(n // 2):]


def _tool_btn(text: str, tip: str, checkable: bool = False) -> QPushButton:
    P = _pal()
    b = QPushButton(text)
    b.setToolTip(tip)
    b.setCheckable(checkable)
    b.setFixedSize(28, 26)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    b.setStyleSheet(f"""
        QPushButton {{ background: transparent; color: {P['dim']}; border: 1px solid transparent; border-radius: 6px; font-size: 13px; }}
        QPushButton:hover {{ color: {P['pri']}; border-color: {P['border']}; background: rgba(54, 208, 245,0.08); }}
        QPushButton:checked {{ color: {P['pri']}; background: rgba(54, 208, 245,0.16); }}
    """)
    return b


class _DragHeader(QWidget):
    """The strip you hold to move the box. _FloatingCard does the moving."""

    def __init__(self, owner: QWidget):
        super().__init__(owner)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setToolTip("Drag here to move. Drag any edge or corner to resize.")


_EDGE_CURSORS = {"l": Qt.CursorShape.SizeHorCursor, "r": Qt.CursorShape.SizeHorCursor,
                 "t": Qt.CursorShape.SizeVerCursor, "b": Qt.CursorShape.SizeVerCursor,
                 "lt": Qt.CursorShape.SizeFDiagCursor, "rb": Qt.CursorShape.SizeFDiagCursor,
                 "rt": Qt.CursorShape.SizeBDiagCursor, "lb": Qt.CursorShape.SizeBDiagCursor}


class _FloatingCard(QWidget):
    """Frameless, always-on-top, never takes focus on show. Drag the header to move it, any edge or corner to resize."""

    placed = pyqtSignal(int, int, int, int)     # the user finished moving or resizing: x, y, width, height
    _EDGE, _CORNER = 6, 18                      # px of the card's own rim that resize / how far a corner reaches along a side

    def __init__(self, width: int, height: int):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._moved = False
        self._gesture: dict | None = None       # {"edges": "" for a move, "press": global point, "geo": starting rect}
        self._hover = ""
        self._grip: QWidget | None = None
        self.resize(width, height)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        self.card = QFrame(self)
        self.card.setObjectName("card")
        self._border = "rgba(54, 208, 245,0.45)"
        self._apply_card_style()
        sh = QGraphicsDropShadowEffect(self.card)
        sh.setBlurRadius(30)
        sh.setOffset(0, 5)
        sh.setColor(QColor(0, 0, 0, 170))
        self.card.setGraphicsEffect(sh)
        outer.addWidget(self.card)

    def _apply_card_style(self) -> None:
        self.card.setStyleSheet(f"QFrame#card {{ background: qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                                f"stop:0 rgba(11,22,32,0.97), stop:1 rgba(4,9,14,0.97)); "
                                f"border: 1px solid {self._border}; border-radius: 12px; }}")

    def set_border(self, hex_color: str) -> None:
        c = QColor(hex_color)
        self._border = f"rgba({c.red()},{c.green()},{c.blue()},0.50)"     # mood tints the rim, never shouts
        self._apply_card_style()

    def place_corner(self, offset_right: int = 0) -> None:
        if self._moved:
            return
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        g = scr.availableGeometry()
        self.move(g.right() - self.width() - 18 - offset_right, g.bottom() - self.height() - 18)

    def present(self) -> None:
        self._arm()
        if not self.isVisible():
            self.place_corner()
        self.show()
        self.raise_()

    # ── moving and resizing ─────────────────────────────────────────────────
    def paintEvent(self, e):
        # Fully clear pixels let clicks fall through to the window behind, which would leave only the card's thin rim to grab.
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 1))
        p.end()

    def _arm(self) -> None:
        """Watch the mouse over the whole box, including rows added since it was last shown."""
        for w in (self, *self.findChildren(QWidget)):
            w.setMouseTracking(True)
            w.installEventFilter(self)

    def _edges_at(self, global_pos) -> str:
        """Which edges the mouse is on: '', 'l', 'r', 't', 'b', or a corner such as 'rb'."""
        p = self.mapFromGlobal(global_pos)
        if not self.rect().contains(p):
            return ""
        c, x, y = self.card.geometry(), p.x(), p.y()
        h = "l" if x <= c.left() + self._EDGE else "r" if x >= c.right() - self._EDGE else ""
        v = "t" if y <= c.top() + self._EDGE else "b" if y >= c.bottom() - self._EDGE else ""
        if h and not v:
            v = "t" if y <= c.top() + self._CORNER else "b" if y >= c.bottom() - self._CORNER else ""
        elif v and not h:
            h = "l" if x <= c.left() + self._CORNER else "r" if x >= c.right() - self._CORNER else ""
        return h + v

    def _set_hover(self, edges: str) -> None:
        if edges != self._hover:
            self._hover = edges
            if edges:
                self.setCursor(_EDGE_CURSORS[edges])
            else:
                self.unsetCursor()

    def _is_handle(self, obj) -> bool:
        return obj is self.card or isinstance(obj, (_DragHeader, QLabel))

    def _track(self, global_pos) -> None:
        g = self._gesture
        dx, dy = global_pos.x() - g["press"].x(), global_pos.y() - g["press"].y()
        r = g["geo"]
        if not g["edges"]:
            self.move(r.left() + dx, r.top() + dy)
            return
        min_w = max(self.minimumWidth(), self.minimumSizeHint().width())
        min_h = max(self.minimumHeight(), self.minimumSizeHint().height())
        left, top, right, bottom = r.left(), r.top(), r.right(), r.bottom()
        if "l" in g["edges"]:
            left = min(left + dx, right - min_w + 1)
        if "r" in g["edges"]:
            right = max(right + dx, left + min_w - 1)
        if "t" in g["edges"]:
            top = min(top + dy, bottom - min_h + 1)
        if "b" in g["edges"]:
            bottom = max(bottom + dy, top + min_h - 1)
        self.setGeometry(left, top, right - left + 1, bottom - top + 1)

    @staticmethod
    def _reachable(r: QRect) -> bool:
        """Is enough of the header on some screen to take hold of it?"""
        strip = QRect(r.left(), r.top() + 10, r.width(), 34)
        for s in QGuiApplication.screens():
            hit = strip.intersected(s.availableGeometry())
            if hit.width() >= 120 and hit.height() >= 24:
                return True
        return False

    def _keep_reachable(self) -> None:
        g = self.geometry()
        if self._reachable(g):
            return
        a = (QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()).availableGeometry()
        self.move(max(a.left() - g.width() + 150, min(g.left(), a.right() - 150)), max(a.top() - 10, min(g.top(), a.bottom() - 60)))

    def restore_place(self, saved) -> None:
        """Put the box back where the user last left it, unless that spot is no longer on any screen."""
        try:
            x, y, w, h = (int(v) for v in saved)
        except (TypeError, ValueError):
            return
        a = QGuiApplication.primaryScreen().availableGeometry()
        w, h = min(max(w, self.minimumWidth()), a.width()), min(max(h, self.minimumHeight()), a.height())
        self.resize(w, h)
        if self._reachable(QRect(x, y, w, h)):
            self.move(x, y)
            self._moved = True

    def eventFilter(self, obj, e):
        try:
            t = e.type()
            if t == QEvent.Type.Leave:
                if obj is self and self._gesture is None:
                    self._set_hover("")
            elif t == QEvent.Type.MouseMove:
                pos = e.globalPosition().toPoint()
                if self._gesture is not None:
                    self._track(pos)
                    return True
                if not e.buttons() & Qt.MouseButton.LeftButton:
                    self._set_hover(self._edges_at(pos))
            elif t == QEvent.Type.MouseButtonPress and e.button() == Qt.MouseButton.LeftButton:
                pos = e.globalPosition().toPoint()
                edges = "rb" if obj is self._grip else self._edges_at(pos)
                if edges or self._is_handle(obj):
                    self._gesture = {"edges": edges, "press": pos, "geo": self.geometry()}
                    return True
            elif t == QEvent.Type.MouseButtonRelease and e.button() == Qt.MouseButton.LeftButton and self._gesture is not None:
                start, self._gesture = self._gesture["geo"], None
                self._set_hover(self._edges_at(e.globalPosition().toPoint()))
                if self.geometry() != start:
                    self._moved = True
                    self._keep_reachable()
                    g = self.geometry()
                    self.placed.emit(g.x(), g.y(), g.width(), g.height())
                return True
        except Exception as err:                # an exception escaping an event filter would close the whole app
            self._gesture = None
            print(f"[UI] box drag failed: {type(err).__name__}: {err}")
        return False

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(e)


# ═════════════════════════════════════════════════════════════════════════════
class AnswerPopup(_FloatingCard):
    follow_up = pyqtSignal(str)
    speak_toggled = pyqtSignal(bool)

    def __init__(self, speak_on: bool = True):
        super().__init__(480, 440)
        self.setWindowTitle("JARVIS — Answer")
        self.setMinimumSize(320, 210)
        self._hist, self._cur, self._streaming, self._pending = "", "", False, False
        P = _pal()

        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(14, 8, 14, 12)
        lay.setSpacing(6)

        self._hdr = _DragHeader(self.card)
        hl = QHBoxLayout(self._hdr)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(4)
        self._mood = QLabel("🙂")
        self._mood.setStyleSheet("font-size: 17px; background: transparent;")
        self._title = QLabel("JARVIS · Answer")
        _tf = QFont("Bahnschrift", 10, QFont.Weight.DemiBold)
        _tf.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.5)
        self._title.setFont(_tf)
        self._title.setStyleSheet(f"color: {P['pri']}; background: transparent;")
        hl.addWidget(self._mood)
        hl.addWidget(self._title)
        hl.addStretch()
        self._b_speak = _tool_btn("🔊", "Read answers aloud", checkable=True)
        self._b_speak.setChecked(speak_on)
        self._b_speak.toggled.connect(self._on_speak)
        self._b_copy = _tool_btn("⧉", "Copy the answer")
        self._b_copy.clicked.connect(self._copy)
        self._b_pin = _tool_btn("📌", "Keep on top of other windows", checkable=True)
        self._b_pin.setChecked(True)
        self._b_pin.toggled.connect(self._pin)
        self._b_close = _tool_btn("✕", "Close (Esc)")
        self._b_close.clicked.connect(self.hide)
        for b in (self._b_speak, self._b_copy, self._b_pin, self._b_close):
            hl.addWidget(b)
        lay.addWidget(self._hdr)

        self._question = QLabel("")
        self._question.setWordWrap(True)
        self._question.setFont(QFont("Segoe UI", 8))
        self._question.setStyleSheet(f"color: {P['dim']}; background: transparent;")
        self._question.setMaximumHeight(46)
        lay.addWidget(self._question)

        self._status = QLabel("")
        self._status.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._status.setStyleSheet(f"color: {P['pri']}; background: transparent;")
        lay.addWidget(self._status)

        self.body = QTextBrowser()
        self.body.setOpenExternalLinks(True)
        self.body.setFrameShape(QFrame.Shape.NoFrame)
        self.body.setFont(QFont("Segoe UI", 10))
        pal = self.body.palette()
        pal.setColor(QPalette.ColorRole.Link, QColor(P["pri"]))
        pal.setColor(QPalette.ColorRole.Text, QColor(P["text"]))
        self.body.setPalette(pal)
        self.body.setStyleSheet(f"QTextBrowser {{ background: transparent; color: {P['text']}; border: none; "
                                f"selection-background-color: rgba(54, 208, 245,0.35); }}")
        lay.addWidget(self.body, 1)

        foot = QHBoxLayout()
        foot.setSpacing(6)
        self._input = QLineEdit()
        self._input.setPlaceholderText("Ask a follow-up…")
        self._input.setFont(QFont("Segoe UI", 9))
        self._input.setStyleSheet(f"QLineEdit {{ background: rgba(5, 12, 19,0.9); color: {P['text']}; border: 1px solid {P['border']}; "
                                  f"border-radius: 8px; padding: 5px 9px; }} QLineEdit:focus {{ border-color: {P['pri']}; }}")
        self._input.returnPressed.connect(self._send)
        foot.addWidget(self._input, 1)
        go = _tool_btn("➤", "Send")
        go.clicked.connect(self._send)
        foot.addWidget(go)
        self._grip = QLabel("◢")
        self._grip.setFixedSize(16, 22)
        self._grip.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        self._grip.setStyleSheet(f"color: {P['pri']}; background: transparent; font-size: 12px;")
        self._grip.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self._grip.setToolTip("Drag to resize")
        foot.addWidget(self._grip, 0, Qt.AlignmentFlag.AlignBottom)
        lay.addLayout(foot)

    # ── controls ────────────────────────────────────────────────────────────
    def _on_speak(self, on: bool) -> None:
        self.speak_toggled.emit(bool(on))

    def _pin(self, on: bool) -> None:
        vis = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(on))
        if vis:
            self.show()

    def _copy(self) -> None:
        QApplication.clipboard().setText((self._hist + self._cur).strip())
        self._b_copy.setText("✓")
        QTimer.singleShot(1200, lambda: self._b_copy.setText("⧉"))

    def _send(self) -> None:
        t = self._input.text().strip()
        if t:
            self._input.clear()
            self.follow_up.emit(t)

    # ── content ─────────────────────────────────────────────────────────────
    def _render(self) -> None:
        self._pending = False
        md = self._hist + self._cur + ("  ▍" if self._streaming else "")
        sb = self.body.verticalScrollBar()
        stick = self._streaming or sb.value() >= sb.maximum() - 12
        self.body.setMarkdown(md)
        if stick:
            sb.setValue(sb.maximum())

    def _schedule(self) -> None:
        if not self._pending:
            self._pending = True
            QTimer.singleShot(70, self._render)

    def begin(self, title: str = "Answer", question: str = "", append: bool = False) -> None:
        if append and (self._hist or self._cur):
            self._hist += self._cur + "\n\n---\n\n" + (f"**You:** {question}\n\n" if question else "")
        else:
            self._hist = ""
        self._cur, self._streaming = "", True
        self._title.setText(f"JARVIS · {title}")
        shown = (question or "").strip().replace("\n", " ")
        self._question.setText(("❝ " + (shown[:230] + ("…" if len(shown) > 230 else "")) + " ❞") if shown and not append else "")
        self._question.setVisible(bool(self._question.text()))
        self._status.setText("Thinking…")
        self._mood.setText("🤔")
        self.present()
        self._render()

    def chunk(self, text: str) -> None:
        if self._status.text():
            self._status.setText("")
        self._cur += text
        self._schedule()

    def reset(self) -> None:
        self._cur = ""
        self._schedule()

    def set_status(self, text: str) -> None:
        self._status.setText(text)

    def set_mood(self, emoji: str, color: str) -> None:
        self._mood.setText(emoji)
        self.set_border(color)

    def end(self, text: str, mood: str = "neutral") -> None:
        self._streaming = False
        if text:
            self._cur = text
        self._status.setText("")
        emoji, _label, color = emotion.chip(mood)
        self._mood.setText(emoji)
        self.set_border(color)
        self._render()
        if not self._hist:
            self.body.verticalScrollBar().setValue(0)        # read a fresh answer from its first line


# ═════════════════════════════════════════════════════════════════════════════
class ConfirmCard(_FloatingCard):
    """The confirmation, floating over whatever the user is doing, showing exactly what would happen."""
    answered = pyqtSignal(bool)

    def __init__(self, title: str, detail: str):
        super().__init__(440, 300)
        self.setWindowTitle("JARVIS — Confirm")
        self.setMinimumSize(320, 200)
        P = _pal()
        self.set_border(P["red"])
        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(14, 8, 14, 12)
        lay.setSpacing(8)
        hdr = _DragHeader(self.card)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(0, 0, 0, 0)
        head = QLabel("⚠  Confirm")
        head.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
        head.setStyleSheet(f"color: {P['red']}; background: transparent;")
        hl.addWidget(head)
        hl.addStretch()
        lay.addWidget(hdr)
        t = QLabel(title)
        t.setWordWrap(True)
        t.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
        t.setStyleSheet(f"color: {P['text']}; background: transparent;")
        lay.addWidget(t)
        body = QTextBrowser()
        body.setPlainText(detail)
        body.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        body.setStyleSheet(f"QTextBrowser {{ background: rgba(8,18,27,0.8); color: {P['text']}; border: 1px solid {P['border']}; border-radius: 8px; padding: 6px; font-size: 11px; }}")
        lay.addWidget(body, 1)
        row = QHBoxLayout()
        row.addStretch()
        for label, value, color in (("Cancel", False, P["dim"]), ("Confirm", True, P["green"])):
            b = QPushButton(label)
            b.setFixedHeight(30)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setStyleSheet(f"QPushButton {{ background: rgba(54, 208, 245,0.08); color: {color}; border: 1px solid {color}; border-radius: 7px; padding: 0 18px; font-size: 12px; }} "
                            "QPushButton:hover { background: rgba(54, 208, 245,0.22); }")
            b.clicked.connect(lambda _=False, v=value: self.answered.emit(v))
            row.addWidget(b)
        lay.addLayout(row)

    def present(self) -> None:
        self._arm()
        self.place_centre()
        self.show()
        self.raise_()

    def place_centre(self) -> None:
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        g = scr.availableGeometry()
        self.move(g.center().x() - self.width() // 2, g.center().y() - self.height() // 2)


class FileChoicePopup(_FloatingCard):
    action = pyqtSignal(str, str)          # ("open" | "show", path)

    def __init__(self):
        super().__init__(500, 120)
        self.setWindowTitle("JARVIS — Files")
        self._lay = QVBoxLayout(self.card)
        self._lay.setContentsMargins(14, 8, 14, 12)
        self._lay.setSpacing(6)
        self._rows: list[QWidget] = []

        self._hdr = _DragHeader(self.card)
        hl = QHBoxLayout(self._hdr)
        hl.setContentsMargins(0, 0, 0, 0)
        self._title = QLabel("")
        _tf = QFont("Bahnschrift", 10, QFont.Weight.DemiBold)
        _tf.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.5)
        self._title.setFont(_tf)
        self._title.setStyleSheet(f"color: {_pal()['pri']}; background: transparent;")
        hl.addWidget(self._title)
        hl.addStretch()
        close = _tool_btn("✕", "Close (Esc)")
        close.clicked.connect(self.hide)
        hl.addWidget(close)
        self._lay.addWidget(self._hdr)

    def set_hits(self, query: str, hits: list[dict]) -> None:
        P = _pal()
        for r in self._rows:
            self._lay.removeWidget(r)
            r.setParent(None)
            r.deleteLater()
        self._rows.clear()
        self._title.setText(f"📁  {len(hits)} match(es) for “{_elide(query, 30)}” — is this the one?")
        for h in hits[:6]:
            row = QFrame()
            row.setStyleSheet(f"QFrame {{ background: rgba(8,18,27,0.8); border: 1px solid {P['border']}; border-radius: 9px; }} "
                              f"QLabel {{ border: none; background: transparent; }}")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(10, 6, 8, 6)
            col = QVBoxLayout()
            col.setSpacing(1)
            n = QLabel(("📁 " if h.get("is_dir") else "📄 ") + _elide(h.get("name", ""), 54))
            n.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            n.setStyleSheet(f"color: {P['text']};")
            f = QLabel(_elide(h.get("folder", ""), 64))
            f.setFont(QFont("Segoe UI", 8))
            f.setStyleSheet(f"color: {P['dim']};")
            f.setToolTip(h.get("path", ""))
            m = QLabel(f"{h.get('size', '')} · {h.get('date', '')}")
            m.setFont(QFont("Segoe UI", 7))
            m.setStyleSheet(f"color: {P['dim']};")
            for w in (n, f, m):
                col.addWidget(w)
            rl.addLayout(col, 1)
            for label, act in (("Open", "open"), ("Show", "show")):
                b = QPushButton(label)
                b.setFixedHeight(26)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                b.setStyleSheet(f"QPushButton {{ background: rgba(54, 208, 245,0.10); color: {P['pri']}; border: 1px solid {P['border']}; "
                                f"border-radius: 6px; padding: 0 10px; font-size: 11px; }} QPushButton:hover {{ background: rgba(54, 208, 245,0.25); }}")
                b.clicked.connect(lambda _=False, a=act, p=h.get("path", ""): self.action.emit(a, p))
                rl.addWidget(b)
            self._lay.addWidget(row)
            self._rows.append(row)
        self.resize(500, 60 + 72 * min(len(hits), 6))
        self.present()


# ═════════════════════════════════════════════════════════════════════════════
class UiEventRouter(QObject):
    """Everything background threads want to show goes through here (on the GUI thread)."""

    def __init__(self, win, on_followup=None, on_file_action=None):
        super().__init__(win)
        self.win, self.on_followup, self.on_file_action = win, on_followup, on_file_action
        self.popup: AnswerPopup | None = None
        self.files: FileChoicePopup | None = None
        self._hidden: list[QWidget] = []
        self._chat_buf = ""
        self._chat_timer = QTimer(self)
        self._chat_timer.setSingleShot(True)
        self._chat_timer.timeout.connect(self._flush_chat)

    # ── lazily created popups ───────────────────────────────────────────────
    def _popup(self) -> AnswerPopup:
        if self.popup is None:
            from memory import config_manager as cfg
            self.popup = AnswerPopup(speak_on=cfg.get_speak_answers())
            self.popup.follow_up.connect(lambda t: self.on_followup and self.on_followup(t))
            self.popup.speak_toggled.connect(lambda v: cfg.save_pref("speak_answers", bool(v)))
            self.popup.restore_place(cfg.get_pref("answer_box_geometry"))
            self.popup.placed.connect(lambda x, y, w, h: cfg.save_pref("answer_box_geometry", [x, y, w, h]))
        return self.popup

    def _files(self) -> FileChoicePopup:
        if self.files is None:
            self.files = FileChoicePopup()
            self.files.action.connect(lambda a, p: self.on_file_action and self.on_file_action(a, p))
        return self.files

    def hide_popups(self) -> None:
        self._hidden = [w for w in (self.popup, self.files) if w is not None and w.isVisible()]
        for w in self._hidden:
            w.hide()

    def restore_popups(self) -> None:
        for w in self._hidden:
            w.show()
        self._hidden = []

    # ── chat bubble streaming ───────────────────────────────────────────────
    def _flush_chat(self) -> None:
        ca = getattr(self.win, "_chat_area", None)
        if ca is not None:
            ca.stream_update(self._chat_buf)

    # ── dispatcher ──────────────────────────────────────────────────────────
    def handle(self, ev: dict) -> None:
        t, mode = ev.get("type"), ev.get("mode")
        try:
            if t == "files_show":
                self._files().set_hits(ev.get("query", ""), ev.get("hits") or [])
            elif t == "popups_close":
                for w in (self.popup, self.files):
                    if w is not None:
                        w.hide()
            elif t == "emotion":
                self.set_emotion(ev.get("name", "neutral"), float(ev.get("level", 0.6)))
            elif mode == "popup":
                p = self._popup()
                if t == "begin":
                    p.begin(ev.get("title", "Answer"), ev.get("question", ""), bool(ev.get("append")))
                elif t == "chunk":
                    p.chunk(ev.get("text", ""))
                elif t == "reset":
                    p.reset()
                elif t == "status":
                    p.set_status(ev.get("text", ""))
                elif t == "end":
                    p.end(ev.get("text", ""), ev.get("mood", "neutral"))
            elif mode == "chat":
                ca = getattr(self.win, "_chat_area", None)
                if ca is None:
                    return
                if t == "begin":
                    self._chat_timer.stop()
                    self._chat_buf = ""
                    ca.stream_begin()
                elif t == "chunk":
                    first = not self._chat_buf
                    self._chat_buf += ev.get("text", "")
                    if first and self._chat_buf:
                        ca.stream_update(self._chat_buf)
                    elif not self._chat_timer.isActive():
                        self._chat_timer.start(110)
                elif t == "reset":
                    self._chat_timer.stop()
                    self._chat_buf = ""
                    ca.stream_update("…")
                elif t == "status":
                    if not self._chat_buf:
                        ca.stream_update(f"*{ev.get('text', '')}*")
                elif t == "end":
                    self._chat_timer.stop()
                    self._chat_buf = ""
                    ca.stream_end(ev.get("text", ""))
                    self.set_emotion(ev.get("mood", "neutral"), 0.7)
        except Exception as e:
            print(f"[UI] event '{t}' failed: {type(e).__name__}: {e}")

    # ── emotion ─────────────────────────────────────────────────────────────
    def set_emotion(self, name: str, level: float = 0.6) -> None:
        emoji, label, color = emotion.chip(name)
        panel = getattr(self.win, "_ultimate", None)
        if panel is not None:
            panel.state.set_emotion(name, level)
        hud = getattr(self.win, "_hud", None) or getattr(self.win, "hud", None)
        if hud is not None and hasattr(hud, "set_emotion"):
            hud.set_emotion(color, level, name, emoji)
        if self.popup is not None and self.popup.isVisible():
            self.popup.set_mood(emoji, color)
        ca = getattr(self.win, "_chat_area", None)
        if ca is not None and hasattr(ca, "set_mood"):
            ca.set_mood(emoji, label, color)
