"""One-shot, visibly scoped desktop context. No screenshot or background watcher."""
from pathlib import Path
import re
import threading

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QComboBox, QDialog, QFileDialog, QHBoxLayout, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout
from .panel import STYLE, plain

APPROVED_PROCESSES = {"notepad.exe", "code.exe", "code - insiders.exe", "acrord32.exe", "acrobat.exe"}
SENSITIVE = re.compile(r"\b(password|passphrase|credential|secret|lock screen|sign.in|log.in|2fa|authenticator|incognito|private browsing|vault)\b", re.I)


def allowed(window):
    return (window.is_visible and not window.is_minimized and window.process_name.casefold() in APPROVED_PROCESSES
            and not SENSITIVE.search(window.title))


def approved_windows():
    from anywhere.desktop import desktop_state
    from core.computer_observer import list_windows
    if desktop_state() != "online":
        return []
    return [w for w in list_windows() if allowed(w)][:20]


def context_for(selected):
    from core.computer_observer import inspect_window_controls
    current = next((w for w in approved_windows() if (w.hwnd, w.pid, w.title, w.process_name) ==
                    (selected.hwnd, selected.pid, selected.title, selected.process_name)), None)
    if current is None:
        return ""
    try:
        controls = inspect_window_controls(current, max_elements=35, public_labels_only=True)
    except Exception:
        return ""
    labels = [f"{x['control_type']}: {x['text'][:120]}" for x in controls if x.get('text') and not SENSITIVE.search(x['text'])]
    return f"Application: {current.process_name}\nWindow: {current.title[:200]}\n" + (
        "\n".join(dict.fromkeys(labels)) if labels else "No accessible control labels found. Paste selected text if you want to include it.")


class Copilot(QDialog):
    observed = pyqtSignal(int, str)
    answered = pyqtSignal()

    def __init__(self, parent, explain):
        super().__init__(parent)
        self.explain = explain
        self.generation = 0
        self.setWindowTitle("Jarvis Ultimate · Desktop Copilot")
        self.setStyleSheet(STYLE)
        self.resize(630, 455)
        lay = QVBoxLayout(self)
        tip = plain("Choose a supported app and read its window labels once. Review or edit the preview. Only Explain sends it to your configured AI model.")
        tip.setWordWrap(True)
        lay.addWidget(tip)
        row = QHBoxLayout()
        self.window_box = QComboBox()
        row.addWidget(self.window_box, 1)
        for label, fn in (("Refresh windows", self.refresh), ("Read selected window", self.read)):
            button = QPushButton(label)
            button.clicked.connect(fn)
            row.addWidget(button)
        lay.addLayout(row)
        file_row = QHBoxLayout()
        for title, count in (("Preview document", 1), ("Compare two documents", 2)):
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, count=count: self.read_files(count))
            file_row.addWidget(button)
        lay.addLayout(file_row)
        self.preview = QPlainTextEdit()
        self.preview.setPlaceholderText("Read a window or paste selected text here.")
        lay.addWidget(self.preview, 1)
        self.question = QLineEdit()
        self.question.setMaxLength(500)
        self.question.setPlaceholderText("Optional question about this preview")
        lay.addWidget(self.question)
        self.send = QPushButton("Explain this preview with AI")
        self.send.clicked.connect(self.ask)
        lay.addWidget(self.send)
        self.status = plain("No observation has been made.")
        lay.addWidget(self.status)
        self.observed.connect(self._on_observed)
        self.answered.connect(lambda: self.send.setEnabled(True))

    def refresh(self):
        self.window_box.clear()
        for win in approved_windows():
            self.window_box.addItem(f"{win.process_name} · {win.title[:80]}", win)
        if not self.window_box.count():
            self.status.setText("No supported windows are available. Open Notepad, VS Code, or Acrobat and refresh.")

    def read(self):
        selected = self.window_box.currentData()
        if not selected:
            return
        self.generation += 1
        token = self.generation
        self.status.setText("Reading the selected window locally…")
        threading.Thread(target=lambda: self.observed.emit(token, context_for(selected)), daemon=True, name="ultimate-observe").start()

    def read_files(self, count):
        if getattr(self, "reading_file", False):
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "Choose an approved document to preview", "",
            "Documents (*.pdf *.txt *.docx *.py *.json *.csv *.tsv *.md *.log)")
        if not paths:
            return
        if len(paths) != count:
            self.status.setText(f"Choose exactly {count} document(s).")
            return
        self.generation += 1
        token = self.generation
        self.reading_file = True
        self.status.setText("Reading local excerpts…")

        def run():
            from .documents import excerpt
            try:
                texts = [(Path(p).name, excerpt(p, limit=2600 if count == 2 else 5200)) for p in paths]
                self.observed.emit(token, "\n\n".join(f"Excerpt: {name[:100]}\n{text or '(No extractable text)'}" for name, text in texts))
            except Exception:
                self.observed.emit(token, "No excerpt available. Check file size, permissions, or the optional PDF/Word parser.")
            finally:
                self.reading_file = False
        if count == 2:
            self.question.setText("Compare these two excerpts and identify meaningful differences. Say what cannot be determined from the excerpts.")
        threading.Thread(target=run, daemon=True, name="ultimate-document").start()

    def _on_observed(self, token, text):
        if token != self.generation:
            return
        self.preview.setPlainText(text)
        self.status.setText("Review the preview before sending." if text else "The window is unavailable or has changed. Refresh and try again.")

    def ask(self):
        value = self.preview.toPlainText().strip()
        if not value or len(value) > 6000:
            self.status.setText("Use a preview of 1–6,000 characters.")
            return
        self.send.setEnabled(False)
        self.status.setText("Sent to the assistant. The answer opens separately.")
        question = self.question.text().strip() or "Explain the context, and explain any visible errors or controls."

        def run():
            try:
                self.explain(question, value)
            finally:
                self.answered.emit()
        threading.Thread(target=run, daemon=True, name="ultimate-explain").start()

    def hideEvent(self, event):
        self.generation += 1
        self.preview.clear()
        self.question.clear()
        super().hideEvent(event)
