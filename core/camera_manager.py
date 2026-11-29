"""
core/camera_manager.py — one owner for the webcam, shared by everything that needs it.

Before 14 Nov 2026 three places opened the camera on their own: the live feed in ui.py (_cam_loop), the snapshot in
actions/screen_processor.py (_capture_camera) and, new, Air Cursor. On Windows a camera opened by one of them is
usually refused to the others (or the second open quietly steals it), so turning on one feature broke another.

Now:
    sub = CAMERA.subscribe("preview")          # opens the camera if nobody had it open
    frame, ts, seq = sub.wait(after=seq)       # newest frame only; never a backlog of old ones
    sub.close()                                 # the last one to close releases the camera

    CAMERA.snapshot()                           # one frame for the "look at me" tool; uses the running stream if
                                                # there is one, otherwise opens the camera just long enough

Privacy: frames stay in memory, in this process. Nothing here saves, uploads or records anything. The camera is
on only while at least one subscriber exists, and status() always says whether it is.
"""
from __future__ import annotations

import platform
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

_WIN = platform.system() == "Windows"

WIDTH, HEIGHT, FPS = 640, 480, 30
REOPEN_DELAYS = (0.5, 1.0, 2.0, 4.0)       # seconds between attempts after the camera stops delivering
READ_FAILS_BEFORE_REOPEN = 15              # about half a second of failed reads at 30 fps


def _cv2():
    import cv2
    return cv2


def configured_index() -> int:
    """The camera chosen in settings (camera_index in config/api_keys.json), 0 when unset."""
    try:
        from memory.config_manager import get_pref
        return int(get_pref("camera_index", 0) or 0)
    except Exception:
        return 0


def _open_capture(index: int):
    """VideoCapture for `index`, DirectShow first on Windows (fast to open, honours the size request)."""
    cv2 = _cv2()
    tries = [(index, cv2.CAP_DSHOW), (index, cv2.CAP_MSMF), (index, cv2.CAP_ANY)] if _WIN else [(index, cv2.CAP_ANY)]
    for idx, backend in tries:
        cap = cv2.VideoCapture(idx, backend)
        if cap is not None and cap.isOpened():
            try:
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, WIDTH)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, HEIGHT)
                cap.set(cv2.CAP_PROP_FPS, FPS)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)      # the driver keeps one frame, not a queue of stale ones
            except Exception:
                pass
            return cap
        try:
            cap.release()
        except Exception:
            pass
    return None


@dataclass
class _Latest:
    frame: object = None
    ts: float = 0.0
    seq: int = 0


class Subscription:
    """One consumer's handle. wait() returns only frames newer than the last one this consumer saw."""

    def __init__(self, cam: "CameraManager", name: str, callback: Optional[Callable] = None):
        self._cam, self.name, self.callback = cam, name, callback
        self.last_seq = 0
        self.closed = False

    def wait(self, timeout: float = 1.0):
        """-> (frame, capture_time, seq) or (None, 0.0, last_seq) on timeout / camera off."""
        got = self._cam._wait_newer(self.last_seq, timeout)
        if got[0] is not None:
            self.last_seq = got[2]
        return got

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._cam._unsubscribe(self)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class CameraManager:
    def __init__(self, opener: Callable[[int], object] = _open_capture):
        self._opener = opener
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._subs: list[Subscription] = []
        self._latest = _Latest()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._index = None
        self._state = "off"                  # off | opening | running | reconnecting | error
        self._error = ""
        self._fps = 0.0
        self.opens = 0                       # how many times a device was opened (tests: never twice at once)
        self._listeners: list[Callable[[dict], None]] = []

    # ── consumers ────────────────────────────────────────────────────────────
    def subscribe(self, name: str, index: Optional[int] = None, callback: Optional[Callable] = None) -> Subscription:
        """Register a consumer. The camera opens on the first subscriber. `callback(frame, ts)` (optional) runs on the
        capture thread for every frame: keep it short. `index` switches the camera for everyone."""
        sub = Subscription(self, name, callback)
        with self._lock:
            self._subs.append(sub)
            want = configured_index() if index is None and self._index is None else (self._index if index is None else int(index))
            alive = self._thread is not None and self._thread.is_alive() and not self._stop.is_set()
            if not alive or want != self._index:          # not running, still closing after the last consumer left, or another camera
                self._replace(want)
        self._notify()
        return sub

    def _unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
            last = not self._subs
            t = self._thread
            if last:
                self._stop.set()
                self._cond.notify_all()
        if last and t is not None and t is not threading.current_thread():
            t.join(3.0)
        self._notify()

    def consumers(self) -> list[str]:
        with self._lock:
            return [s.name for s in self._subs]

    def snapshot(self, index: Optional[int] = None, warmup: int = 10, timeout: float = 6.0):
        """One fresh frame. With the stream already running it is the next frame (no second open of the device).
        Otherwise the camera is opened, `warmup` frames are skipped (auto-exposure settles) and it is closed again.
        Raises RuntimeError when the camera cannot deliver."""
        with self._lock:
            running = self._thread is not None and self._thread.is_alive() and self._state == "running"
        sub = self.subscribe("snapshot", index=index)
        try:
            end = time.monotonic() + timeout
            skip = 0 if running else warmup
            while time.monotonic() < end:
                frame, _ts, _seq = sub.wait(timeout=max(0.05, end - time.monotonic()))
                if frame is None:
                    continue
                if skip <= 0:
                    return frame.copy()
                skip -= 1
            raise RuntimeError(self._error or "The camera did not deliver a frame.")
        finally:
            sub.close()

    # ── state ────────────────────────────────────────────────────────────────
    def status(self) -> dict:
        with self._lock:
            return {"state": self._state, "index": self._index, "error": self._error, "fps": round(self._fps, 1),
                    "consumers": [s.name for s in self._subs], "on": self._state in ("opening", "running", "reconnecting")}

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        self._listeners.append(fn)

    def _notify(self) -> None:
        st = self.status()
        for fn in list(self._listeners):
            try:
                fn(st)
            except Exception:
                pass

    def _set_state(self, state: str, error: str = "") -> None:
        with self._lock:
            changed = (state, error) != (self._state, self._error)
            self._state, self._error = state, error
        if changed:
            self._notify()

    def stop_all(self) -> None:
        """Release the camera whatever is subscribed (application shutdown)."""
        with self._lock:
            subs = list(self._subs)
        for s in subs:
            s.close()

    # ── capture thread ───────────────────────────────────────────────────────
    def _replace(self, index: int) -> None:
        """Called with the lock held. The thread being replaced is always told to stop (an earlier version could
        orphan one under rapid start/stop and leave the camera on), and the new thread waits for it to let go of the
        device before opening it, so the same camera is never opened twice at once."""
        old_t = self._thread
        self._stop.set()
        self._stop = threading.Event()
        self._index = index
        self._latest = _Latest(None, 0.0, self._latest.seq)     # frame numbers keep counting up: waiting consumers stay valid
        self._thread = threading.Thread(target=self._run, args=(index, self._stop, old_t), daemon=True, name=f"camera-{index}")
        self._thread.start()
        self._cond.notify_all()

    def _wait_newer(self, after: int, timeout: float):
        end = time.monotonic() + timeout
        with self._cond:
            while self._latest.seq <= after:
                left = end - time.monotonic()
                if left <= 0 or self._stop.is_set() and not self._subs:
                    return None, 0.0, after
                self._cond.wait(min(left, 0.25))
            lt = self._latest
            return lt.frame, lt.ts, lt.seq

    def _run(self, index: int, stop: threading.Event, previous: Optional[threading.Thread] = None) -> None:
        cap, fails, attempt = None, 0, 0
        frames, t_rate = 0, time.monotonic()
        if previous is not None and previous is not threading.current_thread():
            previous.join(3.0)
        try:
            while not stop.is_set():
                if cap is None:
                    self._set_state("opening" if attempt == 0 else "reconnecting")
                    try:
                        cap = self._opener(index)
                    except Exception as e:
                        cap = None
                        self._error = f"{type(e).__name__}: {e}"
                    if cap is None:
                        delay = REOPEN_DELAYS[min(attempt, len(REOPEN_DELAYS) - 1)]
                        attempt += 1
                        self._set_state("error", f"Camera {index} could not be opened (it may be in use by another app, or the "
                                                 f"index is wrong). Retrying in {delay:.0f} s.")
                        stop.wait(delay)
                        continue
                    self.opens += 1
                    fails = 0
                ok, frame = cap.read()
                if not ok or frame is None:
                    fails += 1
                    if fails >= READ_FAILS_BEFORE_REOPEN:          # unplugged, or taken by another program
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                        attempt = max(attempt, 1)
                        self._set_state("reconnecting", f"Camera {index} stopped delivering frames; reconnecting.")
                        stop.wait(REOPEN_DELAYS[0])
                    else:
                        stop.wait(0.03)
                    continue
                fails, attempt = 0, 0
                now = time.monotonic()
                with self._cond:
                    if stop.is_set():                      # replaced or closing: this thread's frames are no longer wanted
                        break
                    self._latest = _Latest(frame, now, self._latest.seq + 1)
                    self._cond.notify_all()
                    subs = list(self._subs)
                if self._state != "running":
                    self._set_state("running")
                for s in subs:
                    if s.callback is not None:
                        try:
                            s.callback(frame, now)
                        except Exception as e:
                            print(f"[Camera] consumer '{s.name}' failed on a frame: {type(e).__name__}: {e}")
                frames += 1
                if now - t_rate >= 1.0:
                    self._fps, frames, t_rate = frames / (now - t_rate), 0, now
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            with self._cond:
                if self._thread is threading.current_thread():
                    self._state, self._fps = "off", 0.0
                self._cond.notify_all()
            self._notify()


CAMERA = CameraManager()


def list_cameras(max_index: int = 4) -> list[int]:
    """Indices that open, skipping the one already running (it obviously works). Opens each briefly: slow, call
    only when the user asks for the list."""
    st = CAMERA.status()
    found = []
    for i in range(max_index):
        if st["on"] and st["index"] == i:
            found.append(i)
            continue
        cap = _open_capture(i)
        if cap is not None:
            ok, _f = cap.read()
            cap.release()
            if ok:
                found.append(i)
    return found
