"""
core/air_cursor.py — Air Cursor: move and click the Windows pointer with your hand in front of the webcam.

    camera (core/camera_manager.py, shared) -> hand landmarks (core/hand_tracker.py, local model)
        -> gestures (core/gesture_engine.py) -> pointer actions (core/cursor_controller.py -> core/inputs.py)

All of it runs on one worker thread; the Qt window and the voice loop are never blocked. Each frame is processed as
it arrives and older frames are skipped, so a slow frame can never build a backlog.

Safety
    * Off when JARVIS starts. Only the Start button, a typed command or a spoken command starts it.
    * The camera is open only while Air Cursor (or another camera feature) is running.
    * Stop: the Stop button, "stop air cursor" (voice or typed), the Ctrl+Alt+X hotkey, or pushing the real mouse into
      a screen corner (PyAutoGUI's fail-safe, left on). Every stop releases the left button if Air Cursor pressed it.
    * Losing the hand freezes the pointer and releases a drag.
    * Frames are never saved, recorded or sent anywhere.

Settings live under "air_cursor" in config/api_keys.json (nothing else in that file is touched); the camera is the
existing "camera_index" setting.
"""
from __future__ import annotations

import atexit
import ctypes
import math
import platform
import threading
import time
from collections import deque
from typing import Callable, Optional

from core.cursor_controller import CursorConfig, CursorController
from core.gesture_engine import GestureConfig, GestureEngine

_WIN = platform.system() == "Windows"

DEFAULTS = {
    # Easy mode (4 Dec 2026) moves only for a clean pointing pose and pauses on an open hand; on the user's live camera
    # test it never moved (0 px) while the original mode tuned on their hand did. Opt-in, not the default.
    "easy": False, "reverse_scroll": False, "monitor": "",
    "region": [0.18, 0.15, 0.82, 0.70], "sensitivity": 1.0, "speed": 1.0, "smoothing": 0.5,
    "pinch_on": 0.23, "pinch_off": 0.29, "click_max": 1.0, "double_window": 0.6,
    "right_gesture": "thumb_middle", "active_hand": "any", "pause_hold": 0.8, "scroll_gain": 9.0,
    "calibrated": False, "calibrated_at": "", "allowed": True, "pointer_mode": "relative", "palm_pause": False,
    "steer": "finger",               # finger: move just the index finger (15 Nov 2026, the user's request); hand: the whole hand
}
LIMITS = {"sensitivity": (0.5, 2.0), "speed": (0.5, 2.0), "smoothing": (0.0, 1.0), "pinch_on": (0.08, 0.40),
          "pinch_off": (0.15, 0.60), "click_max": (0.4, 2.0), "double_window": (0.25, 0.8), "pause_hold": (0.4, 2.0),
          "scroll_gain": (2.0, 25.0)}


def load_settings() -> dict:
    try:
        from memory.config_manager import get_pref
        saved = get_pref("air_cursor", {}) or {}
    except Exception:
        saved = {}
    out = dict(DEFAULTS)
    if isinstance(saved, dict):
        try:
            version = int(saved.get("version", 1) or 1)
        except (TypeError, ValueError, OverflowError):
            version = 1
        if version < SETTINGS_VERSION:
            # 15 Nov 2026: scroll_gain changed meaning (hold-to-scroll speed) and the double-click window moved to 0.6 s.
            # Earlier saves wrote every value, defaults included, so those two are refreshed; the user's own choices
            # (smoothing, sensitivity, ...) are kept.
            saved = {k: v for k, v in saved.items() if k not in ("scroll_gain", "double_window")}
        if version < 3 and not saved.get("calibrated"):
            # Pinch thresholds re-measured on the user's hand (15 Nov 2026); a calibration, when done, keeps its own.
            saved = {k: v for k, v in saved.items() if k not in ("pinch_on", "pinch_off")}
        if version < 7:
            # Easy mode was on by default from 4 Dec 2026 until version 7, so a saved "easy": true is that default, not a choice.
            saved = {k: v for k, v in saved.items() if k != "easy"}
        if version < 6 and not saved.get("calibrated"):
            # The pinch slider used to set release = pinch + 0.17 (0.38+): with the user's thumb resting ~0.30-0.35 from
            # the index, pinches never let go and clicks were lost (live check of 15 Nov 2026). Version 5 saves could
            # still hold 0.38: clean() turned the default 0.29 into it (float rounding, fixed 4 Dec 2026).
            try:
                if float(saved.get("pinch_off", 0)) - float(saved.get("pinch_on", DEFAULTS["pinch_on"])) > 0.1:
                    saved = {**saved, "pinch_off": float(saved.get("pinch_on", DEFAULTS["pinch_on"])) + 0.06}
            except Exception:
                saved = {k: v for k, v in saved.items() if k != "pinch_off"}
        out.update({k: v for k, v in saved.items() if k in DEFAULTS})
    return clean(out)


SETTINGS_VERSION = 7                  # 4: "steer" added (older saves have none, so they get finger steering); 5, 6: pinch_off fix;
                                      # 7: easy mode off by default


def clean(s: dict) -> dict:
    """Bring every value into range; a damaged or hand-edited setting can never make the pointer unusable."""
    out = {**DEFAULTS, **s}
    for k, (lo, hi) in LIMITS.items():
        try:
            value = float(out[k])
            if not math.isfinite(value):
                raise ValueError("non-finite setting")
            out[k] = float(min(hi, max(lo, value)))
        except Exception:
            out[k] = DEFAULTS[k]
    # Rounded: 0.23 + 0.06 is 0.29000000000000004, so the default 0.29 used to fail this and became 0.38 (lost clicks).
    if round(out["pinch_off"], 6) < round(out["pinch_on"] + 0.06, 6):
        out["pinch_off"] = min(LIMITS["pinch_off"][1], round(out["pinch_on"] + 0.06, 6))
    try:
        r = [float(v) for v in out["region"]]
        if len(r) != 4 or not all(math.isfinite(v) for v in r):
            raise ValueError("invalid region")
        r = [min(0.95, max(0.0, r[0])), min(0.95, max(0.0, r[1])), min(1.0, max(0.05, r[2])), min(1.0, max(0.05, r[3]))]
        if r[2] - r[0] < 0.15 or r[3] - r[1] < 0.15:
            raise ValueError
        out["region"] = r
    except Exception:
        out["region"] = list(DEFAULTS["region"])
    out["palm_pause"] = bool(out.get("palm_pause", False))
    out["easy"] = bool(out["easy"])
    out["reverse_scroll"] = bool(out["reverse_scroll"])
    if not isinstance(out["monitor"], str) or len(out["monitor"]) > 80:
        out["monitor"] = ""
    if out.get("pointer_mode") not in ("relative", "absolute"):
        out["pointer_mode"] = "relative"
    if out.get("steer") not in ("finger", "hand"):
        out["steer"] = "finger"
    if out["right_gesture"] not in ("thumb_middle", "thumb_ring"):
        out["right_gesture"] = "thumb_middle"
    if out["active_hand"] not in ("any", "right", "left"):
        out["active_hand"] = "any"
    return out


def save_settings(s: dict) -> dict:
    s = clean({**load_settings(), **s})
    from memory.config_manager import save_pref
    save_pref("air_cursor", {**s, "version": SETTINGS_VERSION})
    return s


class _Hotkey:
    """Ctrl+Alt+X anywhere in Windows stops Air Cursor (RegisterHotKey on its own message thread)."""
    MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, VK_X, WM_HOTKEY, WM_QUIT = 0x1, 0x2, 0x4000, 0x58, 0x0312, 0x0012

    def __init__(self, on_press: Callable[[], None]):
        self._on, self._tid, self.ok = on_press, 0, False
        self._ready = threading.Event()
        self._t: Optional[threading.Thread] = None

    def start(self) -> bool:
        if not _WIN:
            return False
        self._t = threading.Thread(target=self._run, daemon=True, name="air-cursor-hotkey")
        self._t.start()
        self._ready.wait(1.0)
        return self.ok

    def _run(self) -> None:
        from ctypes import wintypes
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32  # type: ignore[attr-defined]
        self._tid = kernel32.GetCurrentThreadId()
        self.ok = bool(user32.RegisterHotKey(None, 0xAC01, self.MOD_CONTROL | self.MOD_ALT | self.MOD_NOREPEAT, self.VK_X))
        self._ready.set()
        if not self.ok:
            return
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY:
                    threading.Thread(target=self._on, daemon=True).start()
        finally:
            user32.UnregisterHotKey(None, 0xAC01)

    def stop(self) -> None:
        if self._tid and _WIN:
            ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)  # type: ignore[attr-defined]


class AirCursor:
    def __init__(self, camera=None, tracker_factory=None, inputs_preview: Optional[bool] = None):
        from core.camera_manager import CAMERA
        self.camera = camera or CAMERA
        self._tracker_factory = tracker_factory
        self._tracker = None
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.settings = load_settings()
        self.engine = GestureEngine(self._gesture_cfg())
        self.controller = CursorController(self._cursor_cfg(), preview=True)
        self.preview = True
        self.error = ""
        self.last_action, self._last_action_at = "", 0.0
        self.stats = {"fps": 0.0, "latency_ms": 0.0, "model_ms": 0.0, "frames": 0}
        self._lat: deque = deque(maxlen=60)
        self._model: deque = deque(maxlen=60)
        self._status_fns: list[Callable[[dict], None]] = []
        self._frame_fns: list[Callable] = []
        self._hand_fns: list[Callable] = []
        self.ui_hooks: dict[str, Callable] = {}          # "calibrate" -> shows the calibration screen (set by the UI)
        self._hotkey: Optional[_Hotkey] = None
        self._hand_seen = False
        self._started_at = 0.0
        atexit.register(self.shutdown)

    # ── configuration ────────────────────────────────────────────────────────
    def _gesture_cfg(self) -> GestureConfig:
        s = self.settings
        return GestureConfig(easy=s["easy"], reverse_scroll=s["reverse_scroll"], pinch_on=s["pinch_on"], pinch_off=s["pinch_off"], click_max=s["click_max"],
                             double_window=s["double_window"], right_gesture=s["right_gesture"],
                             active_hand=s["active_hand"], pause_hold=s["pause_hold"], scroll_gain=s["scroll_gain"],
                             palm_pause=bool(s["palm_pause"]), steer=self._steer())

    def _cursor_cfg(self) -> CursorConfig:
        s = self.settings
        return CursorConfig(region=tuple(s["region"]), sensitivity=s["sensitivity"], speed=s["speed"], smoothing=s["smoothing"],
                            mode=s["pointer_mode"], steer=self._steer(), monitor=s["monitor"])

    def _steer(self) -> str:
        """Finger steering is a touchpad-style (relative) mode; direct mode always uses the hand's position."""
        return self.settings["steer"] if self.settings["pointer_mode"] == "relative" else "hand"

    def _new_controller(self, preview: bool) -> CursorController:
        start = None
        if not preview:
            try:                                            # touchpad-style: carry on from wherever the mouse already is
                from core import inputs
                start = inputs.position()
            except Exception:
                start = None
        return CursorController(self._cursor_cfg(), preview=preview, start=start)

    def update_settings(self, **changes) -> dict:
        """Change and save settings; applied to a running Air Cursor at once."""
        with self._lock:
            self.settings = save_settings(changes)
            paused = self.engine.paused
            if self.engine.cfg.easy != self.settings["easy"]:
                self.controller.release()
                self.engine.reset()
            self.engine.cfg = self._gesture_cfg()
            self.engine.left.on, self.engine.left.off = self.engine.cfg.pinch_on, self.engine.cfg.pinch_off
            self.engine.right.on, self.engine.right.off = self.engine.cfg.pinch_on, self.engine.cfg.pinch_off
            self.engine.paused = paused
            mode_changed = (self.controller.cfg.mode != self.settings["pointer_mode"]
                            or self.controller.cfg.monitor != self.settings["monitor"]
                            or self.controller.cfg.steer != self._steer())
            self.controller.cfg = self._cursor_cfg()
            self.controller.apply_smoothing()
            if mode_changed:
                self.controller._screen_checked = 0
                self.controller.reset_motion()
        self._emit_status()
        return self.settings

    # ── listeners (the UI) ───────────────────────────────────────────────────
    def on_status(self, fn: Callable[[dict], None]) -> Callable[[], None]:
        """fn(status) on every change and about 5 times a second while running. Returns an unregister function."""
        self._status_fns.append(fn)
        return lambda: self._status_fns.remove(fn) if fn in self._status_fns else None

    def on_frame(self, fn: Callable) -> Callable[[], None]:
        """fn(annotated_bgr_frame) about 12 times a second while running. Returns a function that unregisters it."""
        self._frame_fns.append(fn)
        return lambda: self._frame_fns.remove(fn) if fn in self._frame_fns else None

    def on_hand(self, fn: Callable) -> Callable[[], None]:
        """fn(hand_or_None, engine_info) every frame (calibration). Returns an unregister function."""
        self._hand_fns.append(fn)
        return lambda: self._hand_fns.remove(fn) if fn in self._hand_fns else None

    # ── control ──────────────────────────────────────────────────────────────
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def available(self) -> tuple[bool, str]:
        if self._tracker_factory is not None:
            return True, ""
        from core import hand_tracker
        return hand_tracker.available()

    def start(self, preview: bool = False) -> str:
        """preview=True: track and show gestures, but never move or click the real mouse."""
        ok, why = self.available()
        if not ok:
            self.error = why
            self._emit_status()
            return f"Air Cursor is not available: {why}"
        if not self.settings.get("allowed", True):
            return "Air Cursor is switched off in Settings → Air Cursor. Turn it on there first."
        with self._lock:
            if self.running:
                if preview != self.preview:
                    self.controller.close()
                    self.preview = preview
                    self.controller = self._new_controller(preview)
                    self.engine = GestureEngine(self._gesture_cfg())
                    self._sync_hotkey()
                    self._emit_status()
                    return "Air Cursor switched to " + ("preview (no mouse actions)." if preview else "live control of the mouse.")
                return "Air Cursor is already running."
            if self._thread is not None and self._thread.is_alive():
                return "Air Cursor is still stopping. Try Start again in a moment."
            self.error = ""
            self.preview = preview
            self.settings = load_settings()
            self.engine = GestureEngine(self._gesture_cfg())
            self._lat.clear()
            self._model.clear()
            self.stats = {"fps": 0.0, "latency_ms": 0.0, "model_ms": 0.0, "frames": 0}
            self.controller = self._new_controller(preview)
            self._stop = threading.Event()
            self._started_at = time.monotonic()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), daemon=True, name="air-cursor")
            self._thread.start()
            self._sync_hotkey()
        self._emit_status()
        return ("Air Cursor started in preview: your hand is tracked but the mouse is not moved." if preview else
                "Air Cursor is on. Point with your index finger to move, pinch thumb and index to click. "
                "Stop it any time with Ctrl+Alt+X or by saying 'stop Air Cursor'.")

    def _sync_hotkey(self) -> None:
        if self.preview and self._hotkey is not None:
            self._hotkey.stop()
            self._hotkey = None
        if not self.preview and self._hotkey is None:
            self._hotkey = _Hotkey(lambda: self.stop("Ctrl+Alt+X"))
            if not self._hotkey.start():
                self._hotkey = None

    def stop(self, reason: str = "user") -> str:
        with self._lock:
            was = self._thread is not None and self._thread.is_alive()
            self._stop.set()
            t = self._thread
            self.controller.close()
        if t is not None and t is not threading.current_thread():
            t.join(3.0)
        with self._lock:
            if self._thread is t and self._hotkey is not None:
                self._hotkey.stop()
                self._hotkey = None
        if reason not in ("user", "shutdown") and was:
            print(f"[AirCursor] stopped: {reason}")
        self._emit_status()
        return "Air Cursor stopped." if was else "Air Cursor was not running."

    def pause(self) -> str:
        if not self.running:
            return "Air Cursor is not running."
        with self._lock:
            self.engine.pause(time.monotonic())
            self.controller.release()
        self._emit_status()
        return "Air Cursor paused. Point with your index finger, or say 'resume Air Cursor', to continue."

    def resume(self) -> str:
        if not self.running:
            return "Air Cursor is not running."
        with self._lock:
            self.engine.resume()
            self.controller.reset_motion()
        self._emit_status()
        return "Air Cursor resumed."

    def shutdown(self) -> None:
        """Application exit: stop, release the button and the camera, free the model."""
        try:
            self.stop("shutdown")
        finally:
            if self._tracker is not None and not (self._thread and self._thread.is_alive()):
                try:
                    self._tracker.close()
                except Exception:
                    pass
                self._tracker = None

    # ── status ───────────────────────────────────────────────────────────────
    def status(self) -> dict:
        cam = self.camera.status()
        info = dict(self.engine.info)
        return {
            "running": self.running, "preview": self.preview, "paused": self.engine.paused,
            "camera": cam["state"], "camera_index": cam["index"], "camera_error": cam["error"],
            "hand": self._hand_seen and self.running, "gesture": info.get("pose", "none"), "mode": info.get("mode", "idle"),
            "side": info.get("side", ""), "confidence": info.get("score", 0.0),
            "fps": round(self.stats["fps"], 1), "latency_ms": round(self.stats["latency_ms"], 1),
            "model_ms": round(self.stats["model_ms"], 1), "calibrated": bool(self.settings.get("calibrated")),
            "last_action": self.last_action if time.monotonic() - self._last_action_at < 1.5 else "",
            "dragging": self.controller.dragging, "error": self.error, "region": list(self.settings["region"]),
        }

    def _emit_status(self) -> None:
        st = self.status()
        for fn in list(self._status_fns):
            try:
                fn(st)
            except Exception:
                pass

    # ── the worker ───────────────────────────────────────────────────────────
    def _make_tracker(self):
        if (self._tracker_factory is None and self._tracker is not None
                and getattr(self, "_tracker_hands", None) != self.settings["active_hand"]):
            self._tracker.close()
            self._tracker = None
        if self._tracker is None:
            if self._tracker_factory is not None:
                self._tracker = self._tracker_factory()
            else:
                from core.hand_tracker import HandTracker
                self._tracker = HandTracker(max_hands=1 if self.settings["active_hand"] == "any" else 2)
                self._tracker_hands = self.settings["active_hand"]
        return self._tracker

    def _run(self, stop: threading.Event) -> None:
        sub = None
        frames, t_rate, t_status, t_frame = 0, time.monotonic(), 0.0, 0.0
        t_log, lost, seen_frames = time.monotonic(), 0, 0          # a line in the log every 15 s: evidence when it misbehaves
        try:
            self._make_tracker()
            sub = self.camera.subscribe("air-cursor")
            while not stop.is_set():
                frame, ts, _seq = sub.wait(timeout=0.5)
                now = time.monotonic()
                if stop.is_set():
                    break
                if frame is None:
                    with self._lock:
                        self.controller.apply(self.engine.update([], now), now)     # frozen; a drag is released once "lost"
                    self._hand_seen = False
                    if now - t_status > 0.3:
                        t_status = now
                        self._emit_status()
                    continue
                res = self._make_tracker().process(frame, ts)
                with self._lock:
                    if stop.is_set():
                        break
                    # Inference can stall under load. Never click from an old pose.
                    if time.monotonic() - ts > 0.25:
                        self.controller.apply(self.engine.update([], time.monotonic()), time.monotonic())
                        self._hand_seen = False
                        if time.monotonic() - t_status > 0.2:
                            t_status = time.monotonic()
                            self.stats["fps"] = 0.0
                            self._emit_status()
                        continue
                    events = self.engine.update(res.hands, now)
                    done = self.controller.apply(events, now)
                    hand = self.engine.choose(res.hands) if res.hands else None
                self._hand_seen = hand is not None
                seen_frames += 1
                lost += 0 if hand is not None else 1
                if now - t_log >= 15.0:
                    print(f"[AirCursor] {self.stats['fps']:.0f} fps, delay {self.stats['latency_ms']:.0f} ms, hand model "
                          f"{self.stats['model_ms']:.0f} ms, no hand in {100 * lost // max(1, seen_frames)}% of frames"
                          f"{' (preview)' if self.preview else ''}")
                    t_log, lost, seen_frames = now, 0, 0
                if done:
                    self.last_action, self._last_action_at = done[-1], now
                t_done = time.monotonic()
                self._lat.append((t_done - ts) * 1000)
                self._model.append(res.ms)
                for fn in list(self._hand_fns):
                    try:
                        fn(hand, dict(self.engine.info))
                    except Exception as e:
                        print(f"[AirCursor] hand listener failed: {e}")
                frames += 1
                if t_done - t_rate >= 1.0:
                    self.stats.update(fps=frames / (t_done - t_rate), latency_ms=sorted(self._lat)[len(self._lat) // 2],
                                      model_ms=sorted(self._model)[len(self._model) // 2])
                    self.stats["frames"] += frames
                    frames, t_rate = 0, t_done
                if self._frame_fns and t_done - t_frame >= 0.08:
                    t_frame = t_done
                    img = annotate(frame, hand, self.engine.info, self.status())
                    for fn in list(self._frame_fns):
                        try:
                            fn(img)
                        except Exception:
                            pass
                if t_done - t_status > 0.2:
                    t_status = t_done
                    self._emit_status()
        except Exception as e:
            if type(e).__name__ == "FailSafeException":
                self.error = "Stopped: the mouse was pushed into a screen corner (safety stop)."
            else:
                self.error = f"Air Cursor stopped after an error: {type(e).__name__}: {e}"
                print(f"[AirCursor] {self.error}")
        finally:
            try:
                self.controller.close()
            except Exception:
                pass
            if sub is not None:
                sub.close()
            with self._lock:
                stop.set()
                self._hand_seen = False
                if self._hotkey is not None:
                    self._hotkey.stop()
                    self._hotkey = None
            self._emit_status()


_CONNECTIONS = [(0, 1), (1, 2), (2, 3), (3, 4), (0, 5), (5, 6), (6, 7), (7, 8), (5, 9), (9, 10), (10, 11), (11, 12),
                (9, 13), (13, 14), (14, 15), (15, 16), (13, 17), (0, 17), (17, 18), (18, 19), (19, 20)]


def annotate(frame, hand, info: dict, st: dict):
    """A small mirrored preview with the hand drawn on it, for the settings page and calibration. In memory only."""
    import cv2
    img = cv2.resize(cv2.flip(frame, 1), (400, 300))
    h, w = img.shape[:2]
    cyan, amber = (255, 212, 0), (0, 190, 255)
    if hand is not None:
        pts = [(int(x * w), int(y * h)) for x, y, _z in hand.landmarks]
        for a, b in _CONNECTIONS:
            cv2.line(img, pts[a], pts[b], cyan, 2, cv2.LINE_AA)
        for i, p in enumerate(pts):
            cv2.circle(img, p, 5 if i in (4, 8, 12, 16, 20) else 3, amber if i in (4, 8) else cyan, -1, cv2.LINE_AA)
    region = st.get("region")
    if region:                                        # the part of the picture that maps to the whole screen
        cv2.rectangle(img, (int(region[0] * w), int(region[1] * h)), (int(region[2] * w), int(region[3] * h)), (90, 90, 90), 1)
    mode = info.get("mode", "idle")
    label = f"{info.get('pose', 'none').upper()}  |  {mode.upper()}"
    cv2.rectangle(img, (0, 0), (w, 24), (10, 10, 10), -1)
    cv2.putText(img, label, (8, 17), cv2.FONT_HERSHEY_SIMPLEX, 0.5, cyan, 1, cv2.LINE_AA)
    if st.get("last_action"):
        cv2.putText(img, st["last_action"].upper(), (8, h - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, amber, 2, cv2.LINE_AA)
    return img


_SERVICE: Optional[AirCursor] = None
_service_lock = threading.Lock()


def service() -> AirCursor:
    global _SERVICE
    with _service_lock:
        if _SERVICE is None:
            _SERVICE = AirCursor()
        return _SERVICE
