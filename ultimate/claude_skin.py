"""Claude-style skin, an optional Ultimate preset ("Claude style · Light" / "· Dark").

Warm neutral colours, a centred reading column, user messages in soft bubbles and answers as plain serif text, a
rounded composer card with an orange send button, and a quiet sidebar (chats and settings; no telemetry or HUD).

The existing widgets set their colours inline when they are built. This skin sets one stylesheet on each JARVIS
window, puts every inline stylesheet aside while it is on (also for widgets created later: new messages, dialogs,
menus), hides the HUD-only parts, and puts everything back exactly as it was when it is switched off.
Only the look changes: every button, shortcut and feature is the same widget doing the same thing.
"""
from __future__ import annotations

import sys

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget

PALETTES = {
    "light": dict(bg="#FAF9F5", side="#F5F4ED", surface="#FFFFFF", bubble="#F0EEE6", border="#E8E6DC",
                  strong="#D6D3C8", text="#1F1E1D", text2="#5E5D59", text3="#8C8A83", accent="#C96442",
                  accent_hover="#B4552F", select="#EBC9BB", code="#F5F4ED"),
    "dark": dict(bg="#262624", side="#1F1E1D", surface="#30302E", bubble="#3A3936", border="#3E3D39",
                 strong="#55534D", text="#F5F4EE", text2="#C3C1B8", text3="#9C9A92", accent="#D97757",
                 accent_hover="#E58C6E", select="#6B3D2E", code="#1F1E1D"),
}
COLUMN = 760                       # reading-column width, like a centred chat page

QSS = """
QWidget {{ color: {text}; font-family: "Segoe UI"; selection-background-color: {select}; selection-color: {text}; }}
QMainWindow, QDialog, QMessageBox, QWidget#claude_central, _CenterOverlayContainer {{ background: {bg}; }}
QLabel {{ background: transparent; color: {text}; }}
QToolTip {{ background: {text}; color: {bg}; border: none; padding: 4px 7px; }}

QWidget#claude_header {{ background: {bg}; border: none; border-bottom: 1px solid {border}; }}
QWidget#claude_header QLabel {{ color: {text}; font-size: 11pt; font-weight: 600; letter-spacing: 0px; }}
QWidget#claude_footer {{ background: {bg}; border: none; border-top: 1px solid {border}; }}
QWidget#claude_footer QLabel {{ color: {text3}; font-size: 8pt; letter-spacing: 0px; }}

SidebarWidget {{ background: {side}; border: none; border-right: 1px solid {border}; }}
SidebarWidget QLabel {{ color: {text2}; font-size: 8pt; letter-spacing: 0px; }}
SidebarWidget QPushButton {{ background: transparent; color: {text}; border: none; border-radius: 8px;
    text-align: left; padding: 6px 10px; font-size: 9pt; }}
SidebarWidget QPushButton:hover {{ background: {bubble}; }}
SidebarWidget QLineEdit {{ background: {surface}; color: {text}; border: 1px solid {border}; border-radius: 8px;
    padding: 4px 9px; }}
QFrame#threadCard {{ background: {bubble}; border: none; border-radius: 8px; }}

QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget#qt_scrollarea_viewport, QScrollArea > QWidget#qt_scrollarea_viewport > QWidget {{
    background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; border: none; }}
QScrollBar::handle:vertical {{ background: {strong}; border-radius: 4px; min-height: 28px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; border: none; }}
QScrollBar:horizontal {{ background: transparent; height: 8px; border: none; }}
QScrollBar::handle:horizontal {{ background: {strong}; border-radius: 4px; }}

ChatAreaWidget QLabel {{ color: {text3}; font-size: 8pt; letter-spacing: 0px; }}
ChatMessageWidget {{ background: transparent; border: none; margin: 0; }}
ChatMessageWidget[role="user"] {{ background: {bubble}; border-radius: 18px; margin-left: 140px; }}
ChatMessageWidget[role="system"] {{ border: 1px solid {border}; border-radius: 12px; margin: 0 48px; }}
ChatMessageWidget QTextEdit {{ background: transparent; border: none; color: {text};
    font-family: Georgia, "Cambria", serif; font-size: 11pt; }}
ChatMessageWidget[role="user"] QTextEdit {{ font-family: "Segoe UI"; font-size: 10pt; }}
ChatMessageWidget QPushButton {{ background: transparent; color: {text3}; border: none; border-radius: 6px;
    padding: 2px 7px; font-size: 8pt; }}
ChatMessageWidget QPushButton:hover {{ background: {bubble}; color: {text}; }}
CodeBlockWidget {{ background: {code}; border: 1px solid {border}; border-radius: 10px; }}
CodeBlockWidget QLabel {{ color: {text3}; font-size: 8pt; }}
CodeBlockWidget QTextEdit {{ background: transparent; border: none; color: {text}; font-family: Consolas;
    font-size: 9pt; }}

MessageComposer {{ background: {surface}; border: 1px solid {strong}; border-radius: 20px; margin: 0 0 14px 0; }}
MessageComposer QTextEdit {{ background: transparent; border: none; color: {text}; font-size: 10pt;
    padding: 4px 4px; }}
MessageComposer QPushButton {{ background: transparent; color: {text2}; border: 1px solid {border};
    border-radius: 16px; padding: 0; }}
MessageComposer QPushButton:hover {{ background: {bubble}; color: {text}; }}
QPushButton#claude_send {{ background: {accent}; color: #ffffff; border: none; border-radius: 10px; }}
QPushButton#claude_send:hover {{ background: {accent_hover}; }}
MessageComposer QLabel {{ color: {text3}; font-size: 8pt; letter-spacing: 0px; }}

QPushButton {{ background: {surface}; color: {text}; border: 1px solid {border}; border-radius: 8px;
    padding: 4px 11px; }}
QPushButton:hover {{ background: {bubble}; border-color: {strong}; }}
QPushButton:checked {{ background: {bubble}; border-color: {accent}; }}
QPushButton:disabled {{ color: {text3}; }}
QPushButton#claude_icon {{ background: transparent; border: none; border-radius: 6px; padding: 0; text-align: center; }}
QPushButton#claude_icon:hover, QPushButton#claude_icon:checked {{ background: {bubble}; }}
QLineEdit, QPlainTextEdit, QTextEdit, QTextBrowser, QComboBox, QSpinBox, QDoubleSpinBox, QDateTimeEdit,
QListWidget, QListView, QTreeView, QTableView, QTableWidget {{ background: {surface}; color: {text};
    border: 1px solid {border}; border-radius: 8px; padding: 3px 6px; }}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{ border-color: {accent}; }}
QComboBox QAbstractItemView {{ background: {surface}; color: {text}; border: 1px solid {border};
    selection-background-color: {bubble}; selection-color: {text}; }}
QListWidget::item:selected, QListView::item:selected {{ background: {bubble}; color: {text}; }}
QCheckBox, QRadioButton {{ color: {text}; spacing: 7px; background: transparent; }}
QCheckBox::indicator {{ width: 15px; height: 15px; border: 1px solid {strong}; border-radius: 4px;
    background: {surface}; }}
QCheckBox::indicator:checked {{ background: {accent}; border-color: {accent}; }}
QSlider::groove:horizontal {{ height: 4px; background: {border}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {accent}; width: 14px; margin: -6px 0; border-radius: 7px; }}
QProgressBar {{ background: {border}; border: 0; border-radius: 2px; }}
QProgressBar::chunk {{ background: {accent}; border-radius: 2px; }}
QTabWidget::pane {{ border: 1px solid {border}; border-radius: 8px; }}
QTabBar::tab {{ background: transparent; color: {text2}; padding: 6px 12px; border: none; }}
QTabBar::tab:selected {{ color: {text}; border-bottom: 2px solid {accent}; }}
QSplitter::handle {{ background: {border}; }}
QStatusBar {{ background: {bg}; color: {text2}; border-top: 1px solid {border}; }}
QStatusBar::item {{ border: none; }}
QStatusBar QLabel {{ color: {text2}; }}
QMenu {{ background: {surface}; color: {text}; border: 1px solid {border}; border-radius: 10px; padding: 5px; }}
QMenu::item {{ padding: 6px 16px; border-radius: 6px; }}
QMenu::item:selected {{ background: {bubble}; }}
QMenu::separator {{ height: 1px; background: {border}; margin: 4px 8px; }}
QGroupBox {{ border: 1px solid {border}; border-radius: 10px; margin-top: 10px; padding-top: 8px; }}
QGroupBox::title {{ color: {text2}; subcontrol-origin: margin; left: 10px; }}
"""


def stylesheet(variant: str) -> str:
    return QSS.format(**PALETTES[variant])


def _alive(w) -> bool:
    try:
        w.objectName()
        return True
    except RuntimeError:                       # the C++ widget is gone
        return False


class _Saved:
    """Original values, one per C++ widget. While Qt is still building a dialog, PyQt hands an event filter a
    temporary Python wrapper that stops working once the dialog is built, so entries are keyed by the C++ address
    and re-wrapped when restoring. An entry goes when its widget is destroyed (a new one may reuse the address)."""

    def __init__(self):
        self._d: dict[int, object] = {}

    def __contains__(self, w) -> bool:
        return sip.unwrapinstance(w) in self._d

    def keep(self, w, value=None) -> bool:
        key = sip.unwrapinstance(w)
        if key in self._d:
            return False
        self._d[key] = value
        w.destroyed.connect(lambda _=None, k=key: self._d.pop(k, None))
        return True

    def items(self) -> list[tuple]:
        return [(sip.wrapinstance(k, QWidget), v) for k, v in list(self._d.items())]

    def clear(self) -> None:
        self._d.clear()


class ClaudeSkin(QObject):
    """One per main window. set(variant) turns it on (or switches light/dark); set(None) puts everything back."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.variant: str | None = None
        self._sheets = _Saved()                        # inline stylesheets put aside, to restore
        self._owners = _Saved()                        # windows whose own stylesheet we replaced -> their original
        self._hidden = _Saved()                        # widgets we hid
        self._names = _Saved()                         # objectNames we set -> original
        self._margins = None
        self._busy = False

    # ── switching ───────────────────────────────────────────────────────────────────────────────────────────────
    def set(self, variant: str | None) -> None:
        if variant == self.variant:
            return
        if variant is None:
            self._remove()
            return
        first = self.variant is None
        self.variant = variant
        if first:
            self._mark()
            QApplication.instance().installEventFilter(self)
            self.window._chat_overlay.installEventFilter(self)
            lay = self.window._chat_overlay.layout()
            m = lay.contentsMargins()
            self._margins = (m.left(), m.top(), m.right(), m.bottom())
        sheet = stylesheet(variant)
        for tl in self._top_levels():
            self._own(tl, sheet)
        for w in self.window.findChildren(QWidget):
            self._strip(w)
        if first:
            self._layout()
        self._center()

    def _remove(self) -> None:
        QApplication.instance().removeEventFilter(self)
        if _alive(self.window._chat_overlay):
            self.window._chat_overlay.removeEventFilter(self)
        self.variant = None
        self._busy = True
        try:
            for w, sheet in self._sheets.items() + self._owners.items():
                w.setStyleSheet(sheet)
            for w, name in self._names.items():
                w.setObjectName(name)
            for w, _ in self._hidden.items():
                w.setVisible(True)
            if self._margins and _alive(self.window._chat_overlay):
                self.window._chat_overlay.layout().setContentsMargins(*self._margins)
        finally:
            self._busy = False
        self._sheets.clear(); self._owners.clear(); self._names.clear(); self._hidden.clear()

    # ── what changes ────────────────────────────────────────────────────────────────────────────────────────────
    def _mark(self) -> None:
        win = self.window
        named = [(win.centralWidget(), "claude_central"), (win._title_lbl.parentWidget(), "claude_header"),
                 (win._composer._send_btn, "claude_send"), (getattr(win, "_footer", None), "claude_footer"),
                 (win._drawer_btn, "claude_icon"), (win._sidebar._collapse_btn, "claude_icon")]
        for w, name in named:
            if w is not None:
                self._names.keep(w, w.objectName())
                w.setObjectName(name)
        for w in (win.centralWidget(), win._center_container, win._sidebar):
            w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

    def _layout(self) -> None:
        """Hide what belongs to the HUD look: scan line, subtitle, clock, telemetry, session banner, name labels."""
        win = self.window
        hide = [getattr(win, n, None) for n in ("_scan_rule", "_sub_lbl", "_clock_lbl", "_date_lbl")]
        badge = win._title_lbl.parentWidget().layout().itemAt(0)          # the version badge left of the title
        if badge is not None and isinstance(badge.widget(), QLabel):
            hide.append(badge.widget())
        side = win._sidebar
        protocol = getattr(sys.modules.get(type(win).__module__), "APP_PROTOCOL", None)   # "LIII" next to the name
        hide += [b for b in (side._bar_cpu, side._bar_mem, side._bar_net, side._bar_gpu, side._bar_tmp)]
        for lbl in side.findChildren(QLabel):
            if lbl.text() in ("◈", "SYSTEM TELEMETRY", protocol):
                hide.append(lbl)
        for f in side.findChildren(QFrame):
            if f.frameShape() == QFrame.Shape.HLine:
                hide.append(f)
        top = win._chat_area.layout().itemAt(0)
        if top is not None and top.layout() is not None:
            for i in range(top.layout().count()):
                w = top.layout().itemAt(i).widget()
                if w is not None and w is not win._chat_area._live_badge and w is not win._chat_area._mood_badge:
                    hide.append(w)
        for msg in win._chat_area._message_widgets:
            hide += self._message_labels(msg)
        for w in hide:
            self._hide(w)

    def _hide(self, w) -> None:
        if w is not None and _alive(w) and w.isVisibleTo(w.parentWidget() or w) and self._hidden.keep(w):
            w.setVisible(False)

    @staticmethod
    def _message_labels(msg) -> list:
        """The YOU / JARVIS name and the time stamp (direct children of the card, not inside code blocks)."""
        return [c for c in msg.findChildren(QLabel, options=Qt.FindChildOption.FindDirectChildrenOnly)]

    def _center(self) -> None:
        """A centred reading column, like a chat page: side margins grow with the window."""
        ov = self.window._chat_overlay
        if self._margins is None:
            return
        side = max(16, (ov.width() - COLUMN) // 2)
        ov.layout().setContentsMargins(side, 4, side, 2)

    # ── keeping it on for widgets made later ────────────────────────────────────────────────────────────────────
    def _top_levels(self) -> list[QWidget]:
        out = [self.window]
        for w in QApplication.topLevelWidgets():
            if w is not self.window and self._belongs(w):
                out.append(w)
        return out

    def _belongs(self, w) -> bool:
        p = w
        while p is not None:
            if p is self.window:
                return True
            p = p.parentWidget()
        return False

    def _own(self, tl, sheet) -> None:
        self._owners.keep(tl, tl.styleSheet())
        if tl.styleSheet() != sheet:
            self._busy = True
            try:
                tl.setStyleSheet(sheet)
            finally:
                self._busy = False

    def _strip(self, w) -> None:
        if w in self._owners or not w.styleSheet():
            return
        self._sheets.keep(w, w.styleSheet())
        self._busy = True
        try:
            w.setStyleSheet("")
        finally:
            self._busy = False

    def eventFilter(self, obj, event):
        t = event.type()
        if self.variant is None or self._busy:
            return False
        if obj is self.window._chat_overlay and t == QEvent.Type.Resize:
            self._center()
            return False
        if t in (QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.Show) and isinstance(obj, QWidget):
            if not self._belongs(obj):
                return False
            tl = obj.window()
            if tl is not self.window and tl not in self._owners:
                self._own(tl, stylesheet(self.variant))          # a dialog / menu / message box opened from JARVIS
            if obj is not tl:
                self._strip(obj)
            if t == QEvent.Type.Show and obj in self._hidden:        # e.g. expanding the sidebar shows telemetry
                QTimer.singleShot(0, lambda w=obj: self.variant and _alive(w) and w.hide())
            if t == QEvent.Type.Show and type(obj).__name__ == "ChatMessageWidget":
                for lbl in self._message_labels(obj):
                    self._hide(lbl)
        return False


def skin_for(window) -> ClaudeSkin:
    skin = getattr(window, "_claude_skin", None)
    if skin is None:
        skin = window._claude_skin = ClaudeSkin(window)
    return skin
