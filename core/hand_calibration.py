"""
core/hand_calibration.py — learn where your hand moves comfortably and how you pinch.

Three steps, each about two seconds, run while Air Cursor tracks in preview mode (the mouse is not used):
    1. point at the TOP-LEFT target and hold still        -> one corner of the movement region
    2. point at the BOTTOM-RIGHT target and hold still    -> the other corner
    3. pinch thumb and index together, then open, twice   -> your own pinch distance (sets the click threshold)

A step completes only when the fingertip has been still (spread under 2% of the picture) for a second, so a hand
that is still moving cannot be recorded by accident. The result is saved with the other Air Cursor settings.
"""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from typing import Optional

from core.gesture_engine import features

STEPS = ("top_left", "bottom_right", "pinch")
PROMPTS = {
    "top_left": "Point your index finger at the TOP-LEFT target and hold still.",
    "bottom_right": "Now point at the BOTTOM-RIGHT target and hold still.",
    "pinch": "Pinch thumb and index together, then open your hand. Do it twice.",
    "done": "Calibration saved.",
}
HOLD_SECONDS = 1.0
STILL_SPREAD = 0.02
MARGIN = 0.03


@dataclass
class Calibration:
    step: int = 0
    corners: dict = field(default_factory=dict)
    _buf: list = field(default_factory=list)
    _closed: list = field(default_factory=list)
    _open: list = field(default_factory=list)
    _pinches: int = 0
    _was_closed: bool = False
    message: str = PROMPTS["top_left"]
    notice: str = ""                       # why the calibration had to start again (kept until a corner is recorded)
    result: Optional[dict] = None
    progress: float = 0.0

    @property
    def name(self) -> str:
        return STEPS[self.step] if self.step < len(STEPS) else "done"

    def feed(self, hand, now: float) -> None:
        """One tracked frame. hand: a core.hand_tracker.Hand or None."""
        if self.result is not None:
            return
        if hand is None:
            self._buf.clear()
            self.progress = 0.0
            return
        f = features(hand)
        if self.name in ("top_left", "bottom_right"):
            lead = (self.notice + " ") if self.notice else ""
            if f.pose != "point":
                self._buf.clear()
                self.progress = 0.0
                self.message = lead + PROMPTS[self.name] + " (index finger only)"
                return
            self.message = lead + PROMPTS[self.name]
            self._buf.append((now, f.tip))
            self._buf = [(t, p) for t, p in self._buf if now - t <= HOLD_SECONDS]
            xs, ys = [p[0] for _t, p in self._buf], [p[1] for _t, p in self._buf]
            span = now - self._buf[0][0]
            still = max(xs) - min(xs) < STILL_SPREAD and max(ys) - min(ys) < STILL_SPREAD
            self.progress = min(1.0, span / HOLD_SECONDS) if still else 0.0
            if still and span >= HOLD_SECONDS * 0.95 and len(self._buf) >= 8:
                self.corners[self.name] = (statistics.median(xs), statistics.median(ys))
                self.notice = ""
                self._buf.clear()
                self.progress = 0.0
                self.step += 1
                self.message = PROMPTS[self.name]
        elif self.name == "pinch":
            g = f.pinch_index                  # in the picture: closed 0.03-0.17, open 0.6-1.5 on the real test
            if g < 0.25 and f.gap3[0] < 0.65:  # closed
                self._closed.append(g)
                self._was_closed = True
            elif g > 0.5:                      # clearly open: a closed-then-open is one pinch
                self._open.append(g)
                if self._was_closed:
                    self._pinches += 1
                    self._was_closed = False
            self.progress = min(1.0, self._pinches / 2)
            if self._pinches >= 2 and len(self._closed) >= 3 and len(self._open) >= 3:
                self._finish()

    def _finish(self) -> None:
        (x0, y0), (x1, y1) = self.corners["top_left"], self.corners["bottom_right"]
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        region = [max(0.0, x0 - MARGIN), max(0.0, y0 - MARGIN), min(1.0, x1 + MARGIN), min(1.0, y1 + MARGIN)]
        if region[2] - region[0] < 0.15 or region[3] - region[1] < 0.15:
            self.step, self.corners = 0, {}
            self._closed, self._open, self._pinches = [], [], 0
            self.notice = "Those two points were too close together: reach further into each corner."
            self.message = self.notice + " " + PROMPTS["top_left"]
            return
        closed = statistics.median(self._closed)
        opened = statistics.median(self._open)
        pinch_on = min(0.30, max(0.10, closed * 2.5, closed + 0.06))
        pinch_off = min(0.55, max(pinch_on + 0.12, min(opened * 0.5, pinch_on * 2.0)))
        self.result = {"region": [round(v, 3) for v in region], "pinch_on": round(pinch_on, 3), "pinch_off": round(pinch_off, 3),
                       "calibrated": True, "calibrated_at": time.strftime("%Y-%m-%d %H:%M")}
        self.step = len(STEPS)
        self.progress = 1.0
        self.message = PROMPTS["done"]
