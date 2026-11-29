"""
core/voice_state.py — a record of what state the voice assistant is in, and whether it got there legally.

This watches. It never starts, stops or delays the microphone, the speaker or the connection: those are left exactly as
they were. A transition that should be impossible is refused here and written to the log, so a future audio bug shows up
as a line such as "RESPONDING -> PLANNING refused" instead of a mystery.
"""
from __future__ import annotations

import enum
import threading
import time
from collections import deque
from typing import Callable, Optional


class VoiceState(str, enum.Enum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    PROCESSING = "PROCESSING"
    PLANNING = "PLANNING"
    EXECUTING = "EXECUTING"
    RESPONDING = "RESPONDING"
    INTERRUPTED = "INTERRUPTED"
    RECONNECTING = "RECONNECTING"
    ERROR = "ERROR"


_S = VoiceState
_ALLOWED: dict[VoiceState, set[VoiceState]] = {
    _S.IDLE:         {_S.LISTENING, _S.PROCESSING, _S.RECONNECTING, _S.ERROR},
    _S.LISTENING:    {_S.IDLE, _S.PROCESSING, _S.PLANNING, _S.EXECUTING, _S.RESPONDING, _S.RECONNECTING, _S.ERROR},
    _S.PROCESSING:   {_S.IDLE, _S.LISTENING, _S.PLANNING, _S.EXECUTING, _S.RESPONDING, _S.INTERRUPTED, _S.RECONNECTING, _S.ERROR},
    _S.PLANNING:     {_S.LISTENING, _S.PROCESSING, _S.EXECUTING, _S.RESPONDING, _S.INTERRUPTED, _S.RECONNECTING, _S.ERROR},
    _S.EXECUTING:    {_S.IDLE, _S.LISTENING, _S.PROCESSING, _S.PLANNING, _S.RESPONDING, _S.INTERRUPTED, _S.RECONNECTING, _S.ERROR},
    _S.RESPONDING:   {_S.IDLE, _S.LISTENING, _S.PROCESSING, _S.EXECUTING, _S.INTERRUPTED, _S.RECONNECTING, _S.ERROR},
    _S.INTERRUPTED:  {_S.IDLE, _S.LISTENING, _S.PROCESSING, _S.RECONNECTING, _S.ERROR},
    _S.RECONNECTING: {_S.IDLE, _S.LISTENING, _S.PROCESSING, _S.RECONNECTING, _S.ERROR},
    _S.ERROR:        {_S.IDLE, _S.LISTENING, _S.RECONNECTING},
}
_FROM_UI = {"LISTENING": _S.LISTENING, "THINKING": _S.PROCESSING, "SPEAKING": _S.RESPONDING, "SLEEPING": _S.IDLE,
            "PROCESSING": _S.PROCESSING, "IDLE": _S.IDLE, "RESPONDING": _S.RESPONDING}
_FROM_CONNECTION = {"RECONNECTING": _S.RECONNECTING, "CONNECTING": _S.RECONNECTING, "FAILED": _S.ERROR}


class VoiceStateMachine:
    def __init__(self, log: Optional[Callable[[str], None]] = None):
        self.state = _S.IDLE
        self.since = time.monotonic()
        self.history: deque = deque(maxlen=60)
        self.refused = 0
        self._log = log or (lambda m: print(f"[VoiceState] {m}"))
        self._lock = threading.Lock()

    def can(self, new: VoiceState) -> bool:
        return new == self.state or new in _ALLOWED[self.state]

    def transition(self, new: VoiceState, why: str = "") -> bool:
        with self._lock:
            old = self.state
            if new == old:
                return True
            if new not in _ALLOWED[old]:
                self.refused += 1
                self._log(f"{old.value} -> {new.value} refused ({why or 'no reason given'})")
                return False
            self.state, self.since = new, time.monotonic()
            self.history.append((time.time(), old.value, new.value, why))
            return True

    def from_ui(self, ui_state: str) -> bool:
        s = _FROM_UI.get(str(ui_state or "").upper())
        return self.transition(s, f"ui:{ui_state}") if s else False

    def from_connection(self, conn_state: str) -> bool:
        s = _FROM_CONNECTION.get(str(getattr(conn_state, "value", conn_state)).upper())
        return self.transition(s, "connection") if s else False

    def snapshot(self) -> dict:
        with self._lock:
            return {"state": self.state.value, "seconds": round(time.monotonic() - self.since, 1), "refused": self.refused,
                    "recent": [f"{a}->{b}" for _t, a, b, _w in list(self.history)[-8:]]}
