"""Serialize potentially conflicting desktop work for its full execution lifetime."""
from contextlib import contextmanager
from contextvars import ContextVar
import threading

_gate = threading.RLock()
_stop = ContextVar("operation_stop", default=None)


def cancelled():
    event = _stop.get()
    return bool(event and event.is_set())


@contextmanager
def interruptible(event):
    marker = _stop.set(event)
    try:
        yield
    finally:
        _stop.reset(marker)


@contextmanager
def exclusive(required):
    if required and not _gate.acquire(timeout=1.5):
        raise BlockingIOError("Another desktop operation is still running. Its outcome is unknown.")
    try:
        yield
    finally:
        if required:
            _gate.release()
