"""
core/hand_tracker.py — 21 hand landmarks per frame, on this PC (MediaPipe Hand Landmarker).

Nothing leaves the computer: frames go to a local model file (models/hand_landmarker.task, Google's official
float16 model, sha256 below) and only the landmark numbers come back.

Optional: when mediapipe or the model is missing, available() says why and JARVIS runs as before without Air Cursor.

Coordinates: the frame is flipped left-right before it is analysed, as a selfie preview is. Then
  * x grows to the user's right, so moving the hand right moves the pointer right;
  * MediaPipe's "Left"/"Right" label means the user's own left/right hand (it assumes a mirrored picture).
"""
from __future__ import annotations

import hashlib
import importlib.util
import sys
import threading
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent
MODEL_PATH = BASE_DIR / "models" / "hand_landmarker.task"
MODEL_SHA256 = "fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1"     # float16/1, checked 14 Nov 2026

WRIST, THUMB_TIP, INDEX_MCP, INDEX_PIP, INDEX_TIP = 0, 4, 5, 6, 8
MIDDLE_MCP, MIDDLE_PIP, MIDDLE_TIP, RING_PIP, RING_TIP, PINKY_PIP, PINKY_TIP = 9, 10, 12, 14, 16, 18, 20
THUMB_IP, THUMB_MCP = 3, 2
RING_MCP, PINKY_MCP = 13, 17


@dataclass
class Hand:
    landmarks: list                    # 21 x (x, y, z), x and y in 0..1 of the (mirrored) frame
    side: str = "Right"                # the user's own hand
    score: float = 1.0                 # handedness confidence
    world: Optional[list] = None       # 21 x (x, y, z) in metres around the hand's centre: true 3D shape, whichever way the hand faces
    aspect: float = 4 / 3


@dataclass
class TrackResult:
    hands: list = field(default_factory=list)
    ms: float = 0.0                    # model time for this frame


_import_lock = threading.Lock()
_mp = None
_REPAIR = "From the JARVIS folder, run: python setup.py --air-cursor"


def _import_mediapipe():
    """Import mediapipe's vision tasks. Its vision package imports matplotlib for drawing helpers that are never used
    here. On a slim installation a stand-in covers those drawing imports and is then removed."""
    global _mp
    with _import_lock:
        if _mp is not None:
            return _mp
        if importlib.util.find_spec("mediapipe") is None:
            raise RuntimeError(f"The hand-tracking package (mediapipe) is missing. {_REPAIR}")
        stubbed = []
        if importlib.util.find_spec("matplotlib") is None:
            for name in ("matplotlib", "matplotlib.pyplot"):
                sys.modules[name] = types.ModuleType(name)
                stubbed.append(name)
            sys.modules["matplotlib"].pyplot = sys.modules["matplotlib.pyplot"]  # type: ignore[attr-defined]
        try:
            import mediapipe as mp
            from mediapipe.tasks.python import BaseOptions, vision
            _mp = (mp, BaseOptions, vision)
        except Exception as e:
            raise RuntimeError(f"MediaPipe could not load ({type(e).__name__}: {e}). {_REPAIR}") from e
        finally:
            for n in stubbed:
                sys.modules.pop(n, None)
        return _mp


def model_ok(path: Path = MODEL_PATH) -> tuple[bool, str]:
    if not path.exists():
        return False, f"The hand model is missing ({path.name}). Restore it in the models folder."
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as e:
        return False, f"The hand model could not be read ({e})."
    if digest != MODEL_SHA256:
        return False, "The hand model file does not match the official one (checksum differs); it was not loaded."
    return True, ""


def available() -> tuple[bool, str]:
    """(usable, reason when not)."""
    ok, why = model_ok()
    if not ok:
        return False, why
    try:
        _import_mediapipe()
    except RuntimeError as e:
        return False, str(e)
    return True, ""


class HandTracker:
    def __init__(self, max_hands: int = 1, min_detect: float = 0.6, min_presence: float = 0.6, min_track: float = 0.5):
        """max_hands=1 by default: with 2, MediaPipe runs its palm detector on every frame while only one hand is in
        view (looking for the second), which cost about 20 ms a frame on this PC. 2 is used when a side is chosen."""
        ok, why = model_ok()
        if not ok:
            raise RuntimeError(why)
        self._mp, BaseOptions, vision = _import_mediapipe()
        opts = vision.HandLandmarkerOptions(
            base_options=BaseOptions(model_asset_path=str(MODEL_PATH)), running_mode=vision.RunningMode.VIDEO,
            num_hands=max_hands, min_hand_detection_confidence=min_detect, min_hand_presence_confidence=min_presence,
            min_tracking_confidence=min_track)
        self._lm = vision.HandLandmarker.create_from_options(opts)
        self._last_ts = -1

    def process(self, frame_bgr, ts_seconds: float) -> TrackResult:
        """frame_bgr: an OpenCV frame as captured (not mirrored). -> hands, mirrored so x grows to the user's right."""
        import time
        import cv2
        rgb = cv2.cvtColor(cv2.flip(frame_bgr, 1), cv2.COLOR_BGR2RGB)
        ts_ms = int(ts_seconds * 1000)
        if ts_ms <= self._last_ts:                     # VIDEO mode needs strictly increasing timestamps
            ts_ms = self._last_ts + 1
        self._last_ts = ts_ms
        t = time.perf_counter()
        res = self._lm.detect_for_video(self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb), ts_ms)
        ms = (time.perf_counter() - t) * 1000
        hands = []
        worlds = res.hand_world_landmarks or []
        for i, lms in enumerate(res.hand_landmarks or []):
            side, score = "Right", 0.0
            if res.handedness and i < len(res.handedness) and res.handedness[i]:
                c = res.handedness[i][0]
                side, score = (c.category_name or "Right"), float(c.score or 0.0)
            world = [(p.x, p.y, p.z) for p in worlds[i]] if i < len(worlds) else None
            hands.append(Hand([(p.x, p.y, p.z) for p in lms], side, score, world, rgb.shape[1] / rgb.shape[0]))
        return TrackResult(hands, ms)

    def close(self) -> None:
        try:
            self._lm.close()
        except Exception:
            pass
