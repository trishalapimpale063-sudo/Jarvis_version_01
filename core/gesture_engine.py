"""
core/gesture_engine.py — hand landmarks in, mouse intentions out. No camera, no mouse: pure logic, fully testable.

Gestures (defaults; all timings and thresholds live in GestureConfig and the Air Cursor settings):
    steer      pointing or open hand                             -> the pointer follows the index finger (steer "finger",
               default) or the palm centre (steer "hand")
    lift       fist, hand steering only                          -> the pointer stays; move the hand back
    click      thumb + index pinch, let go within 1 s            -> left click
    double     second pinch closing 0.15-0.6 s after the first   -> double click, sent as the second pinch closes
               was let go, on the same spot
    right      thumb + middle pinch (or thumb + ring, setting)   -> right click, 0.25 s after letting go
    drag       thumb + index pinch, then move the hand at once   -> press, move, release on letting go
    rest       fingers held together over 1 s                    -> nothing (the user rests them so between clicks)
    scroll     V of index + middle; hold the hand above / below  -> steady scrolling, further = faster (hold-to-scroll)
               where the V started
    pause      open palm held 0.8 s, only with palm_pause on     -> nothing happens until you point again

Every distance is divided by the hand's own size (wrist to middle-finger knuckle), so the same pinch counts at
arm's length and close to the camera. Pinches use two thresholds (on / off) and must hold for two frames, so
jitter at the boundary cannot click twice. A pose must be seen on several frames in a row before the mode changes.

When the pinch closes, the pointer is held still and a "hold" event tells the pointer to go back to where it was when
the fingers began to close: pinching bends the index toward the thumb, and with finger steering that alone moved the
pointer ~150 px. After letting go the pointer stays put for SETTLE seconds while the finger springs back.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from core.hand_tracker import (INDEX_MCP, INDEX_TIP, MIDDLE_MCP, MIDDLE_TIP, PINKY_MCP, PINKY_TIP,
                               RING_MCP, RING_TIP, THUMB_TIP, WRIST, Hand)

ASPECT = 640 / 480          # camera frames are 4:3; x and y are each 0..1, so x distances are scaled to match y


@dataclass
class GestureConfig:
    easy: bool = False
    reverse_scroll: bool = False
    pinch_on: float = 0.23            # thumb-tip to fingertip in the picture, in hand sizes, to count as pinched
    pinch_off: float = 0.29           # ... and to count as released (hysteresis). From the recording of 15 Nov 2026: a closed
                                      # pinch 0.07-0.22, the quick re-open between the two pinches of a double click only
                                      # 0.29-0.38, a fully open hand 0.5-1.5. (0.18 / 0.35 missed pinches and merged doubles.)
    pinch_frames: int = 2             # frames a pinch change must hold
    approach: float = 2.0             # pointer is held still once the pinch gap is below pinch_on x this
    click_max: float = 1.0            # s: released within this = click, moved within this = drag; held longer = just resting
    drag_move: float = 0.35           # hand sizes the pinched hand must move before the pointer drags (real still pinches drifted up to 0.29)
    double_window: float = 0.6        # s from letting go of the first pinch to closing the second, on the same spot: double
                                      # click. (0.9 s was tried: the user's separate single clicks were also ~1 s apart and
                                      # turned into double clicks.)
    click_hold_move: float = 0.035    # after a click the pointer stays put (for a double click) unless the hand moves more than this
    right_gesture: str = "thumb_middle"   # or "thumb_ring" when middle-finger pinches are unreliable on a camera
    right_cooldown: float = 0.5
    stable_frames: int = 3            # frames a pose must be seen before the mode changes
    pause_hold: float = 0.8           # s of open palm to pause (only with palm_pause)
    palm_pause: bool = False          # off by default since 15 Nov 2026: the user often holds the hand open while steering,
                                      # and an open palm silently paused everything ("I can't control my cursor")
    resume_hold: float = 0.3          # s of pointing to resume
    lost_after: float = 0.25          # s without a usable hand before it counts as lost
    min_score: float = 0.5            # handedness confidence below this = no usable hand
    min_hand_size: float = 0.06       # smaller (very far away) = no usable hand
    active_hand: str = "any"          # any | right | left
    scroll_gain: float = 9.0          # hold-to-scroll: wheel notches per second at full deflection (scroll_span past the dead zone)
    scroll_dead: float = 0.10         # hand-heights around where the V started in which nothing scrolls
    scroll_span: float = 0.20         # ... and how much further is full speed. On the 15 Nov recording the user held the
                                      # hand only ~0.25 hand-heights off centre (with 0.15 / 0.5 that scrolled ~1 notch/s)
    scroll_max: int = 6               # notches per frame at most
    steer: str = "finger"             # finger: the pointer follows the index fingertip, the hand can stay put (default since
                                      # 15 Nov 2026, "I just want to move my index finger"); hand: it follows the palm centre


@dataclass
class Event:
    kind: str                         # anchor | move | hold | click | double_click | right_click | drag_start | drag_end | scroll |
                                      # scroll_start | scroll_end | pause | resume | lost | found | window_mode | maximize |
                                      # minimize | switch_step (amount +1 next / -1 back) | switch_end | window_cancel
    x: float = 0.0                    # anchor / move: 0..1 in the mirrored frame
    y: float = 0.0
    amount: int = 0                   # scroll: notches, > 0 up
    t: float = 0.0                    # hold: when thumb and index started to come together (the pointer goes back to there)


def _d(a, b, aspect=ASPECT) -> float:
    return math.hypot((a[0] - b[0]) * aspect, a[1] - b[1])


@dataclass
class Features:
    size: float
    index: bool
    middle: bool
    ring: bool
    pinky: bool
    thumb: bool
    pinch_index: float                # thumb-index gap in hand sizes, in the picture (closed 0.03-0.17, open 0.6-1.5 on the real test)
    pinch_middle: float
    pinch_ring: float
    tip: tuple                        # index fingertip (x, y)
    pinch_mid: tuple                  # between thumb tip and index tip
    v_mid: tuple                      # between index and middle tips
    reach: tuple = (0.0, 0.0, 0.0)    # index, middle, ring: total bend in degrees (CURLED_MIN and above = curled into the palm)
    bends: tuple = (0.0, 0.0, 0.0, 0.0)   # index, middle, ring, pinky
    knuckle: tuple = (0.0, 0.0)       # index knuckle: stays put while the fingers pinch and open (tells a drag from a click)
    steer: tuple = (0.0, 0.0)         # direct mode follows this: halfway between index tip and knuckle. On the real recordings
                                      # it shook about 25% less than the fingertip alone (0.7-1.0 vs 0.9-1.6 camera pixels).
    palm: tuple = (0.0, 0.0)          # touchpad mode follows this: the centre of the palm (wrist and four knuckles). It does
                                      # not move when the fingers pinch, so clicking cannot fling the pointer (15 Nov: 1361 px).
    finger: tuple = (0.0, 0.0)        # finger steering follows this: the palm centre plus the index finger's own direction
                                      # (tip minus knuckle). Moving only the finger moves it as much as the fingertip moves;
                                      # moving the hand moves it with the steadier palm instead of the shakier knuckle.
    gap3: tuple = (1.0, 1.0, 1.0)     # thumb to index / middle / ring tip in 3D, hand sizes: rules out a "pinch" that only looks
                                      # closed because the hand points at the camera (3D 0.9 while the picture shows them together)
    pinch_pinky: float = 9.0          # thumb to little-finger tip in the picture, hand sizes (window mode)

    @property
    def pose(self) -> str:
        # An open palm also needs the thumb well away from the index: an "OK"-style pinch (other fingers open) looked
        # like a palm on the real test, and paused Air Cursor in the middle of a drag.
        if self.thumb and self.pinch_index > 0.5 and all(b < PALM_MAX for b in self.bends):
            return "palm"
        if self.index and self.middle and not self.ring and not self.pinky:
            return "v"
        if self.index and not self.middle and not self.ring and not self.pinky:
            return "point"
        if not (self.index or self.middle or self.ring or self.pinky):
            return "fist"
        return "other"


# Fingers are judged in 3D (MediaPipe's world landmarks, in metres). First version judged them in the flat picture, and
# the real-webcam test of 14 Nov 2026 showed why that fails: pointing AT THE SCREEN means pointing at the camera, so a
# straight finger looks short in the picture and was read as folded. Measured on that test (total bend at the knuckle
# plus the bend along the finger, degrees, median): pointing index 28, folded middle/ring/pinky 213-231, fist 203-238,
# open palm 32-65, index while pinching 91.
STRAIGHT_MAX = 120.0                  # total bend below this: the finger is out
CURLED_MIN = 150.0                    # above this: curled into the palm (cannot be part of a pinch)
GAP3_CLOSE_MAX = 0.65                 # a pinch can only start while the 3D gap is below this (touching measured 0.26-0.61)
GAP3_CLOSE_FINGER = 0.44              # ... with finger steering. Bending the index down to move the pointer down takes the
                                      # fingertip in front of the thumb: closed in the picture, but 0.45-0.66 apart in 3D
                                      # (first live check of 15 Nov: 4 clicks just from steering down). Real taps reached
                                      # 0.02-0.42 (0.40 missed taps in the double-click check). Thin margin; a pinch must also
                                      # hold for two frames. (Not for hand steering: held pinches of 14 Nov were 0.33-0.59.)
GAP3_OPEN_MIN = 0.85                  # and is released at once when the 3D gap opens past this
RIGHT_CONFIRM = 0.25                  # s after a thumb-middle touch ends before it counts as a right click
APPROACH_HOLD = 0.5                   # s the pointer is held at most while thumb and index come together
BOUNCE = 0.15                         # s: a pinch closing again sooner than this after letting go is the same pinch ...
TAP_MAX = 0.25                        # s: a pinch closed no longer than this is a "tap". After a tap, a clearly open frame
                                      # lets go at once and closing again within BOUNCE is the second tap of a double click
                                      # (the user's deliberate tap-tap: closed 0.13-0.15 s, open for one frame). After a
                                      # longer pinch both still count as a bounce inside one pinch.
OPEN_CLEAR = 0.0                      # "clearly open": past pinch_off in the picture (between the user's quick taps it
                                      # opened only to 0.29-0.35) ...
TAP_SWING = 0.12                      # ... AND thumb and index this much further apart in 3D than while closed. The user's
                                      # taps opened by 0.12-0.21 in 3D; an uneven, hovering pinch looked just as open in the
                                      # picture (0.33-0.35) but moved only 0.17 -> 0.25.
DOUBLE_SAME_SPOT = 0.3                # hand sizes the palm may move between the two pinches of a double click
SETTLE = 0.25                         # finger steering: s the pointer stays put after letting go of a pinch. Pinching bends
                                      # the index ~60 camera px down and back up (recording of 15 Nov); without this the
                                      # finger springing back moved the pointer 150 px just as the click was sent.
# Navigation (4 Dec 2026): thumb on the tip of the ring OR little finger, both of them only partly bent. Live test of
# 4 Dec: asked to touch the little finger, the user put the thumb on the ring tip (0.07-0.12) with the little finger
# beside it (0.23-0.28), ring and little finger bent ~140 deg, index and middle up - held 7 s. A fist (curled 200+ deg)
# or the thumb on curled fingers while pointing does not qualify. In ~20,000 recorded frames it matched at most 1.1 s
# at a time, only while the user was scrolling with a V (the thumb holds those two fingers in their V too).
#   held completely still WIN_MENU s, not scrolling -> window menu: up = maximize / restore, down = minimize (applied on
#   letting go), sideways = switch windows (Alt+Tab, one per WIN_STEP). Until then the V scrolls exactly as before.
NAV_CURL_MAX = 160.0                  # ring / little finger bend above this = curled into the palm (not this gesture)
WIN_MENU = 2.0                        # s held still after that before the window menu opens (1.2 s opened it once by accident
                                      # in a recording of the user holding a V; 2.0 s never, in any recording)
WIN_STILL = 0.2                       # hand sizes the palm may drift while waiting for the window menu
WIN_OFF = 0.38                        # thumb gap (hand sizes) that lets go
WIN_MOVE = 0.35                       # palm movement (hand sizes) that chooses an axis / picks up or down
WIN_STEP = 0.35                       # ... and each further step left / right moves the Alt+Tab selection one window
WIN_COOLDOWN = 1.0                    # s after a window action before the menu can open again
WIN_PICK_HOLD = 0.3                   # s an up / down pick must be held before letting go applies it
THUMB_OUT_MAX = 40.0                 # thumb bend below this: thumb out (open palm 11, tucked 50-100)
PALM_MAX = 140.0                      # an open palm only needs every finger below this (a relaxed palm bent the middle finger 118-134)
_CHAINS = {"index": (5, 6, 7, 8), "middle": (9, 10, 11, 12), "ring": (13, 14, 15, 16), "pinky": (17, 18, 19, 20)}


def _angle(a, b) -> float:
    na, nb = math.sqrt(sum(v * v for v in a)), math.sqrt(sum(v * v for v in b))
    if na < 1e-9 or nb < 1e-9:
        return 0.0
    c = sum(x * y for x, y in zip(a, b)) / (na * nb)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _bend(w, chain) -> float:
    m, p, d, t = chain
    return _angle(_sub(w[m], w[WRIST]), _sub(w[p], w[m])) + _angle(_sub(w[p], w[m]), _sub(w[t], w[d]))


def _dist3(a, b) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def features(hand: Hand) -> Features:
    p = hand.landmarks
    aspect = hand.aspect
    size = max(1e-6, _d(p[WRIST], p[MIDDLE_MCP], aspect))
    # The 3D shape; without world landmarks (synthetic test hands) the picture itself, corrected for the 4:3 frame.
    w = hand.world if hand.world else [(x * aspect, y, 0.0) for x, y, _z in p]
    wsize = max(1e-9, _dist3(w[WRIST], w[MIDDLE_MCP]))
    bends = {name: _bend(w, chain) for name, chain in _CHAINS.items()}
    thumb_bend = _angle(_sub(w[2], w[1]), _sub(w[4], w[3]))
    palm = (sum(p[i][0] for i in (WRIST, INDEX_MCP, MIDDLE_MCP, RING_MCP, PINKY_MCP)) / 5,
            sum(p[i][1] for i in (WRIST, INDEX_MCP, MIDDLE_MCP, RING_MCP, PINKY_MCP)) / 5)
    return Features(
        size=size, index=bends["index"] < STRAIGHT_MAX, middle=bends["middle"] < STRAIGHT_MAX,
        ring=bends["ring"] < STRAIGHT_MAX, pinky=bends["pinky"] < STRAIGHT_MAX, thumb=thumb_bend < THUMB_OUT_MAX,
        # Pinch gaps are measured in the picture: on the real test the picture separated closed from open fingers by a
        # factor of ten, while MediaPipe's 3D estimate of a touching pinch wandered between 0.3 and 0.6 hand sizes.
        pinch_index=_d(p[THUMB_TIP], p[INDEX_TIP], aspect) / size, pinch_middle=_d(p[THUMB_TIP], p[MIDDLE_TIP], aspect) / size,
        pinch_ring=_d(p[THUMB_TIP], p[RING_TIP], aspect) / size,
        gap3=(_dist3(w[THUMB_TIP], w[INDEX_TIP]) / wsize, _dist3(w[THUMB_TIP], w[MIDDLE_TIP]) / wsize,
              _dist3(w[THUMB_TIP], w[RING_TIP]) / wsize),
        tip=(p[INDEX_TIP][0], p[INDEX_TIP][1]),
        pinch_mid=((p[THUMB_TIP][0] + p[INDEX_TIP][0]) / 2, (p[THUMB_TIP][1] + p[INDEX_TIP][1]) / 2),
        knuckle=(p[INDEX_MCP][0], p[INDEX_MCP][1]),
        v_mid=((p[INDEX_TIP][0] + p[MIDDLE_TIP][0]) / 2, (p[INDEX_TIP][1] + p[MIDDLE_TIP][1]) / 2),
        reach=(bends["index"], bends["middle"], bends["ring"]),
        bends=(bends["index"], bends["middle"], bends["ring"], bends["pinky"]),
        steer=((p[INDEX_TIP][0] + p[INDEX_MCP][0]) / 2, (p[INDEX_TIP][1] + p[INDEX_MCP][1]) / 2),
        palm=palm, finger=(palm[0] + p[INDEX_TIP][0] - p[INDEX_MCP][0], palm[1] + p[INDEX_TIP][1] - p[INDEX_MCP][1]),
        pinch_pinky=_d(p[THUMB_TIP], p[PINKY_TIP], aspect) / size)


class _Debounced:
    """A boolean that changes only after `frames` frames agree, with separate on/off thresholds."""

    def __init__(self, on: float, off: float, frames: int, off_frames: Optional[int] = None, clear: Optional[float] = None):
        self.on, self.off, self.frames = on, off, frames
        self.off_frames = off_frames or frames
        self.clear = clear                          # not None: a value this far past `off` releases at once, on one frame
        self.state = False
        self._n = 0

    def update(self, value: float) -> bool:
        want = value < self.on if not self.state else not (value > self.off)
        if want != self.state:
            self._n += 1
            if self.state and self.clear is not None and value > self.off + self.clear:
                self._n = self.off_frames
            if self._n >= (self.off_frames if self.state else self.frames):
                self.state, self._n = want, 0
                return True
        else:
            self._n = 0
        return False

    def reset(self):
        self.state, self._n = False, 0


class GestureEngine:
    def __init__(self, cfg: Optional[GestureConfig] = None):
        self.cfg = cfg or GestureConfig()
        self.reset()

    def pause(self, now: float) -> None:
        """Stop acting on gestures until a fresh pointing gesture (or resume())."""
        self.paused = True
        self._paused_at = now
        self.mode = "paused"
        self._scroll_y = None
        self.left.reset(); self.right.reset()

    def resume(self) -> None:
        self.paused = False
        self.mode = "idle"

    def reset(self) -> None:
        c = self.cfg
        self._easy_armed = False
        self._easy_pose = ""
        self._easy_since = 0.
        self._easy_anchor = None
        self._easy_side = None
        self.mode = "idle"            # idle | pointer | pinch | drag | scroll | paused | lost
        self.paused = False
        self._paused_at = 0.0
        # Letting go must last 3 frames (0.1 s): on the 15 Nov recording a single pinch often bounced open for 2-3 frames
        # and closed again, which counted as a second click.
        # A clearly open frame (past pinch_off by OPEN_CLEAR) lets go at once: the user's quick "tap-tap" double click of
        # the second live check opened for a single frame between the taps, and three taps merged into one click.
        self.left = _Debounced(c.pinch_on, c.pinch_off, c.pinch_frames, off_frames=3, clear=OPEN_CLEAR)
        self.right = _Debounced(c.pinch_on, c.pinch_off, c.pinch_frames)
        self.pose = "none"
        self._pose_seen, self._pose_n, self._pose_since = "none", 0, 0.0
        self._pinch_since = 0.0
        self._pinch_from = (0.0, 0.0)
        self._drag_moving = False
        self._drag_anchor = (0.0, 0.0)
        self._last_click_at = -10.0
        self._hold_at: Optional[tuple] = None
        self._hold_until = 0.0
        self._right_at = -10.0
        self._right_since = 0.0
        self._right_pending: Optional[float] = None
        self._left_off_at = -10.0
        self._drag_offset = (0.0, 0.0)
        self._last_ok = None
        self._lost_sent = True
        self._scroll_y: Optional[float] = None
        self._scroll_t = 0.0
        self._scroll_acc = 0.0
        self._scroll_f = 0.0
        self._consumed = False
        self._approach_since: Optional[float] = None
        self._click_palm: Optional[tuple] = None
        self._prev_wrist = None
        self._gaps: list[tuple[float, float]] = []      # recent (time, thumb-index gap): when the closing began
        self._settle_until = 0.0
        self._moved_n = 0
        self._closed_g3 = 9.0                       # smallest 3D thumb-index gap while this pinch is closed
        self._open_g3 = 0.0                         # largest since it was let go
        self.win = _Debounced(c.pinch_on, WIN_OFF, 3)    # navigation: thumb held on the ring / little fingertip
        self._win_since, self._win_from, self._win_armed = 0.0, (0.0, 0.0), False
        self._win_dir: Optional[str] = None
        self._win_pos = 0                           # Alt+Tab steps from where the switcher opened
        self._win_switching = False                 # Alt is held down (the Windows switcher is open)
        self._win_cool_until = 0.0
        self._win_menu = False                      # window menu open (held still): up maximize, down minimize, sideways switch
        self._win_scrolled = False                  # the V scrolled during this touch: it is scrolling, not the menu
        self._win_dir_since = 0.0
        self._still_ref = (0.0, 0.0)
        self.info: dict = {"pose": "none", "mode": "idle", "pinch": None, "score": 0.0, "side": ""}

    # ── choosing the hand ────────────────────────────────────────────────────
    def choose(self, hands: list) -> Optional[Hand]:
        c = self.cfg
        ok = [h for h in hands if h.score >= c.min_score and features_size(h) >= c.min_hand_size]
        if c.active_hand in ("right", "left"):
            ok = [h for h in ok if h.side.lower() == c.active_hand]
        if not ok:
            return None
        if len(ok) == 1 or self._prev_wrist is None:
            return max(ok, key=lambda h: (h.score, features_size(h)))
        pw = self._prev_wrist                         # two hands: stay with the one that was being followed
        return min(ok, key=lambda h: _d(h.landmarks[WRIST], pw))

    # ── one frame ────────────────────────────────────────────────────────────
    def update(self, hands: list, now: float) -> list[Event]:
        c = self.cfg
        if c.easy:
            return self._easy_update(hands, now)
        ev: list[Event] = []
        hand = self.choose(hands or [])
        if hand is None:
            if self._last_ok is None or now - self._last_ok >= c.lost_after:
                if not self._lost_sent:
                    self._right_pending = None            # a right click waiting to be confirmed is dropped with the hand
                    self._window_off(ev, now, commit=False)    # never leave Alt held down
                    if self.mode == "drag":
                        ev.append(Event("drag_end"))
                    ev.append(Event("lost"))
                    self._lost_sent = True
                    self.left.reset(); self.right.reset()
                    self._scroll_y = None
                    self._pose_seen, self._pose_n = "none", 0
                    self.mode = "paused" if self.paused else "lost"
                    self._prev_wrist = None
            self.info.update(pose="none", mode=self.mode, score=0.0)
            return ev                                 # a brief miss: hold everything as it was
        if self._lost_sent:
            ev.append(Event("found"))
            self._lost_sent = False
            if self.mode == "lost":
                self.mode = "idle"
        self._last_ok = now
        self._prev_wrist = hand.landmarks[WRIST]
        f = features(hand)
        # Where the hand is, every frame, whether or not the pointer may move: the touchpad-style mode measures
        # movement from frame to frame, and must never "catch up" all at once after a hold, a pinch or a scroll.
        a = f.finger if c.steer == "finger" else f.palm
        ev.append(Event("anchor", a[0], a[1]))
        self._gaps.append((now, f.pinch_index))
        while self._gaps and self._gaps[0][0] < now - 0.8:
            self._gaps.pop(0)

        # pose, with stability
        pose = f.pose
        if pose == self._pose_seen:
            self._pose_n += 1
        else:
            self._pose_seen, self._pose_n, self._pose_since = pose, 1, now
        if self._pose_n >= c.stable_frames:
            self.pose = pose
        self.info.update(pose=self.pose, pinch=round(f.pinch_index, 2), score=round(hand.score, 2), side=hand.side,
                         size=round(f.size, 3))

        # pause / resume
        if self.paused:
            fresh = self._pose_since >= self._paused_at        # a pointing gesture made after the pause, not one held through it
            if fresh and self._pose_seen == "point" and now - self._pose_since >= c.resume_hold and self._pose_n >= c.stable_frames:
                self.paused = False
                self.mode = "pointer"
                self.left.reset(); self.right.reset()
                ev.append(Event("resume"))
            else:
                self.mode = "paused"
                self.info["mode"] = self.mode
                return ev
        elif c.palm_pause and self._pose_seen == "palm" and now - self._pose_since >= c.pause_hold and self.mode not in ("drag",):
            self.pause(now)
            self.mode = "paused"
            self._scroll_y = None
            ev.append(Event("pause"))
            self.info["mode"] = self.mode
            return ev

        # navigation (scroll / switch windows / window menu): thumb on the ring or little fingertip. Checked first; while
        # touching, nothing else happens.
        if self._window(f, now, ev):
            self.info["mode"] = self.mode
            return ev

        # left pinch (click / double click / drag)
        close3 = GAP3_CLOSE_FINGER if c.steer == "finger" else GAP3_CLOSE_MAX
        other = f.pinch_ring if c.right_gesture == "thumb_ring" else f.pinch_middle
        index_is_closest = f.pinch_index <= other or self.left.state       # thumb on the middle finger is a right click, not this
        if self.left.state:
            left_gap = 99.0 if f.gap3[0] > GAP3_OPEN_MIN else f.pinch_index
        elif f.pose == "v" or (self.pose == "v" and self._scroll_y is not None):
            left_gap = 99.0                                        # a V (scrolling, or being formed): the thumb rests near the index
        else:
            left_gap = f.pinch_index if f.reach[0] < CURLED_MIN and index_is_closest and f.gap3[0] < close3 else 99.0
        if self.left.state:
            self._closed_g3 = min(self._closed_g3, f.gap3[0])
        else:
            self._open_g3 = max(self._open_g3, f.gap3[0])
        swing = f.gap3[0] - self._closed_g3
        self.left.clear = OPEN_CLEAR if self.left.state and now - self._pinch_since <= TAP_MAX and swing >= TAP_SWING else None
        changed = self.left.update(left_gap)
        if changed and self.left.state:
            self._right_pending = None                             # it was a left pinch after all
            held_before = self._left_off_at - self._pinch_since    # how long the previous pinch was closed
            tap = held_before <= TAP_MAX and self._open_g3 - self._closed_g3 >= TAP_SWING
            self._closed_g3 = f.gap3[0]
            self._pinch_since = now
            self._pinch_from = f.knuckle
            self.mode = "pinch"
            if self._hold_at is None:
                self._hold_at = f.steer
            # the pointer goes back to where it was when the fingers began to close (finger steering moved it meanwhile)
            ev.append(Event("hold", t=self._closing_since(now)))
            # Second pinch soon after a click: the double click happens NOW, as the fingers close, not when they open.
            # Windows only joins two clicks into a double click if they are close together (340 ms on this PC); waiting
            # for the second release made the gap too long and Windows saw two single clicks.
            since_release = now - self._left_off_at
            if since_release < BOUNCE and not tap:
                # closed again almost at once: the fingers bounced (15 Nov recording: open for ~0.1 s inside one pinch).
                # It is the same pinch: no second click, and letting go of it does nothing either.
                self._consumed = True
            else:
                # A double click: the second pinch closes soon after the first was let go AND on the same spot (the palm
                # has hardly moved), so two quick clicks on different things stay two single clicks.
                same_spot = self._click_palm is not None and _d(f.palm, self._click_palm) / f.size < DOUBLE_SAME_SPOT
                self._consumed = now - self._last_click_at <= c.double_window and same_spot
                if self._consumed:
                    ev.append(Event("double_click"))
                    self._last_click_at = -10.0
        elif changed and not self.left.state:
            self._left_off_at = now
            self._open_g3 = f.gap3[0]
            if c.steer == "finger":
                self._settle_until = now + SETTLE
            if self.mode == "drag":
                ev.append(Event("drag_end"))
            elif self.mode == "pinch":
                # Let go within click_max without moving: a click (the second pinch of a double click already did its
                # work when it closed). A pinch held longer is "resting" (below): letting go of it does nothing.
                if f.pose == "v":
                    pass                                           # thumb let go of the index while forming the V to scroll
                elif not self._consumed:
                    ev.append(Event("click"))
                    self._last_click_at = now
                    self._click_palm = f.palm
                self._hold_until = now + c.double_window          # stay put so a second pinch lands on the same spot
            self._consumed = False
            self.mode = "pointer"
        moved = self.left.state and _d(f.knuckle, self._pinch_from) / f.size > c.drag_move
        # Two frames in a row: on the live check of 15 Nov a one-frame tracking glitch (knuckle 50 px off and back)
        # started a drag.
        self._moved_n = self._moved_n + 1 if moved else 0
        fresh = now - self._pinch_since <= c.click_max
        if self.left.state and self.mode == "pinch" and not self._consumed and self._moved_n >= 2 and fresh:
            # A drag is a pinch followed promptly by a clear movement of the hand. (Before 15 Nov a still pinch held 1 s
            # also pressed the button; the user rests the thumb near the index between clicks, and that pressed the
            # button by itself.)
            self.mode = "drag"
            self._drag_anchor = self._hold_at or f.steer             # where the pointer was held when the pinch closed
            self._drag_offset = (self._drag_anchor[0] - f.steer[0], self._drag_anchor[1] - f.steer[1])
            ev.append(Event("drag_start"))
        if self.left.state and self.mode == "pinch" and not fresh:
            self.mode = "rest"                                     # fingers resting together: the pointer is free again
            self._hold_at = None
        if self.mode == "drag":
            ev.append(Event("move", f.steer[0] + self._drag_offset[0], f.steer[1] + self._drag_offset[1]))
            self._hold_at = None
            self.info["mode"] = self.mode
            return ev
        if self.left.state and self.mode == "pinch":
            self.info["mode"] = self.mode
            return ev                                 # pinched, not yet a click or a drag: the pointer holds still

        # right click
        ring = c.right_gesture == "thumb_ring"
        gap = f.pinch_ring if ring else f.pinch_middle
        k = 2 if ring else 1
        if self.right.state:          # let go once the gap opens, or the finger curls back into the palm (tucked thumb sits next to it)
            right_gap = 99.0 if f.reach[k] >= CURLED_MIN or f.gap3[k] > GAP3_OPEN_MIN else gap
        else:
            clearly_not_index = f.pinch_index > max(c.pinch_on * 1.3, gap * 3.0)
            settled = now - self._left_off_at >= 0.3              # opening a left pinch sweeps the thumb past the middle finger
            # Not in a V: the live check of 15 Nov showed the thumb resting close to the middle finger in the user's V,
            # which counted as a right-click pinch and blocked scrolling completely.
            in_v = f.pose == "v" or (self.pose == "v" and self._scroll_y is not None)
            ok = f.reach[k] < CURLED_MIN and clearly_not_index and f.gap3[k] < close3 and settled and not in_v
            right_gap = gap if ok else 99.0
        rchanged = self.right.update(right_gap)
        # The right click happens when the thumb lets go of the finger, after RIGHT_CONFIRM seconds in which no left pinch
        # starts. On the real test a fumbled left pinch touched the middle finger first for 0.4 s (index far away), then
        # moved to the index 0.15 s after letting go: at the moment of contact it is indistinguishable from a right click.
        if rchanged and self.right.state:
            self._right_since = now
        elif rchanged and not self.right.state:
            held = now - self._right_since
            if held >= 0.05 and now - self._right_at >= c.right_cooldown:     # any length, like a real right button (fires on release)
                self._right_pending = now + RIGHT_CONFIRM
        if self.right.state:
            self.info["mode"] = "right"
            return ev
        if self._right_pending is not None and f.pinch_index < c.pinch_on:
            self._right_pending = None                             # thumb went on to the index: a fumbled left pinch
        if self._right_pending is not None:
            if now >= self._right_pending:
                ev.append(Event("right_click"))
                self._right_at, self._right_pending = now, None
            else:
                self.info["mode"] = "right"
                return ev                                          # holding still so the right click lands where it was made

        # scroll, hold-to-scroll (like a joystick): where the V starts is the centre. Raise the hand a little above it and
        # the page scrolls up steadily, lower it and it scrolls down; further away = faster; back to the centre = stop.
        # Before 15 Nov it scrolled only while the hand was moving, by how fast it moved: hard to control, and every
        # wobble of a raised hand scrolled.
        if self.pose == "v":
            y = f.knuckle[1]                                       # the knuckle: steadier than the raised fingertips
            if self._scroll_y is None:
                self._scroll_y, self._scroll_t, self._scroll_acc, self._scroll_f = y, now, 0.0, y
                self.mode = "scroll"
                ev.append(Event("scroll_start"))
            elif self._pose_seen == "v":                           # a frame where the V flickers away scrolls nothing
                dt = min(0.1, max(1e-3, now - self._scroll_t))
                self._scroll_f += (y - self._scroll_f) * min(1.0, dt / 0.08)          # light smoothing of the hand height
                off = (self._scroll_y - self._scroll_f) / f.size                     # hand-heights above the centre
                push = (abs(off) - c.scroll_dead) / c.scroll_span
                if push > 0:
                    rate = c.scroll_gain * min(1.6, push) ** 1.5                     # notches per second, gentle near the centre
                    self._scroll_acc += (1 if off > 0 else -1) * rate * dt
                n = int(self._scroll_acc)
                if n:
                    n = max(-c.scroll_max, min(c.scroll_max, n))
                    ev.append(Event("scroll", amount=n))
                    self._scroll_acc -= n
                    self._win_scrolled = True             # scrolling, so this touch can no longer open the window menu
                self._scroll_t = now
            else:
                self._scroll_t = now
            self.info["mode"] = self.mode
            self.info["scroll_offset"] = round((self._scroll_y - self._scroll_f) / f.size, 2)
            return ev
        if self._scroll_y is not None:
            ev.append(Event("scroll_end"))
        self._scroll_y = None

        # pointer: the hand steers whether it points or is held open (the user does both). A fist leaves the pointer where
        # it is, so the hand can be moved back like lifting a mouse; the V belongs to scrolling.
        # Finger steering: bending the index down to move the pointer down can make the hand read as a fist (on the
        # recording of 15 Nov, a third of the frames of a small circle), so there a fist steers too.
        steering = ("point", "palm", "other", "fist") if c.steer == "finger" else ("point", "palm", "other")
        if self.pose in steering or (self.mode in ("pointer", "rest") and self._pose_seen in steering):
            if self.mode != "rest":                                 # fingers resting together: still "rest" until they part
                self.mode = "pointer"
            closing = not self.left.state and f.pinch_index < c.pinch_on * c.approach
            if closing and self._approach_since is None:
                self._approach_since = now
            elif not closing:
                self._approach_since = None
            if now < self._settle_until:
                pass                                               # finger springing back after a pinch: stay put
            elif closing and c.steer != "finger" and now - self._approach_since < APPROACH_HOLD:
                # pinch closing: hold still so the click lands where pointed - but only briefly, because the user's hand
                # also rests with thumb and index close together, and an endless hold froze the pointer. (Finger steering
                # does not freeze here: drawing with the finger brings it near the thumb and stalled; the pointer goes
                # back when the pinch really closes instead.)
                if self._hold_at is None:
                    self._hold_at = f.steer
                    ev.append(Event("hold"))
            elif now < self._hold_until and self._hold_at is not None and _d(f.steer, self._hold_at) < c.click_hold_move:
                pass                                               # just clicked: a second pinch may follow
            else:
                self._hold_at = None
                ev.append(Event("move", f.steer[0], f.steer[1]))
        else:
            if self.mode not in ("paused",):
                self.mode = "idle"
        self.info["mode"] = self.mode
        return ev


    def _window(self, f: Features, now: float, ev: list) -> bool:
        """Window mode: thumb on the ring or little fingertip (both only partly bent) - the user's own V shape - held
        completely still WIN_MENU s without scrolling. Then, still touching: up = maximize / restore, down = minimize
        (held WIN_PICK_HOLD, applied on letting go), sideways = Alt+Tab one window per WIN_STEP (let go to switch); let
        go without moving = cancelled. Until the window menu opens this only watches: the V scrolls exactly as before
        (the first design took the shape over and cut real scrolls short in the recordings: 25 notches down to 0).
        True while the window menu owns the hand (no pointer, clicks or scroll)."""
        c = self.cfg
        loose = f.bends[2] < NAV_CURL_MAX and f.bends[3] < NAV_CURL_MAX
        near = min(f.pinch_ring, f.pinch_pinky)
        if self.win.state:
            gap = near if loose else 99.0
        else:
            touching = (loose and near < min(f.pinch_index, f.pinch_middle)
                        and not self.left.state and not self.right.state and self.mode != "drag")
            gap = near if touching else 99.0
        if self.win.update(gap):
            if self.win.state:
                self._win_since, self._win_from, self._win_armed, self._win_dir = now, f.palm, False, None
                self._win_menu, self._win_scrolled, self._still_ref = False, False, f.palm
            else:
                owned = self._win_menu
                self._window_off(ev, now, commit=True)
                return owned                                  # letting go of the menu clicks / moves nothing either
        if not self.win.state:
            return False
        if not self._win_menu:                                # watching only: the V and the pointer work as usual
            if self._win_scrolled or self.left.state or self.mode == "drag":
                return False
            if _d(f.palm, self._still_ref) / f.size >= WIN_STILL:
                self._still_ref, self._win_since = f.palm, now  # moving: the still time starts again
            elif now - self._win_since >= WIN_MENU and now >= self._win_cool_until:
                self._win_menu, self._win_armed, self._win_from, self.mode = True, True, f.palm, "window"
                if self._scroll_y is not None:
                    ev.append(Event("scroll_end"))
                    self._scroll_y = None
                ev.append(Event("window_mode"))
                self.info["window"] = "pick"
                return True
            return False
        dx = (f.palm[0] - self._win_from[0]) * ASPECT / f.size
        dy = (f.palm[1] - self._win_from[1]) / f.size
        if not self._win_switching:
            self.mode = "window"
            pick = ("up" if dy < 0 else "down") if abs(dy) >= WIN_MOVE and abs(dy) >= 1.5 * abs(dx) else None
            if pick != self._win_dir:
                self._win_dir, self._win_dir_since = pick, now
            if not (abs(dx) >= WIN_STEP and abs(dx) >= 1.5 * abs(dy)):
                self.info["window"] = self._win_dir or "pick"
                return True
            self._win_dir = None                                  # sideways: switch windows (Alt+Tab)
        target = int(dx / WIN_STEP)
        while self._win_pos != target:
            step = 1 if target > self._win_pos else -1
            self._win_pos += step
            self._win_switching = True
            ev.append(Event("switch_step", amount=step))
        self.info["window"] = "switch"
        return True

    def _window_off(self, ev: list, now: float, commit: bool) -> None:
        active = self._win_menu                        # before the menu opened the V / pointer own the mode
        if self._win_switching:
            ev.append(Event("switch_end" if commit else "switch_cancel"))    # Alt up (after Esc when cancelled)
        # A pick must have been held WIN_PICK_HOLD: letting go often drops the hand, which must not pick "down" (live test
        # of 4 Dec: the menu minimized a window just from the hand falling as the fingers parted).
        elif commit and self._win_menu and self._win_dir in ("up", "down") and now - self._win_dir_since >= WIN_PICK_HOLD:
            ev.append(Event("maximize" if self._win_dir == "up" else "minimize"))
        elif self._win_menu:
            ev.append(Event("window_cancel"))
        if self._win_menu:
            self._win_cool_until = now + WIN_COOLDOWN
        self.win.reset()
        self._win_armed, self._win_switching, self._win_pos, self._win_dir = False, False, 0, None
        self._win_menu, self._win_scrolled = False, False
        self.info.pop("window", None)
        if active and self.mode == "window":
            self.mode = "idle"

    def _closing_since(self, now: float) -> float:
        """When the thumb and index began to come together: the last moment (within 0.8 s) the gap was still within 10%
        of its widest. (Walking back while the gap kept growing stopped at every wobble of a slow, uneven pinch.)"""
        g = [x for x in self._gaps if x[0] >= now - 0.8]
        if not g:
            return now
        widest = max(v for _t, v in g)
        return max(t for t, v in g if v >= 0.9 * widest)


    def _easy_update(self, hands, now):
        hand = self.choose(hands)
        if hand is None or (self._easy_side and self._easy_side != hand.side):
            self._easy_armed = False
            self._easy_side = self._prev_wrist = self._easy_anchor = None
            self._easy_pose = ""
            self.mode = "lost"
            self.info.update(mode="lost", pose="none", score=0.)
            return [Event("lost")]
        self._easy_side = hand.side
        self._prev_wrist = hand.landmarks[WRIST]
        f = features(hand)
        point = f.tip if self.cfg.steer == "finger" else f.palm
        mode = f.pose
        if mode not in ("palm", "v"):
            limit = self.cfg.pinch_off if self._easy_pose == "pinch" else self.cfg.pinch_on
            if f.pinch_index < limit:
                mode = "pinch"
        new_pose = mode != self._easy_pose
        prior, held = self._easy_pose, now-self._easy_since
        if new_pose:
            self._easy_pose, self._easy_since = mode, now
            self._easy_anchor = None
        self.info.update(pose=mode, pinch=round(f.pinch_index,2), size=round(f.size,3), score=hand.score, side=hand.side)
        events = [Event("anchor", *point)]
        if self.paused or mode == "palm":
            self._easy_armed = False
            self.mode = "paused"
        elif mode == "point":
            self.mode = "pointer"
            if new_pose and prior == "pinch" and held >= .045 and self._easy_armed:
                events.append(Event("click"))
            if now-self._easy_since >= .09:
                self._easy_armed = True
                events.append(Event("move", *point))
        elif mode == "v":
            self.mode = "scroll"
            self._easy_armed = False
            if now-self._easy_since >= .12:
                if self._easy_anchor is None:
                    self._easy_anchor = f.palm[1]
                step = max(.012, f.size * .75 / self.cfg.scroll_gain)
                delta = self._easy_anchor-f.palm[1]
                amount = int(delta/step)
                if amount:
                    self._easy_anchor = f.palm[1]
                    amount = max(-3,min(3,amount))
                    events.append(Event("scroll",amount=-amount if self.cfg.reverse_scroll else amount))
        else:
            self.mode = "pinch" if mode == "pinch" else "idle"
            if mode != "pinch":
                self._easy_armed = False
        self.info["mode"] = self.mode
        return events


def features_size(hand: Hand) -> float:
    p = hand.landmarks
    return _d(p[WRIST], p[MIDDLE_MCP], hand.aspect)
