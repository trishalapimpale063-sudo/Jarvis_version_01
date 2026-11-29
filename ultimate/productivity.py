"""Qt forms for the local notebook and opted-in briefing."""
from datetime import date
from sqlite3 import Error as DatabaseError

from PyQt6.QtCore import QDateTime, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QDateTimeEdit, QDialog, QFormLayout, QHBoxLayout, QLineEdit, QListWidget,
                             QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout)
from .notebook import KINDS, Notebook
from .panel import STYLE, plain


class Notes(QDialog):
    changed = pyqtSignal()

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Jarvis Ultimate · Notes & reminders")
        self.setStyleSheet(STYLE)
        self.resize(740, 540)
        self.db = Notebook()
        self.current = None
        lay = QVBoxLayout(self)
        lay.addWidget(plain("Stored on this laptop. Reminder alerts appear while Jarvis is running."))
        self.search = QLineEdit()
        self.search.setMaxLength(100)
        self.search.setPlaceholderText("Search titles, notes or categories")
        lay.addWidget(self.search)
        self._search_timer = QTimer(self, interval=180, singleShot=True)
        self.search.textChanged.connect(lambda _: self._search_timer.start())
        self._search_timer.timeout.connect(self.refresh)
        split = QHBoxLayout()
        lay.addLayout(split, 1)
        self.list = QListWidget()
        self.list.currentItemChanged.connect(self._selected)
        split.addWidget(self.list, 1)
        fields = QFormLayout()
        split.addLayout(fields, 2)
        self.kind = QComboBox()
        self.kind.addItems(KINDS)
        fields.addRow("Kind", self.kind)
        self.title = QLineEdit()
        self.title.setMaxLength(100)
        fields.addRow("Title", self.title)
        self.category = QLineEdit()
        self.category.setMaxLength(50)
        fields.addRow("Category", self.category)
        self.body = QPlainTextEdit()
        fields.addRow("Details", self.body)
        self.due_at = QDateTimeEdit(QDateTime.currentDateTime().addSecs(3600))
        self.due_at.setCalendarPopup(True)
        self.kind.currentTextChanged.connect(lambda text: self.due_at.setEnabled(text == "Reminder"))
        fields.addRow("Reminder time", self.due_at)
        self.done = QCheckBox("Completed")
        fields.addRow(self.done)
        row = QHBoxLayout()
        for label, action in (("New", self.new), ("Save", self.save), ("Delete", self.delete)):
            button = QPushButton(label)
            button.clicked.connect(action)
            row.addWidget(button)
        lay.addLayout(row)
        self.status = plain()
        lay.addWidget(self.status)
        self.new()

    def refresh(self, selected=None):
        selected = selected or (self.current and self.current['id'])
        try:
            rows = self.db.items(self.search.text())
        except (OSError, DatabaseError):
            self.status.setText("Notebook unavailable. The file has been left untouched.")
            return
        self.list.clear()
        for entry in rows:
            item = QListWidgetItem(('✓  ' if entry['done'] else '') + entry['title'])
            item.setData(Qt.ItemDataRole.UserRole, entry)
            self.list.addItem(item)
            if entry['id'] == selected:
                self.list.setCurrentItem(item)

    def _selected(self, current, _previous):
        if current is None:
            return
        self.current = row = current.data(Qt.ItemDataRole.UserRole)
        self.kind.setCurrentText(row['kind'])
        self.title.setText(row['title'])
        self.category.setText(row['category'])
        self.body.setPlainText(row['body'])
        self.done.setChecked(bool(row['done']))
        self.due_at.setDateTime(QDateTime.fromSecsSinceEpoch(int(row['due'])) if row['due'] else QDateTime.currentDateTime().addSecs(3600))

    def new(self):
        self.list.setCurrentRow(-1)
        self.current = None
        self.kind.setCurrentIndex(0)
        self.title.clear()
        self.category.clear()
        self.body.clear()
        self.done.setChecked(False)
        self.due_at.setDateTime(QDateTime.currentDateTime().addSecs(3600))
        self.due_at.setEnabled(False)
        self.title.setFocus()

    def save(self):
        try:
            row = self.current or {}
            id = self.db.save(id=row.get('id'), revision=row.get('revision'), kind=self.kind.currentText(), title=self.title.text(),
                              body=self.body.toPlainText(), category=self.category.text(), done=self.done.isChecked(),
                              due=self.due_at.dateTime().toSecsSinceEpoch())
            self.search.clear()
            self.refresh(id)
            self.changed.emit()
            self.status.setText("Saved locally.")
        except ValueError as exc:
            self.status.setText(str(exc))
        except (OSError, DatabaseError):
            self.status.setText("Could not save this item.")

    def delete(self):
        if self.current is None or QMessageBox.question(self, "Delete item?", "Delete the selected item from this laptop?") != QMessageBox.StandardButton.Yes:
            return
        try:
            self.db.delete(self.current['id'], self.current['revision'])
            self.new()
            self.refresh()
            self.changed.emit()
            self.status.setText("Deleted.")
        except (ValueError, OSError, DatabaseError):
            self.status.setText("Could not delete this item. Refresh and try again.")


class World(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Jarvis Ultimate · Your World")
        self.resize(495, 235)
        self.setStyleSheet(STYLE)
        self.layout = QVBoxLayout(self)
        self.heading = plain()
        self.layout.addWidget(self.heading)
        self.rows = [plain() for _ in range(3)]
        for row in self.rows:
            row.setWordWrap(True)
            self.layout.addWidget(row)
        self.layout.addStretch(1)
        self.cached = (None, [])

    def refresh(self, enabled):
        today = date.today()
        self.heading.setText(today.strftime('%A, %d %B %Y') if enabled else "Enable the local briefing in Experience settings.")
        if not enabled:
            items = []
        elif self.cached[0] == today:
            items = self.cached[1]
        else:
            try:
                items = Notebook().briefing() or ["No open to-dos or reminders yet."]
                self.cached = today, items
            except (OSError, DatabaseError):
                items = ["Notebook unavailable."]
        for i, row in enumerate(self.rows):
            row.setText(items[i] if i < len(items) else "")
