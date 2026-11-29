"""Bounded, in-memory observations for the Qt presentation. No tool authority."""
from collections import OrderedDict
from dataclasses import dataclass, replace
import re
from threading import Lock
from time import monotonic

from core.emotion import EMOTIONS


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    goal: str
    total: int
    finished: int = 0
    step: str = ""
    app: str = ""
    status: str = "RUNNING"
    verification: str = "Pending"
    started_at: float = 0.0
    finished_at: float = 0.0


_lock = Lock()
_tasks: OrderedDict[str, Task] = OrderedDict()
_recoveries: set[object] = set()


def task_event(task_id, *, goal=None, total=0, **changes):
    with _lock:
        row = _tasks.get(task_id)
        if row is None:
            if goal is None:
                return
            row = Task(task_id, str(goal)[:300], total, started_at=monotonic())
        if changes.get("status") not in {None, "RUNNING", "WAITING_CONFIRMATION", "STOP_REQUESTED"}:
            changes.setdefault("finished_at", monotonic())
        elif changes.get("status") == "RUNNING":
            changes.setdefault("finished_at", 0.0)
        _tasks[task_id] = replace(row, **changes)
        _tasks.move_to_end(task_id)
        while len(_tasks) > 32:
            _tasks.popitem(last=False)


def recovery(token, active):
    with _lock:
        if active and len(_recoveries) < 32:
            _recoveries.add(token)
        elif not active:
            _recoveries.discard(token)


def task_snapshot():
    with _lock:
        tasks = tuple(reversed(_tasks.values()))
        # A parked run must not mask the verified result of a newer command.
        return next((t for t in tasks if t.status == "RUNNING"), tasks[0] if tasks else None), bool(_recoveries)


_PROGRESS_QUESTIONS = frozenset({
    "task status", "what's my task status", "what is my task status",
    "how is my task going", "how's my task going",
    "what are you working on", "what are you working on right now",
})


def is_task_progress_question(text: str) -> bool:
    """Recognize a complete request for this desktop's workflow progress."""
    words = " ".join(text.casefold().replace("’", "'").split()).rstrip(".?!").rstrip()
    words = re.sub(r"^(?:hey )?jarvis(?:\s*,\s*|\s+)", "", words)
    return words in _PROGRESS_QUESTIONS


def current_task_progress() -> str:
    """Describe the observed workflow without starting work or reading saved task data."""
    task, _ = task_snapshot()
    if task is None:
        return "No workflow has reported progress in this session."
    labels = {"RUNNING": "Working on", "WAITING_CONFIRMATION": "Waiting for your approval on",
              "STOP_REQUESTED": "Stop requested for", "COMPLETED": "Last workflow completed",
              "CANCELLED": "Last workflow stopped", "PARTIAL": "Last workflow partially completed",
              "FAILED": "Last workflow failed", "VERIFICATION_REQUIRED": "Last workflow needs verification"}
    label = labels.get(task.status, f"Last reported workflow state was {task.status.replace('_', ' ').lower()} for")
    goal = " ".join(task.goal.split()) or "untitled workflow"
    summary = f"{label} “{goal}”. {task.finished} of {task.total} steps succeeded."
    if task.step and task.status in {"RUNNING", "WAITING_CONFIRMATION"}:
        summary += f" Latest step was “{' '.join(task.step.split())}”."
    return summary


class Presentation:
    def __init__(self):
        self.voice = "IDLE"
        self.connection = ""
        self.planning = False
        self.thinking = False
        self.muted = False
        self.push_mode = False
        self.recording = False
        self._mic = (0.0, 0.0)
        self._speaker = (0.0, 0.0)
        self._error_until = 0.0
        self._emotion = ("neutral", 0.0)
        self._emotion_until = 0.0

    def set_emotion(self, name, level):
        self._emotion = (name, max(0.0, min(1.0, level))) if name in EMOTIONS else ("neutral", 0.0)
        self._emotion_until = monotonic() + 9.0

    @property
    def emotion(self):
        return self._emotion if monotonic() < self._emotion_until else ("neutral", 0.0)

    def audio(self, level, output=False):
        value = (max(0.0, min(1.0, float(level))), monotonic())
        if output:
            self._speaker = value
        else:
            self._mic = value

    def state(self, task=None, recovering=False):
        if self.voice == "SPEAKING":
            return "SPEAKING"
        if self.recording:
            return "LISTENING"
        if recovering:
            return "RECOVERING"
        if task and task.status == "RUNNING":
            return "EXECUTING"
        if self.planning:
            return "PLANNING"
        if self.voice == "ERROR" or monotonic() < self._error_until:
            return "ERROR"
        if self.voice == "THINKING" or self.thinking:
            return "THINKING"
        if self.connection in {"offline", "connecting", "reconnecting"}:
            return "DISCONNECTED"
        if self.voice == "LISTENING" and not self.muted and not self.push_mode:
            return "LISTENING"
        return "IDLE"

    def amplitude(self, state):
        if state not in {"SPEAKING", "LISTENING"}:
            return 0.0
        level, at = self._speaker if state == "SPEAKING" else self._mic
        return level if monotonic() - at < .2 else 0.0
