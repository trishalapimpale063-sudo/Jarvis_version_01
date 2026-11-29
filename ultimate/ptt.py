"""Hold-to-record over the existing sounddevice input stream. Bytes are never stored to disk."""
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic

MAX_BYTES = 16_000 * 2 * 12


@dataclass(slots=True)
class Take:
    session: object
    started: float
    pcm: bytearray = field(default_factory=bytearray)
    expired: bool = False
    cancelled: bool = False


class PushToTalk:
    def __init__(self):
        self._lock = Lock()
        self._take = None
        self._pending = None

    def begin(self, session):
        with self._lock:
            if self._pending is not None and (self._pending.session is not session or monotonic() - self._pending.started > 14):
                self._pending.cancelled = True
                self._pending = None
            if session is None or self._take is not None or self._pending is not None:
                return False
            self._take = Take(session, monotonic())
            return True

    def frame(self, session, pcm):
        with self._lock:
            take = self._take
            if take is None:
                return False
            if take.session is not session or len(take.pcm) + len(pcm) > MAX_BYTES:
                take.expired = True
                take.pcm.clear()
            if not take.expired:
                take.pcm.extend(pcm)
            return not take.expired

    def finish(self):
        with self._lock:
            take, self._take = self._take, None
            if take is not None:
                self._pending = take
            return take

    def sent(self, take):
        with self._lock:
            if self._pending is take:
                self._pending = None

    def cancel(self):
        with self._lock:
            self._take = None
            if self._pending is not None:
                self._pending.cancelled = True
                self._pending = None
