"""Presentation controller; all automation still runs through the existing session."""
from dataclasses import replace
import os
from time import monotonic, time
from math import ceil
from sqlite3 import Error as DatabaseError

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer
from PyQt6.QtGui import QAction, QDesktopServices
from PyQt6.QtCore import QUrl
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                             QLabel, QMenu, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget)

from core.emotion import chip
from core.presentation import Presentation, task_snapshot
from .canvas import CoreCanvas
from .hotkey import PressShortcut
from .notebook import Notebook
from .claude_skin import skin_for
from .preferences import CLAUDE_PRESETS, CORNERS, PALETTES, POWER, PRESETS, SHORTCUTS, STYLES, Preferences
from .ptt import PushToTalk


STYLE = '''QDialog, QWidget#ultimate_float, QWidget#ultimate_hud { background:#0b1622;color:#d4e5f1; }
QLabel {color:#d4e5f1;} QLabel#ultimate_state {color:#71e0ed;font-weight:600;}
QPushButton {background:#132738;color:#d9eaf4;border:1px solid #274556;border-radius:5px;padding:4px 8px;}
QPushButton:hover {border-color:#57d8ec;} QPushButton:disabled {color:#63788c;}
QProgressBar {background:#101d2b;border:0;border-radius:2px;} QProgressBar::chunk {background:#57cddb;}
QCheckBox, QRadioButton {color:#d4e5f1;spacing:7px;} QCheckBox:disabled {color:#63788c;}
QCheckBox::indicator {width:14px;height:14px;border:1px solid #3a5a6e;border-radius:3px;background:#101d2b;}
QCheckBox::indicator:checked {background:#57cddb;border-color:#57d8ec;}
QLineEdit, QPlainTextEdit, QTextEdit, QTextBrowser, QComboBox, QDateTimeEdit, QSpinBox, QListWidget, QListView,
QTreeView, QTableView {background:#101d2b;color:#d9eaf4;border:1px solid #274556;border-radius:4px;
  selection-background-color:#1d4a63;selection-color:#ffffff;}
QLineEdit, QComboBox, QDateTimeEdit, QSpinBox {padding:3px 6px;}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus, QDateTimeEdit:focus {border-color:#57d8ec;}
QLineEdit:disabled, QComboBox:disabled, QDateTimeEdit:disabled, QPlainTextEdit:disabled {color:#63788c;background:#0d1824;}
QComboBox QAbstractItemView {background:#101d2b;color:#d9eaf4;border:1px solid #274556;selection-background-color:#1d4a63;}
QListWidget::item {padding:3px 4px;} QListWidget::item:selected {background:#1d4a63;color:#ffffff;}
QGraphicsView {border:1px solid #274556;border-radius:4px;}'''


def plain(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _foreground_fills(screen):
    if os.name != "nt" or screen is None:
        return False
    try:
        import win32api
        import win32gui
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd or win32gui.GetClassName(hwnd) in {"Progman", "WorkerW", "Shell_TrayWnd"}:
            return False
        x1, y1, x2, y2 = win32gui.GetWindowRect(hwnd)
        mx1, my1, mx2, my2 = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, 2))["Monitor"]
        qt_bounds = screen.geometry()
        scale = screen.devicePixelRatio()
        device = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, 2)).get("Device", "")
        same_monitor = (device.casefold() == screen.name().casefold() if device and screen.name().startswith("\\\\.\\") else
                        (abs(qt_bounds.x() - mx1) < 12 and abs(qt_bounds.y() - my1) < 12
                         and abs(qt_bounds.width() * scale - (mx2 - mx1)) < 12))
        return same_monitor and x1 <= mx1 and y1 <= my1 and x2 >= mx2 and y2 >= my2
    except Exception:
        return False


class Panel(QObject):
    def __init__(self, window, button):
        super().__init__(window)
        self.window, self.button = window, button
        self.state = Presentation()
        self.state.connection = "connecting"
        self.prefs = Preferences.load()
        self.voice = PushToTalk()
        self.session = lambda: None
        self.submit = lambda take: False
        self.prepare = lambda: None
        self.cancel_backend = lambda task_id: False
        self.explain = None
        self.voice_timing = lambda: {}
        self._record_until = 0.
        self._notice = ""
        self._notice_until = 0.
        self._capture_hidden = False
        self._closed = False
        self._last_state = None
        self._task_id = None
        self._dialogs = {}
        self._due_alerts = ()
        self._reminder_popup = None
        container = window._center_container
        self.canvas = CoreCanvas(self.state, container)
        self.canvas.setGeometry(container.rect())
        self.canvas.stackUnder(window._chat_overlay)
        self.mini = None
        self.mini_core = None
        self.mini_mic = None
        self.hotkey = None
        self._hotkey_error = ""
        self._hotkey = ""
        self._last_hud = None
        self.hud = QWidget(window)
        self.hud.setObjectName("ultimate_hud")
        self.hud.setStyleSheet(STYLE)
        row = QHBoxLayout(self.hud)
        row.setContentsMargins(5, 0, 5, 2)
        self.info = plain("Voice starting")
        self.info.setObjectName("ultimate_state")
        self.info.setMinimumWidth(1)
        row.addWidget(self.info, 1)
        self.reminder_button = self._reminder_button()
        row.addWidget(self.reminder_button)
        self.progress = self._progress()
        row.addWidget(self.progress)
        self.mic = QPushButton("Hold to talk")
        self.mic.pressed.connect(self.begin)
        self.mic.released.connect(self.finish)
        row.addWidget(self.mic)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self.stop)
        row.addWidget(self.stop_button)
        bar = window.statusBar()
        # Without this the status bar keeps Windows' light default: a bright strip under the dark window.
        bar.setStyleSheet("QStatusBar {background:#04090e;color:#d4e5f1;border-top:1px solid #13283a;}"
                          " QStatusBar::item {border:none;}")
        bar.addPermanentWidget(self.hud, 1)
        menu = QMenu(button)
        for title, callback in (
            ("Experience settings", self.settings), ("Visual Intelligence Hub", self.visuals),
            ("Agents", self.agents),
            ("Your World", self.world), ("Notes & reminders", self.notes),
            ("Desktop Copilot & documents", self.copilot), ("Save a desktop background", self.wallpaper), ("Anywhere setup & status", self.anywhere),
            ("All settings & integrations", window._open_settings_hub), ("Performance & privacy", self.diagnostics), ("Take the tour", self.tour),
        ):
            menu.addAction(QAction(title, menu, triggered=callback))
        button.setMenu(menu)
        window.installEventFilter(self)
        container.installEventFilter(self)
        self.apply(self.prefs)
        self._tick_timer = QTimer(self, interval=150)
        self._tick_timer.timeout.connect(self.refresh)
        self._tick_timer.start()
        self._reminder_timer = QTimer(self, singleShot=True)
        self._reminder_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._reminder_timer.timeout.connect(self.remind)
        self._reminder_timer.start(0)

    def remind(self):
        if self._closed:
            return
        try:
            pending, deadline = Notebook().reminder_status(time())
        except (OSError, DatabaseError):
            self._reminder_timer.start(1500)
            return
        # Recheck wall time after resume or a clock change, even for a distant deadline.
        delay = 30_000 if deadline is None else max(1, min(30_000, ceil((deadline - time()) * 1000)))
        if pending and not self._input_desktop_available():
            self._due_alerts = ()
            self._sync_alert_buttons()
            if self._reminder_popup:
                self._reminder_popup.hide()
            self._reminder_timer.start(min(delay, 5000))
            return
        changed = pending != self._due_alerts
        self._due_alerts = pending
        if changed:
            self._sync_alert_buttons()
            if not pending:
                if self._reminder_popup:
                    self._reminder_popup.hide()
            elif (not self.window.isMinimized() or not self.prefs.floating
                  or (self._reminder_popup and self._reminder_popup.isVisible())):
                self._show_reminders()
        self._reminder_timer.start(delay)

    def _reminder_button(self):
        button = QPushButton()
        button.clicked.connect(self._open_due_reminders)
        button.hide()
        return button

    def _sync_alert_buttons(self):
        self.hud.setVisible(self.prefs.preset != "Original HUD" or self.prefs.push_to_talk or bool(self._due_alerts))
        for b in (self.reminder_button, getattr(self, "mini_due", None)):
            if b is None:
                continue
            b.setVisible(bool(self._due_alerts))
            if self._due_alerts:
                count = len(self._due_alerts)
                b.setText(f"{count} reminder{'s' if count != 1 else ''} due")
                b.setAccessibleName("Open due reminders")
                b.setToolTip(self._due_alerts[0][2])

    def _open_due_reminders(self):
        if self.window.isMinimized():
            self.restore()
        self._show_reminders()

    def _show_reminders(self):
        if not self._due_alerts:
            return
        if self._reminder_popup is None:
            msg = self._reminder_popup = QMessageBox(self.window)
            msg.setWindowTitle("Jarvis reminders")
            msg.setTextFormat(Qt.TextFormat.PlainText)
            msg.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self._ack_button = msg.addButton("Acknowledge", QMessageBox.ButtonRole.AcceptRole)
            self._notes_button = msg.addButton("Open notes", QMessageBox.ButtonRole.ActionRole)
            msg.addButton("Later", QMessageBox.ButtonRole.RejectRole)
            msg.buttonClicked.connect(self._reminder_action)
        self._reminder_popup.setText("Due now:\n" + "\n".join(title for _, _, title in self._due_alerts))
        self._reminder_popup.show()

    def _reminder_action(self, button):
        if button == self._ack_button:
            try:
                Notebook().acknowledge(self._due_alerts)
            except (OSError, DatabaseError):
                self.notify("Could not acknowledge the reminder. Please try again.")
            # The message box closes after buttonClicked. Show the next batch once it has closed.
            self._reminder_timer.start(0)
        elif button == self._notes_button:
            self.restore()
            self.notes()

    @staticmethod
    def _progress():
        bar = QProgressBar()
        bar.setFixedSize(62, 5)
        bar.setTextVisible(False)
        bar.hide()
        return bar

    def eventFilter(self, source, event):
        if source is self.window._center_container and event.type() == QEvent.Type.Resize:
            self.canvas.setGeometry(source.rect())
            self.canvas.set_safe_insets(self.window.hud._safe_top, self.window.hud._safe_bot)
        if source is self.window and event.type() in (QEvent.Type.WindowStateChange, QEvent.Type.Show, QEvent.Type.Hide):
            QTimer.singleShot(0, self.refresh)
        return False

    def apply(self, prefs):
        self.prefs = prefs
        requested = prefs.shortcut if prefs.push_to_talk else ""
        if requested != self._hotkey or (requested and self._hotkey_error):
            if self.hotkey is None and requested:
                self.hotkey = PressShortcut(self.window, self.begin, self.finish, self.abort)
                QApplication.instance().installNativeEventFilter(self.hotkey)
            if self.hotkey is not None:
                if requested:
                    self._hotkey_error = self.hotkey.register(requested)
                else:
                    self.hotkey.close()
                    self._hotkey_error = ""
            self._hotkey = requested
        self.state.push_mode = prefs.push_to_talk
        self.mic.setVisible(prefs.push_to_talk)
        old = prefs.preset == "Original HUD"
        claude = prefs.preset in CLAUDE_PRESETS
        self.window.hud.setVisible(old)
        self.canvas.setVisible(not old and not claude)
        skin_for(self.window).set(("dark" if prefs.preset.endswith("Dark") else "light") if claude else None)
        self._sync_alert_buttons()
        self.canvas.configure(prefs)
        if self.mini is not None:
            self._destroy_mini()
        self.refresh()
        if hasattr(self, "button"):
            self.button.setAccessibleDescription("First visit: Take the tour" if not prefs.tour_seen else "Jarvis Ultimate features")

    def _make_mini(self):
        flags = Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowDoesNotAcceptFocus
        if self.prefs.topmost:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        mini = self.mini = QWidget(self.window, flags)
        mini.setObjectName("ultimate_float")
        mini.setWindowTitle("Jarvis floating assistant")
        mini.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        mini.setStyleSheet(STYLE)
        main = QHBoxLayout(mini)
        main.setContentsMargins(7, 4, 8, 4)
        self.mini_core = CoreCanvas(self.state, mini, compact=True)
        self.mini_core.setFixedSize(65, 63)
        self.mini_core.configure(self.prefs)
        main.addWidget(self.mini_core)
        body = QVBoxLayout()
        self.mini_info = plain()
        self.mini_info.setObjectName("ultimate_state")
        self.mini_info.setFixedWidth(286)
        body.addWidget(self.mini_info)
        self.mini_progress = self._progress()
        self.mini_progress.setFixedWidth(280)
        body.addWidget(self.mini_progress)
        keys = QHBoxLayout()
        self.mini_mic = QPushButton("Talk")
        self.mini_mic.setToolTip("Hold to record, release to send")
        self.mini_mic.pressed.connect(self.begin)
        self.mini_mic.released.connect(self.finish)
        keys.addWidget(self.mini_mic)
        self.mini_mute = QPushButton("Mute")
        self.mini_mute.clicked.connect(self.window._toggle_mute)
        keys.addWidget(self.mini_mute)
        self.mini_due = self._reminder_button()
        body.addWidget(self.mini_due)
        self._sync_alert_buttons()
        for text, fn in (("Stop", self.stop), ("Open", self.restore), ("Hide", self.hide_mini)):
            button = QPushButton(text)
            button.clicked.connect(fn)
            keys.addWidget(button)
        body.addLayout(keys)
        main.addLayout(body)
        mini.adjustSize()
        return mini

    def _destroy_mini(self):
        self.mini.close()
        self.mini.deleteLater()
        self.mini = self.mini_core = self.mini_mic = None
        self.mini_due = None

    def hide_mini(self):
        prefs = replace(self.prefs, floating=False)
        try:
            prefs.save()
        except OSError:
            pass
        self.apply(prefs)

    def restore(self):
        self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def _sync_mini(self, screen):
        mini = self.mini or self._make_mini()
        bounds = screen.availableGeometry()
        x = bounds.right() - mini.width() - 16 if self.prefs.corner.endswith("right") else bounds.left() + 16
        y = bounds.bottom() - mini.height() - 16 if self.prefs.corner.startswith("Bottom") else bounds.top() + 16
        if not mini.isVisible():
            mini.move(max(bounds.left(), x), max(bounds.top(), y))
            mini.show()

    def refresh(self):
        if self._closed:
            return
        task, recovering = task_snapshot()
        self.state.muted = self.window._muted
        now = monotonic()
        if self.state.recording and (now >= self._record_until or self.state.muted or self.session() is None):
            self.abort()
            self.notify("Recording discarded: stopped, disconnected, or reached 12 seconds.")
        if task and task.status in {"FAILED", "VERIFICATION_REQUIRED"} and (not self._last_state or self._last_state[1] != task):
            self.state._error_until = now + 4
        state = self.state.state(task, recovering)
        detail = state.title()
        if self.state.recording:
            detail = "Recording · release to send"
        elif self.state.muted and state in {"IDLE", "DISCONNECTED"}:
            detail += " · Mic muted"
        mood, strength = self.state.emotion
        if mood != "neutral" and strength:
            detail += " · " + chip(mood)[1]
        if self._hotkey_error:
            detail += " · " + self._hotkey_error
        if now < self._notice_until:
            detail += " · " + self._notice
        self._task_id = None
        if task:
            detail += f"   |   {task.goal} · {task.status.replace('_', ' ').title()} · {task.step}"
            if task.app:
                detail += f" · App: {task.app}"
            detail += f" · Step check: {task.verification}"
            if task.status in {"RUNNING", "WAITING_CONFIRMATION"}:
                self._task_id = task.id
        if (detail, self.hud.width()) != self._last_hud:
            self._last_hud = (detail, self.hud.width())
            self.info.setText(self.info.fontMetrics().elidedText(detail, Qt.TextElideMode.ElideRight,
                                                                  max(180, self.hud.width() - 210)))
            self.info.setToolTip(detail)
        self._set_progress(self.progress, task)
        self.mic.setEnabled(not self.state.muted)
        screen = self.window.screen() or QApplication.primaryScreen()
        if self.prefs.floating and self.window.isMinimized() and not self._capture_hidden and screen and not _foreground_fills(screen):
            self._sync_mini(screen)
            compact = detail
            if task and now >= self._notice_until and not self._hotkey_error and not self.state.recording:
                if state == "EXECUTING":
                    mins, secs = divmod(max(0, int(now - task.started_at)), 60)
                    compact = f"{task.finished}/{task.total} done · {mins}:{secs:02d} · {task.step or task.goal}"
                elif task.status == "WAITING_CONFIRMATION" and state != "SPEAKING":
                    compact = f"Approval needed · {task.step or task.goal}"
            self.mini_info.setText(self.mini_info.fontMetrics().elidedText(compact, Qt.TextElideMode.ElideRight, 280))
            self.mini_info.setToolTip(detail)
            self._set_progress(self.mini_progress, task)
            self.mini_mic.setEnabled(self.prefs.push_to_talk and not self.state.muted)
            self.mini_mute.setText("Unmute" if self.state.muted else "Mute")
        elif self.mini is not None:
            self.mini.hide()
        self.canvas.pace()
        legacy = self.window.hud
        legacy_on = legacy.isVisible() and not self.window.isMinimized()
        if legacy_on and not legacy._tmr.isActive():
            legacy._tmr.start(16)
        elif not legacy_on and legacy._tmr.isActive():
            legacy._tmr.stop()
        signature = (state, task, mood, strength)
        if signature != self._last_state:
            self._last_state = signature
            self.canvas.update()
            if self.mini_core is not None:
                self.mini_core.update()

    @staticmethod
    def _set_progress(bar, task):
        bar.setVisible(bool(task and task.total))
        if task and task.total:
            bar.setRange(0, task.total)
            bar.setValue(task.finished)
            bar.setToolTip(f"{task.finished} of {task.total} steps succeeded")

    def notify(self, text):
        self._notice, self._notice_until = text, monotonic() + 6

    def begin(self):
        if not self.prefs.push_to_talk or self.window._muted or self.state.recording:
            return False
        if not self._input_desktop_available() or not self.voice.begin(self.session()):
            self.notify("Voice is not connected or ready yet.")
            return False
        self.state.recording = True
        self._record_until = monotonic() + 12
        self.prepare()
        self.refresh()
        return True

    @staticmethod
    def _input_desktop_available():
        if os.name != "nt":
            return True
        from anywhere.desktop import desktop_state
        return desktop_state() == "online"

    def finish(self):
        take = self.voice.finish()
        self.state.recording = False
        if take is None:
            return
        if self.window._muted or not self.prefs.push_to_talk or not self._input_desktop_available() or take.expired or len(take.pcm) < 1600 or not self.submit(take):
            self.voice.sent(take)
            self.notify("Recording was not sent. Check the microphone and voice connection.")
        else:
            self.notify("Recording released for processing.")
        self.refresh()

    def abort(self):
        self.voice.cancel()
        self.state.recording = False

    def stop(self):
        self.abort()
        requested = self.cancel_backend(self._task_id)
        self.window._do_interrupt()
        self.notify("Stop requested; an in-progress action may already have run." if requested else "Interrupted voice or response.")
        self.refresh()

    def close(self):
        self._closed = True
        self._tick_timer.stop()
        self._reminder_timer.stop()
        if self.hotkey is not None:
            self.hotkey.close()
            QApplication.instance().removeNativeEventFilter(self.hotkey)
        if self.mini is not None:
            self._destroy_mini()

    def settings(self):
        d = QDialog(self.window)
        d.setWindowTitle("Jarvis Ultimate · Experience")
        d.setMinimumWidth(460)
        d.setStyleSheet(STYLE)
        layout = QFormLayout(d)
        base = self.prefs
        choices = {}
        for field, name, options in (("preset", "Core appearance", PRESETS), ("palette", "Accent theme", PALETTES),
                                     ("power", "Animation quality", POWER), ("style", "Answer style", STYLES),
                                     ("corner", "Floating position", CORNERS),
                                     ("shortcut", "Global shortcut", SHORTCUTS)):
            combo = QComboBox()
            combo.addItems(options)
            combo.setCurrentText(getattr(base, field))
            layout.addRow(name, combo)
            choices[field] = combo.currentText
        for field, text in (("background", "Show atmospheric background"), ("floating", "Show assistant when minimized"),
                            ("topmost", "Keep floating assistant on top"), ("push_to_talk", "Enable hold-to-talk voice"),
                            ("briefing", "Enable local daily briefing")):
            check = QCheckBox(text)
            check.setChecked(getattr(base, field))
            layout.addRow(check)
            choices[field] = check.isChecked
        hint = plain("Hold-to-talk pauses continuous desktop listening and wake-word capture. The shortcut is reserved while enabled. Voice uses a new answer style the next time it reconnects. Use All settings for voice, audio devices, models, memory and integrations.")
        hint.setWordWrap(True)
        layout.addRow(hint)
        links = QPushButton("Open all settings")
        links.clicked.connect(lambda: (d.reject(), self.window._open_settings_hub()))
        layout.addRow(links)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(d.accept)
        buttons.rejected.connect(d.reject)
        layout.addRow(buttons)
        if d.exec():
            new = replace(base, **{key: read() for key, read in choices.items()})
            try:
                new.save()
            except OSError as exc:
                QMessageBox.warning(d, "Settings not saved", str(exc))
                return
            self.apply(new)
            if self._hotkey_error:
                QMessageBox.information(d, "Shortcut unavailable", self._hotkey_error + " The on-screen Hold to talk button still works.")

    def dialog(self, key, make):
        if key not in self._dialogs:
            self._dialogs[key] = make(self.window)
        dialog = self._dialogs[key]
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def visuals(self):
        from .visuals import VisualHub
        self.dialog("visuals", VisualHub)

    def agents(self):
        from .agents import AgentCenter
        self.dialog("agents", lambda parent: AgentCenter(self, parent))

    def world(self):
        from .productivity import World
        self.dialog("world", World).refresh(self.prefs.briefing)

    def notes(self):
        from .productivity import Notes
        new = "notes" not in self._dialogs
        dialog = self.dialog("notes", Notes)
        if new:
            dialog.changed.connect(self._notes_changed)
        dialog.refresh()

    def _notes_changed(self):
        self._reminder_timer.start(0)
        world = self._dialogs.get("world")
        if world:
            world.cached = (None, [])
            if world.isVisible():
                world.refresh(self.prefs.briefing)

    def copilot(self):
        from .copilot import Copilot
        if self.explain is None:
            self.notify("Finish Jarvis setup before using Desktop Copilot.")
            return
        self.dialog("copilot", lambda parent: Copilot(parent, self.explain)).refresh()

    def anywhere(self):
        from .mobile import Mobile
        self.dialog("mobile", Mobile).refresh()

    def diagnostics(self):
        from .diagnostics import Diagnostics
        self.dialog("diagnostics", lambda parent: Diagnostics(parent, self)).refresh()

    def wallpaper(self):
        from PyQt6.QtWidgets import QFileDialog
        from .wallpaper import save_background
        path, _ = QFileDialog.getSaveFileName(self.window, "Save a static Jarvis desktop background", "Jarvis Background.png", "PNG (*.png)")
        if path:
            if save_background(path, self.prefs):
                if os.name == "nt" and QMessageBox.question(self.window, "Background saved", "Open Windows background settings to choose it?") == QMessageBox.StandardButton.Yes:
                    QDesktopServices.openUrl(QUrl("ms-settings:personalization-background"))
            else:
                self.notify("Could not save the background.")

    def tour(self):
        QMessageBox.information(self.window, "Welcome to Jarvis Ultimate",
            "1 · The animated core shows the actual assistant state.\n"
            "2 · Use the composer or enable Hold to talk in Experience settings.\n"
            "3 · Enable the mini assistant if you want controls while minimized.\n"
            "4 · Check task progress along the bottom; Stop requests cancellation.\n"
            "5 · Open Visual Intelligence Hub to make an editable diagram or chart.\n"
            "6 · Anywhere setup explains how to authorize your Android phone.\n"
            "7 · Read an approved window only when you choose to. Original HUD is always available.")
        if not self.prefs.tour_seen:
            prefs = replace(self.prefs, tour_seen=True)
            try:
                prefs.save()
                self.prefs = prefs
            except OSError:
                pass
