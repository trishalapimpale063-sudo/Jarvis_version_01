"""Local timing snapshots, with no transcripts, names, paths, or secrets."""
from time import monotonic
from PyQt6.QtWidgets import QDialog, QPushButton, QVBoxLayout
from core.presentation import task_snapshot
from .panel import STYLE, plain


class Diagnostics(QDialog):
    def __init__(self, parent, panel):
        super().__init__(parent)
        self.panel = panel
        self.setStyleSheet(STYLE)
        self.setWindowTitle("Jarvis Ultimate · Performance & privacy")
        self.resize(500, 295)
        layout = QVBoxLayout(self)
        self.metrics = plain()
        self.metrics.setWordWrap(True)
        layout.addWidget(self.metrics)
        explanation = plain("This view reads local timings. It does not show or export audio or transcripts. Hold-to-talk keeps each take local until release. Desktop Copilot waits for you to review and send a preview. Notes stay on this laptop.")
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        button = QPushButton("Refresh measurements")
        button.clicked.connect(self.refresh)
        layout.addWidget(button)

    def refresh(self):
        samples = self.panel.voice_timing()
        parts = []
        for key, caption in (("recognition_latency_ms", "Speech ended to transcript"),
                             ("endpoint_to_playback_ms", "Speech ended to speaker playback"),
                             ("total_turn_duration_ms", "Full voice turn")):
            if samples.get(key) is not None:
                parts.append(f"{caption}: {samples[key]:g} ms")
        if not parts:
            parts = ["No completed voice-turn timing in this session yet."]
        task, _ = task_snapshot()
        if task and task.started_at:
            duration = (task.finished_at or monotonic()) - task.started_at
            parts.append(f"Workflow wall time: {duration:.2f} s (includes waiting for confirmation)")
        parts.append(f"Animation quality: {self.panel.prefs.power}")
        self.metrics.setText("\n".join(parts))
