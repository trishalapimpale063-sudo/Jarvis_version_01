"""
core/cursor_controller.py — gesture events in, Windows pointer actions out.

Two ways to steer (setting "pointer_mode"):

  relative (default since 15 Nov 2026) — like a laptop touchpad. The pointer moves by how much the hand moves, with
      acceleration: slow, careful movement moves it about one pixel per camera pixel (precise), a quick sweep crosses
      the screen. When the hand holds still for a moment the pointer locks in place and ignores the tremor, so a click
      lands exactly where you stopped. Reaching the edge of the camera's view: make a fist (the pointer stays), move the
      hand back, point again — like lifting a mouse.

  absolute — the hand's position in a calibrated box maps to the whole screen. Intuitive, but every camera pixel became
      about 3.3 screen pixels on this PC, so a steady hand still wobbled the pointer: "I can't control my cursor".

Both filter the hand position with a One Euro filter (strong smoothing when still, almost none when moving fast).
For the real pointer a glide thread moves it 120 times a second toward where it should be, so the pointer moves
smoothly between the 30 camera frames per second instead of jumping each frame.

preview=True does everything except touch the mouse: actions are only recorded (tests and calibration).
The left button is never left held: drag_end, lost tracking, stop() and any error all release it.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Optional

from core.gesture_engine import Event

CAM_W, CAM_H = 640, 480


class OneEuro:
    """One Euro filter (Casiez, Roussel, Vogel 2012) for one coordinate."""

    def __init__(self, min_cutoff: float = 1.2, beta: float = 0.015, d_cutoff: float = 1.0):
        self.min_cutoff, self.beta, self.d_cutoff = min_cutoff, beta, d_cutoff
        self._x: Optional[float] = None
        self._dx = 0.0
        self._t = 0.0

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        tau = 1.0 / (2 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def reset(self) -> None:
        self._x = None

    def __call__(self, x: float, t: float) -> float:
        if self._x is None:
            self._x, self._dx, self._t = x, 0.0, t
            return x
        dt = max(1e-3, t - self._t)
        self._t = t
        dx = (x - self._x) / dt
        a_d = self._alpha(self.d_cutoff, dt)
        self._dx = a_d * dx + (1 - a_d) * self._dx
        cutoff = self.min_cutoff + self.beta * abs(self._dx)
        a = self._alpha(cutoff, dt)
        self._x = a * x + (1 - a) * self._x
        return self._x


@dataclass
class CursorConfig:
    region: tuple = (0.18, 0.15, 0.82, 0.70)   # absolute mode: the part of the mirrored picture that maps to the screen
    sensitivity: float = 1.0          # 0.5 .. 2.0: overall gain
    speed: float = 1.0                # 0.5 .. 2.0: how much a fast sweep is boosted (acceleration)
    smoothing: float = 0.5            # 0 (raw) .. 1 (very smooth)
    dead_px: float = 2.0              # absolute mode: ignore smaller changes
    edge_px: int = 2                  # never closer to the screen edge than this (keeps clear of PyAutoGUI's corner fail-safe)
    mode: str = "relative"            # relative | absolute
    steer: str = "finger"             # relative mode: what the anchor follows (finger | hand); picks the tuning below
    monitor: str = ""


@dataclass(frozen=True)
class RelTuning:
    """Relative mode, in camera pixels (640 x 480) and screen pixels for a 1366-wide screen (scaled to the real width)."""
    slow_gain: float                  # screen px per camera px when moving slowly (fine control)
    fast_gain: float                  # ... when sweeping fast (x the speed setting)
    slow_speed: float                 # camera px per second where acceleration starts ...
    fast_speed: float                 # ... and where it is full
    still_speed: float                # below this (camera px/s) for still_frames the pointer locks
    still_frames: int
    unlock_px: float                  # a locked pointer moves again once the anchor has moved this far (camera px) ...
    unlock_speed: float               # ... and is moving at least this fast (camera px/s)
    cutoff: tuple                     # One Euro min_cutoff at smoothing 0 and 1
    beta: tuple                       # One Euro beta at smoothing 0 and 1
    x_scale: float = 1.0              # per-axis gain: the screen is wide and short, the finger swings narrow and tall
    y_scale: float = 1.0


TUNING = {
    # Hand (palm) steering, tuned 15 Nov 2026 on the user's recorded hand: while pointing it moved within about 75 x 30
    # camera pixels at a median 19 px/s (p95 66-143), so slow movement needs real gain and quick flicks a lot more.
    # With unlock 2.6 px the recorded tremor still drifted a resting pointer 28 px; with 4 px, 0 px.
    "hand": RelTuning(2.0, 12.0, 20.0, 150.0, 10.0, 4, 4.0, 18.0, (3.0, 0.6), (0.05, 0.015)),
    # Finger steering, tuned 15 Nov 2026 on the user's finger-only recording: the fingertip swings ~110 camera px left /
    # right and ~150 up / down with the hand resting, at a median 170 px/s, and shakes only 1-2 px when held. An almost
    # steady gain (3 slow, 7 fast) makes the pointer follow the finger like a pointing stick (residual 3-6% of the swing)
    # and one comfortable swing crosses about half the screen; a still finger locked with 0 px drift.
    # 19 Nov 2026: "I can't control it all over my screen". On the recording one deliberate left-right sweep moved the
    # pointer only 958 of 1366 px, while up-down already filled the height: the finger swings ~110 px wide and ~150 tall,
    # the screen is wide and short. Sideways x1.45, up/down x0.85 make one sweep cross the whole width (1361 px).
    "finger": RelTuning(3.0, 7.0, 40.0, 300.0, 15.0, 4, 4.0, 30.0, (3.0, 0.6), (0.05, 0.015), x_scale=1.45, y_scale=0.85),
}
GLIDE_HZ = 120.0
REWIND_S = 0.8                        # a pinch starting puts the pointer back where it was when the fingers began to close,
                                      # at most this long ago


def monitors():
    """Bounds in the coordinate system Windows uses for pointer events."""
    try:
        import win32api
        return {win32api.GetMonitorInfo(handle)["Device"]: tuple(rect)
                for handle, _, rect in win32api.EnumDisplayMonitors()}
    except (ImportError, OSError):
        return {}


def _screen() -> tuple[int, int]:
    from core import inputs
    return inputs.screen_size()


class _Glide:
    """Moves the real pointer toward its target 120 times a second (eased), so movement looks continuous."""

    def __init__(self, tau: float):
        self.tau = tau
        self.target: Optional[tuple[float, float]] = None
        self.cur: Optional[tuple[float, float]] = None
        self.error: Optional[BaseException] = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._t = threading.Thread(target=self._run, daemon=True, name="air-cursor-glide")
        self._t.start()

    def set(self, x: float, y: float) -> None:
        with self._lock:
            self.target = (x, y)
            if self.cur is None:
                self.cur = (x, y)
        self._wake.set()

    def snap(self) -> Optional[tuple[int, int]]:
        """Jump straight to the target (before a click) and return it."""
        from core import inputs
        with self._lock:
            if self.target is None:
                return None
            self.cur = self.target
            p = (int(round(self.target[0])), int(round(self.target[1])))
            self._wake.clear()
            inputs.move_to(*p)
        return p

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._t is not threading.current_thread():
            self._t.join(1.0)

    def _run(self) -> None:
        from core import inputs
        last_sent = None
        period = 1.0 / GLIDE_HZ
        t_prev = time.perf_counter()
        while not self._stop.is_set():
            # Paced, never spinning. Until 15 Nov 2026 this loop waited on the wake flag, which stays set for as long as
            # the pointer is still travelling, so it ran flat out (measured: 57 % of a core and ~450 pointer updates a
            # second while the hand moved), starving the hand tracker on a two-core PC. time.sleep is used for the pacing
            # because an Event wait on Windows is only accurate to about 16 ms.
            if not self._wake.is_set():
                self._wake.wait(0.25)                      # arrived: sleep until a new target
                t_prev = time.perf_counter() - period      # the idle time is not movement time
                if not self._wake.is_set():
                    continue
            else:
                rest = period - (time.perf_counter() - t_prev)
                if rest > 0:
                    time.sleep(rest)
            now = time.perf_counter()
            dt, t_prev = now - t_prev, now
            if self._stop.is_set():
                return
            with self._lock:
                if self.target is None or self.cur is None:
                    self._wake.clear()
                    continue
                tx, ty = self.target
                cx, cy = self.cur
                a = 1.0 - math.exp(-dt / max(1e-3, self.tau))
                cx, cy = cx + (tx - cx) * a, cy + (ty - cy) * a
                if abs(tx - cx) < 0.4 and abs(ty - cy) < 0.4:
                    cx, cy = tx, ty
                    self._wake.clear()                     # arrived: sleep until a new target
                self.cur = (cx, cy)
                p = (int(round(cx)), int(round(cy)))
                if p != last_sent and not self._stop.is_set():
                    try:
                        # Serialize with snap(): an older glide step must never
                        # overwrite the exact click position after it was snapped.
                        inputs.move_to(*p)
                        last_sent = p
                    except BaseException as e:
                        self.error = e
                        return


class CursorController:
    def __init__(self, cfg: Optional[CursorConfig] = None, preview: bool = False, screen=None, start=None):
        self.cfg = cfg or CursorConfig()
        self.preview = preview
        self._screen_fn = screen or _screen
        self._screen: tuple[int, int] = (1920, 1080)
        self.origin = (0, 0)
        self._screen_checked = 0.0
        self.actions: list[tuple] = []          # preview mode: what would have happened
        self.dragging = False
        self.pos: Optional[tuple[int, int]] = None
        self._click_pos: Optional[tuple[int, int]] = None
        self._click_at = -1e9
        self._lock = threading.Lock()
        self._fx, self._fy = OneEuro(), OneEuro()          # absolute mode, screen fractions
        self._ax, self._ay = OneEuro(), OneEuro()          # relative mode, camera pixels
        self._last_raw: Optional[tuple] = None
        self._last_t = 0.0
        self._prev: Optional[tuple[float, float]] = None    # relative: last filtered hand position
        self._prev_t = 0.0
        self._fpos: Optional[list[float]] = None            # relative: where the pointer is, in float pixels
        self._start = start
        self._still = 0
        self.locked = False
        self._lock_at: Optional[tuple[float, float]] = None
        self._glide: Optional[_Glide] = None
        self._trail: list[tuple[float, float, float]] = []   # relative: recent (t, x, y) pointer positions, for the rewind
        self._alt = False                                   # window mode is holding Alt down (Alt+Tab switcher open)
        self.double_click_ms = _double_click_ms()
        self.apply_smoothing()

    @property
    def failsafe(self) -> Optional[BaseException]:
        return self._glide.error if self._glide is not None else None

    @property
    def tuning(self) -> RelTuning:
        return TUNING.get(self.cfg.steer, TUNING["finger"])

    def apply_smoothing(self) -> None:
        s = max(0.0, min(1.0, self.cfg.smoothing))
        # absolute mode (screen fractions; tuned 14 Nov 2026)
        for f in (self._fx, self._fy):
            f.min_cutoff, f.beta = 2.5 - 2.2 * s, 16.0 - 13.0 * s
        # relative mode (camera pixels; tuned 15 Nov 2026 on the recordings of the user's hand)
        tu = self.tuning
        for f in (self._ax, self._ay):
            f.min_cutoff = tu.cutoff[0] + (tu.cutoff[1] - tu.cutoff[0]) * s
            f.beta = tu.beta[0] + (tu.beta[1] - tu.beta[0]) * s
        if self._glide is not None:
            self._glide.tau = 0.015 + 0.035 * s

    def screen(self) -> tuple[int, int]:
        now = time.monotonic()
        if now - self._screen_checked > 2.0:     # follows a resolution change within two seconds
            try:
                rect = monitors().get(self.cfg.monitor) if self.cfg.monitor else None
                if rect:
                    self.origin = rect[:2]
                    self._screen = (rect[2] - rect[0], rect[3] - rect[1])
                else:
                    self.origin = (0, 0)
                    self._screen = tuple(int(v) for v in self._screen_fn())
            except Exception:
                pass
            self._screen_checked = now
        return self._screen

    def _clamp(self, x: float, y: float) -> tuple[float, float]:
        w, h = self.screen()
        e = self.cfg.edge_px
        left, top = self.origin
        return min(left+w-1-e, max(left+e, x)), min(top+h-1-e, max(top+e, y))

    # ── absolute mapping ─────────────────────────────────────────────────────
    def map(self, x: float, y: float, t: float) -> tuple[int, int]:
        c = self.cfg
        x0, y0, x1, y1 = c.region
        u = (x - x0) / max(1e-3, x1 - x0)
        v = (y - y0) / max(1e-3, y1 - y0)
        g = max(0.3, min(3.0, c.sensitivity))
        # Gain changes precision around the centre while preserving both calibrated endpoints.
        def curve(value):
            value = min(1., max(0., value))
            return .5 + math.copysign(.5 * abs(2 * value - 1) ** (1 / g), value - .5)
        u, v = curve(u), curve(v)
        if self._last_raw is not None and c.speed != 1.0:
            dt = max(1e-3, t - self._last_t)
            spd = math.hypot(u - self._last_raw[0], v - self._last_raw[1]) / dt     # screen-widths per second
            boost = 1.0 + (max(0.3, min(2.5, c.speed)) - 1.0) * min(1.0, spd / 1.5)
            u = self._last_raw[0] + (u - self._last_raw[0]) * boost
            v = self._last_raw[1] + (v - self._last_raw[1]) * boost
        self._last_raw, self._last_t = (u, v), t
        w, h = self.screen()
        px, py = self._clamp(self.origin[0]+self._fx(u, t)*w, self.origin[1]+self._fy(v, t)*h)
        return int(round(px)), int(round(py))

    # ── relative mapping ─────────────────────────────────────────────────────
    def gain(self, speed_px_s: float) -> float:
        """Screen pixels per camera pixel at this hand speed."""
        c, tu = self.cfg, self.tuning
        w, _h = self.screen()
        k = (speed_px_s - tu.slow_speed) / (tu.fast_speed - tu.slow_speed)
        k = min(1.0, max(0.0, k)) ** 1.5
        fast = tu.fast_gain * max(0.5, min(2.0, c.speed))
        return max(0.5, min(2.0, c.sensitivity)) * (tu.slow_gain + (fast - tu.slow_gain) * k) * (w / 1366.0)

    def _relative(self, x: float, y: float, t: float, may_move: bool) -> None:
        """Track the hand every frame; move the pointer by the change only when it is allowed to move."""
        hx, hy = self._ax(x * CAM_W, t), self._ay(y * CAM_H, t)
        if self._fpos is None:
            if self._start is not None:
                sx, sy = self._start
            else:
                w, h = self.screen()
                sx, sy = self.origin[0]+w/2, self.origin[1]+h/2
            self._fpos = [float(sx), float(sy)]
        if self._prev is None:
            self._prev, self._prev_t = (hx, hy), t
            return
        dx, dy = hx - self._prev[0], hy - self._prev[1]
        dt = max(1e-3, t - self._prev_t)
        self._prev, self._prev_t = (hx, hy), t
        speed = math.hypot(dx, dy) / dt
        tu = self.tuning
        # still: lock the pointer so tremor and noise cannot nudge it (a click lands exactly where you stopped)
        if speed < tu.still_speed:
            self._still += 1
            if self._still >= tu.still_frames and not self.locked:
                self.locked, self._lock_at = True, (hx, hy)
        else:
            self._still = 0
        if self.locked:
            # Only a deliberate movement unlocks: far enough AND fast enough. Slow wander of a resting hand (tremor,
            # breathing) moved a locked pointer before this; on the user's recorded tremor it drifted 28 px.
            far = self._lock_at is None or math.hypot(hx - self._lock_at[0], hy - self._lock_at[1]) >= tu.unlock_px
            if not (far and speed >= tu.unlock_speed):
                return
            self.locked, self._lock_at = False, None
        if not may_move:
            return
        g = self.gain(speed)
        x2, y2 = self._clamp(self._fpos[0] + dx * g * tu.x_scale, self._fpos[1] + dy * g * tu.y_scale)
        self._fpos = [x2, y2]

    def _remember(self, t: float) -> None:
        if self._fpos is not None:
            self._trail.append((t, self._fpos[0], self._fpos[1]))
            while self._trail and self._trail[0][0] < t - 2 * REWIND_S:
                self._trail.pop(0)

    def _rewind(self, since: float, t: float) -> None:
        """Pinching bends the index toward the thumb, and with finger steering that moved the pointer just before the
        click. Put the pointer back where it was when the fingers began to close (at most REWIND_S ago)."""
        if self._fpos is None or not self._trail:
            return
        since = max(since, t - REWIND_S)
        old = [p for p in self._trail if p[0] <= since] or self._trail[:1]
        _t, x, y = old[-1]
        self._fpos = [x, y]
        self._trail.clear()

    def reset_motion(self) -> None:
        self._fx.reset(); self._fy.reset(); self._ax.reset(); self._ay.reset()
        self._last_raw = None
        self._prev = None
        self._still = 0
        self.locked, self._lock_at = False, None
        self._trail.clear()

    # ── doing it ─────────────────────────────────────────────────────────────
    def _do(self, name: str, *args):
        if self.preview:
            self.actions.append((name,) + tuple(args))
            self._alt = name == "switch" or (self._alt and name not in ("switch_end", "switch_cancel"))
            return "maximize" if name == "maximize" else (True if name == "minimize" else None)
        from core import inputs
        if name == "move":
            if self._glide is None:
                self._glide = _Glide(0.015 + 0.035 * max(0.0, min(1.0, self.cfg.smoothing)))
            self._glide.set(*args)
        elif name == "down":
            self._snap()
            inputs.mouse_down("left")
        elif name == "up":
            inputs.mouse_up("left")
        elif name == "click":
            self._snap()
            inputs.click(*args, button="left", clicks=1, fast=True)
        elif name == "double":
            self._snap()
            inputs.double_click(*args, fast=True)
        elif name == "right_click":
            self._snap()
            inputs.right_click(*args, fast=True)
        elif name == "scroll":
            inputs.scroll(args[0], fast=True)
        elif name == "switch":                       # window mode: Alt stays down so the Windows switcher stays open
            if not self._alt:
                inputs.key_down("alt")
                self._alt = True
            inputs.press("shift+tab" if args[0] < 0 else "tab")
        elif name in ("switch_end", "switch_cancel"):
            if name == "switch_cancel" and self._alt:
                inputs.press("esc")
            self._release_alt()
        elif name == "maximize":
            return inputs.toggle_maximize_foreground() or None
        elif name == "minimize":
            return inputs.minimize_foreground() or None

    def _release_alt(self) -> None:
        if self._alt:
            self._alt = False
            from core import inputs
            inputs.key_up("alt")

    def _snap(self) -> None:
        if self._glide is not None:
            self._glide.snap()

    def _set_pos(self, p: tuple[int, int]) -> None:
        if self.pos is None or p != self.pos:
            self._do("move", *p)
            self.pos = p

    def apply(self, events: list[Event], t: float) -> list[str]:
        """Carry out one frame's events. -> names of what was done (for the HUD)."""
        done = []
        with self._lock:
            if self.failsafe is not None:
                raise self.failsafe                          # the glide thread hit PyAutoGUI's fail-safe: stop
            anchor = next((e for e in events if e.kind == "anchor"), None)
            move = next((e for e in events if e.kind == "move"), None)
            # Reset BEFORE consuming a newly found hand. The old anchor belongs to
            # a different tracking interval and must never become a large movement.
            if anchor is None or any(e.kind in ("found", "lost", "pause", "resume") for e in events):
                self.reset_motion()
            if self.cfg.mode == "relative":
                if anchor is not None:
                    hold = next((e for e in events if e.kind == "hold"), None)
                    self._relative(anchor.x, anchor.y, t, move is not None and hold is None)
                    if hold is not None:
                        self._rewind(hold.t or t, t)
                        move = move or anchor
                    else:
                        self._remember(t)
                    if move is not None and self._fpos is not None:
                        self._set_pos((int(round(self._fpos[0])), int(round(self._fpos[1]))))
            elif move is not None:
                p = self.map(move.x, move.y, t)
                if self.pos is None or math.hypot(p[0] - self.pos[0], p[1] - self.pos[1]) >= self.cfg.dead_px:
                    self._set_pos(p)
            for e in events:
                k = e.kind
                if k == "click":
                    if self.pos is not None:
                        self._do("click", *self.pos)
                        self._click_pos, self._click_at = self.pos, t
                        done.append("click")
                elif k == "double_click":
                    at = self._click_pos if self._click_pos is not None else self.pos
                    if at is not None:
                        # Windows joins two clicks into a double click only if they come within its double-click time
                        # (340 ms on this PC). Close enough: one more click completes the pair. Too late: a complete
                        # double click is sent (two clicks a few milliseconds apart) on the same pixel.
                        gap_ms = (t - self._click_at) * 1000              # frame times (time.monotonic in the service)
                        if gap_ms < self.double_click_ms - 60:
                            self._do("click", *at)
                        else:
                            self._do("double", *at)
                        self._click_pos, self._click_at = at, -1e9
                        done.append("double click")
                elif k == "right_click":
                    if self.pos is not None:
                        self._do("right_click", *self.pos)
                        done.append("right click")
                elif k == "drag_start":
                    if not self.dragging and self.pos is not None:
                        self._do("down")
                        self.dragging = True
                        done.append("drag")
                elif k == "drag_end":
                    if self.dragging:
                        self._do("up")
                        self.dragging = False
                        done.append("drop")
                elif k == "scroll":
                    self._do("scroll", e.amount)
                    done.append(f"scroll {'up' if e.amount > 0 else 'down'}")
                elif k == "window_mode":
                    done.append("window mode")
                elif k in ("maximize", "minimize"):
                    r = self._do(k)
                    done.append({"maximize": "maximize", "restore": "restore"}.get(r, "minimize") if r else "no window")
                elif k == "switch_step":
                    self._do("switch", e.amount)
                    done.append("next window" if e.amount > 0 else "previous window")
                elif k in ("switch_end", "switch_cancel"):
                    self._do(k)
                    done.append("switched" if k == "switch_end" else "cancelled")
                elif k == "window_cancel":
                    done.append("cancelled")
                elif k in ("lost", "pause"):
                    self.release()
        return done

    def release(self) -> None:
        """Let go of the left button (and Alt) if this controller pressed it. Never raises."""
        if self._alt:
            try:
                if self.preview:
                    self.actions.append(("alt_up",))
                    self._alt = False
                else:
                    self._release_alt()
            except Exception:
                self._alt = False
        if self.dragging:
            try:
                self._do("up")
            except Exception:
                pass
            self.dragging = False
            if not self.preview:            # belt and braces, only for a press this controller made
                try:
                    from core import inputs
                    inputs.release_buttons(("left",))
                except Exception:
                    pass

    def close(self) -> None:
        """Stop the glide thread (Air Cursor stopped)."""
        self.release()
        if self._glide is not None:
            self._glide.stop()
            self._glide = None


def _double_click_ms() -> int:
    """Windows' double-click time (Control Panel → Mouse). 500 when it cannot be read."""
    try:
        import ctypes
        return int(ctypes.windll.user32.GetDoubleClickTime())  # type: ignore[attr-defined]
    except Exception:
        return 500
