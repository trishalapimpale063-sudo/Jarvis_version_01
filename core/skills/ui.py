"""
core/skills/ui.py — the Desktop Skills parts of the JARVIS window.

    SkillsPage   Settings → Desktop Skills: start / finish / cancel Teach Mode, review and correct the draft, approve or
                 discard it, and run, review, enable/disable or delete learned skills
    TeachPill    a small always-on-top pill while Teach Mode records ("● Teach Mode — watching") or a skill runs, with a
                 Finish / Stop button. It belongs to JARVIS, so clicking it is never recorded as part of a lesson.

The engine calls back from worker threads; everything reaches Qt through signals only. Slow engine calls (finishing a
lesson asks an AI model once; running a skill drives the desktop) run on worker threads.
"""
from __future__ import annotations

import threading

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QFont, QGuiApplication
from PyQt6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                             QListWidgetItem, QPushButton, QTextEdit, QVBoxLayout, QWidget)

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
PRI, TEXT, DIM, BORDER, AMBER, RED, GREEN = (_T[k] for k in ("PRI", "TEXT", "DIM", "BORDER", "AMBER", "RED", "GREEN"))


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
    lab = QLabel(text)
    lab.setFont(QFont("Segoe UI", size, QFont.Weight.Bold if bold else QFont.Weight.Normal))
    lab.setStyleSheet(f"color: {color}; background: transparent; border: none;")
    lab.setWordWrap(True)
    return lab


_FIELD = f"background: rgba(0,0,0,0.25); color: {TEXT}; border: 1px solid {BORDER}; border-radius: 4px; padding: 4px;"


class _Bridge(QObject):
    status_sig = pyqtSignal(dict)
    text_sig = pyqtSignal(str)


def _friendly(out: str) -> str:
    """Machine markers meant for the voice model are turned into plain words for the page."""
    out = str(out or "")
    if "[CONFIRMATION_PENDING]" in out:
        return "Waiting for your OK: press Confirm on the card that just appeared (or type yes in the chat). Nothing has run yet."
    return "\n".join(ln for ln in out.splitlines() if not ln.strip().startswith("[ASK_USER]"))


def _in_thread(fn, done=None) -> None:
    def work():
        try:
            out = fn()
        except Exception as e:
            out = f"Something went wrong: {type(e).__name__}: {e}"
        if done:
            done(out)
    threading.Thread(target=work, daemon=True, name="skills-ui").start()


class ValuesDialog(QDialog):
    """Asks for a skill's values before it runs. Secret ones are typed hidden."""

    def __init__(self, sk, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Run '{sk.name}'")
        self.setStyleSheet(f"background: #060d14; color: {TEXT};")
        lay = QVBoxLayout(self)
        lay.addWidget(_lbl(sk.purpose or sk.name, 9, DIM))
        form = QFormLayout()
        self.fields = {}
        for p in sk.parameters:
            e = QLineEdit(p.default or "")
            e.setStyleSheet(_FIELD)
            e.setPlaceholderText(p.description or p.name)
            if p.sensitive:
                e.setEchoMode(QLineEdit.EchoMode.Password)
            form.addRow(_lbl(p.name), e)
            self.fields[p.name] = e
        lay.addLayout(form)
        if sk.needs_confirmation():
            lay.addWidget(_lbl("This skill has a step that cannot be undone. You will be asked to confirm on screen first.", 8, AMBER))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def values(self) -> dict:
        return {k: e.text() for k, e in self.fields.items() if e.text().strip()}


class SkillsPage(QWidget):
    def __init__(self, eng, parent=None):
        super().__init__(parent)
        self.eng = eng
        self._bridge = _Bridge()
        self._bridge.status_sig.connect(self._on_status)
        self._bridge.text_sig.connect(self._show_text)
        off = eng.on_status(lambda st: self._bridge.status_sig.emit(st))
        self.destroyed.connect(lambda *_: off())               # the settings page is rebuilt each time its tab opens
        self._build()
        self._on_status(eng.status())
        self._refresh_lists()

    # ── layout ─────────────────────────────────────────────────────────────
    def _build(self) -> None:
        lay = QVBoxLayout(self)
        lay.setSpacing(8)
        lay.addWidget(_lbl("Desktop Skills", 12, PRI, True))
        lay.addWidget(_lbl("Show JARVIS once how you do something in an app; it saves the steps as a skill and can do it "
                           "again with new values. Only clicks, keys, window and control names are noted — never password "
                           "fields, never JARVIS's own windows, no pictures. Stop anything at once with Ctrl+Alt+X.", 8, DIM))
        self.status = _lbl("", 9, TEXT)
        lay.addWidget(self.status)

        row = QHBoxLayout()
        self.task = QLineEdit()
        self.task.setPlaceholderText("What will you show me? (optional, e.g. 'save a note in Notepad')")
        self.task.setStyleSheet(_FIELD)
        row.addWidget(self.task, 1)
        self.b_start = _btn("● Start Teach Mode", True)
        self.b_finish = _btn("Finish && review")
        self.b_cancel = _btn("Cancel lesson")
        self.b_stop = _btn("■ Stop skill")
        for b in (self.b_start, self.b_finish, self.b_cancel, self.b_stop):
            row.addWidget(b)
        lay.addLayout(row)
        self.b_start.clicked.connect(self._start)
        self.b_finish.clicked.connect(lambda: self._call(self.eng.teach_stop, "Working out what you showed me…"))
        self.b_cancel.clicked.connect(lambda: self._show_text(self.eng.teach_cancel()))
        self.b_stop.clicked.connect(lambda: self._show_text(self.eng.stop()))

        lay.addWidget(_lbl("Draft / details", 9, PRI, True))
        self.text = QTextEdit()
        self.text.setReadOnly(True)
        self.text.setMinimumHeight(190)
        self.text.setStyleSheet(_FIELD + "font-family: Consolas, monospace; font-size: 9pt;")
        lay.addWidget(self.text, 1)
        row2 = QHBoxLayout()
        self.correction = QLineEdit()
        self.correction.setPlaceholderText("Correct the draft: 'rename parameter text to note', 'step 4 sends', 'remove step 3' …")
        self.correction.setStyleSheet(_FIELD)
        self.correction.returnPressed.connect(self._correct)
        row2.addWidget(self.correction, 1)
        self.b_correct = _btn("Apply")
        self.b_approve = _btn("✓ Approve && save", True)
        self.b_discard = _btn("Discard draft")
        for b in (self.b_correct, self.b_approve, self.b_discard):
            row2.addWidget(b)
        lay.addLayout(row2)
        self.b_correct.clicked.connect(self._correct)
        self.b_approve.clicked.connect(lambda: self._after(self.eng.approve()))
        self.b_discard.clicked.connect(lambda: self._after(self.eng.discard()))

        lay.addWidget(_lbl("Learned skills", 9, PRI, True))
        self.list = QListWidget()
        self.list.setMinimumHeight(110)
        self.list.setStyleSheet(_FIELD)
        self.list.itemSelectionChanged.connect(self._selected)
        lay.addWidget(self.list)
        row3 = QHBoxLayout()
        self.b_run = _btn("▶ Run…", True)
        self.b_review = _btn("Details")
        self.b_toggle = _btn("Disable")
        self.b_delete = _btn("Delete")
        for b in (self.b_run, self.b_review, self.b_toggle, self.b_delete):
            row3.addWidget(b)
        row3.addStretch(1)
        lay.addLayout(row3)
        self.b_run.clicked.connect(self._run)
        self.b_review.clicked.connect(lambda: self._sel() and self._show_text(self.eng.review(self._sel().name)))
        self.b_toggle.clicked.connect(self._toggle)
        self.b_delete.clicked.connect(self._delete)

    # ── helpers ────────────────────────────────────────────────────────────
    def _show_text(self, t: str) -> None:
        self.text.setPlainText(t or "")
        self._refresh_lists()

    def _after(self, t: str) -> None:
        self._show_text(t)
        self._on_status(self.eng.status())

    def _call(self, fn, busy: str = "") -> None:
        if busy:
            self.status.setText(busy)
        _in_thread(fn, lambda out: self._bridge.text_sig.emit(_friendly(out)))

    def _sel(self):
        it = self.list.currentItem()
        return self.eng.store.get(it.data(Qt.ItemDataRole.UserRole)) if it else None

    def _refresh_lists(self) -> None:
        cur = self.list.currentItem().data(Qt.ItemDataRole.UserRole) if self.list.currentItem() else None
        self.list.clear()
        for sk in self.eng.store.all():
            it = QListWidgetItem(f"{sk.name}  —  {sk.app_label}, v{sk.version}, {round(sk.confidence * 100)}%"
                                 + ("  ⚠ asks first" if sk.needs_confirmation() else "") + ("  (disabled)" if sk.status == "disabled" else ""))
            it.setData(Qt.ItemDataRole.UserRole, sk.id)
            self.list.addItem(it)
            if sk.id == cur:
                self.list.setCurrentItem(it)
        self._selected()

    def _selected(self) -> None:
        sk = self._sel()
        for b in (self.b_run, self.b_review, self.b_toggle, self.b_delete):
            b.setEnabled(sk is not None)
        if sk:
            self.b_toggle.setText("Enable" if sk.status == "disabled" else "Disable")

    def _on_status(self, st: dict) -> None:
        teaching, running, draft = st.get("teaching"), st.get("running"), st.get("draft")
        if teaching:
            s = f"● Teach Mode is recording{(' — ' + st['task']) if st.get('task') else ''} ({st.get('events', 0)} things seen). Finish with Ctrl+Alt+X."
            color = RED
        elif running:
            s, color = f"▶ Running '{running}'. {st.get('message', '')}", AMBER
        else:
            s, color = (st.get("message") or "Ready."), TEXT
        self.status.setText(s)
        self.status.setStyleSheet(f"color: {color}; background: transparent; border: none;")
        self.b_start.setEnabled(not teaching and not running)
        self.b_finish.setEnabled(bool(teaching))
        self.b_cancel.setEnabled(bool(teaching))
        self.b_stop.setEnabled(bool(running))
        for b in (self.b_correct, self.b_approve, self.b_discard):
            b.setEnabled(bool(draft) and not teaching)
        if draft and not teaching and not self.text.toPlainText().strip():
            self.text.setPlainText(self.eng.review())

    # ── actions ────────────────────────────────────────────────────────────
    def _start(self) -> None:
        msg = self.eng.teach_start(self.task.text().strip())
        self._show_text(msg)
        if "already" in msg and "teach anyway" in msg:
            self.b_start.setText("● Teach anyway")
            try:
                self.b_start.clicked.disconnect()
            except TypeError:
                pass
            self.b_start.clicked.connect(lambda: (self._show_text(self.eng.teach_start(self.task.text().strip(), force=True)),
                                                  self.b_start.setText("● Start Teach Mode")))

    def _correct(self) -> None:
        t = self.correction.text().strip()
        if not t:
            return
        self._show_text(self.eng.correct(t))
        self.correction.clear()

    def _run(self) -> None:
        sk = self._sel()
        if not sk:
            return
        vals = {}
        if sk.parameters:
            dlg = ValuesDialog(sk, self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            vals = dlg.values()
        self._call(lambda: self.eng.run(sk.name, vals), f"Starting '{sk.name}'…")

    def _toggle(self) -> None:
        sk = self._sel()
        if sk:
            self._after(self.eng.set_enabled(sk.name, sk.status == "disabled"))

    def _delete(self) -> None:
        sk = self._sel()
        if not sk:
            return
        from PyQt6.QtWidgets import QMessageBox
        if QMessageBox.question(self, "Delete skill", f"Delete the skill '{sk.name}'? Its last version is kept in the archive.") \
                == QMessageBox.StandardButton.Yes:
            self._after(self.eng.delete(sk.name))


class TeachPill(QWidget):
    """Visible only while Teach Mode records or a skill runs. Never takes part in a lesson (it is JARVIS's own window)."""

    def __init__(self, eng):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.eng = eng
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setStyleSheet("background: rgba(6,13,20,0.92); border: 1px solid #1d4a63; border-radius: 14px;")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 6, 4)
        self.label = _lbl("", 9, TEXT, True)
        self.label.setWordWrap(False)
        lay.addWidget(self.label)
        self.button = _btn("Finish")
        self.button.clicked.connect(self._press)
        lay.addWidget(self.button)
        self._mode = ""

    def _press(self) -> None:
        if self._mode == "teach":
            self.label.setText("Working out what you showed me…")
            _in_thread(self.eng.teach_stop, lambda out: self.eng._tell("Teach Mode", out.split("\n\n")[0]))
        else:
            self.eng.stop()

    def show_status(self, st: dict) -> None:
        if st.get("teaching"):
            self._mode = "teach"
            self.label.setText(f"● Teach Mode — watching ({st.get('events', 0)})   Ctrl+Alt+X to finish")
            self.label.setStyleSheet(f"color: {RED}; background: transparent; border: none;")
            self.button.setText("Finish")
        elif st.get("running"):
            self._mode = "run"
            self.label.setText(f"▶ Running '{st['running']}'   Ctrl+Alt+X or move the mouse to stop")
            self.label.setStyleSheet(f"color: {AMBER}; background: transparent; border: none;")
            self.button.setText("Stop")
        else:
            self._mode = ""
            self.hide()
            return
        self.adjustSize()
        scr = QGuiApplication.primaryScreen()
        if scr:
            g = scr.availableGeometry()
            self.move(g.x() + (g.width() - self.width()) // 2, g.y() + 6)
        self.show()


def install(eng) -> _Bridge:
    """Wire the engine into the running JARVIS window (the pill). Call on the Qt thread."""
    bridge = _Bridge()
    pill = TeachPill(eng)
    bridge.status_sig.connect(pill.show_status)
    eng.on_status(lambda st: bridge.status_sig.emit(st))
    bridge._pill = pill
    return bridge
