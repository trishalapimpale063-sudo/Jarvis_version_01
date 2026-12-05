"""Air Cursor (14 Nov 2026): gestures, pointer mapping, calibration, the shared camera, and how it is wired into JARVIS.

Hands are synthetic: 21 landmarks built from a pose description (no camera, no model). The pointer is never moved and
nothing is clicked: the controller runs in preview mode, or PyAutoGUI is replaced by a recorder. The real-webcam
measurements are in reports/AIR_CURSOR_REPORT.md."""
import math
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from core import air_cursor as ac
from core import camera_manager as cm
from core import cursor_controller as cc
from core import gesture_engine as ge
from core import hand_calibration as hc
from core.hand_tracker import Hand

A = ge.ASPECT
FINGERS = {"index": (5, -0.36), "middle": (9, 0.0), "ring": (13, 0.30), "pinky": (17, 0.56)}


def hand(cx=0.5, cy=0.75, s=0.18, ext=("index",), thumb="out", side="Right", score=0.95, jitter=0.0, rng=None, half=()):
    """21 landmarks of a hand seen in the mirrored picture. ext: fingers held straight. thumb: out | in |
    pinch_index | pinch_middle | pinch_ring | near_index (gap of about half a hand-size)."""
    p = [None] * 21
    p[0] = (cx, cy)
    for name, (mcp, dx) in FINGERS.items():
        bx, by = cx + dx * s / A, cy - s
        p[mcp] = (bx, by)
        if name in ext:
            p[mcp + 1], p[mcp + 2], p[mcp + 3] = (bx, by - 0.45 * s), (bx, by - 0.75 * s), (bx, by - 1.0 * s)
        elif name in half:                         # bent about halfway, fingertip pointing toward the thumb
            p[mcp + 1], p[mcp + 2], p[mcp + 3] = (bx, by - 0.40 * s), (bx - 0.15 * s / A, by - 0.58 * s), (bx - 0.30 * s / A, by - 0.46 * s)
        else:
            p[mcp + 1], p[mcp + 2], p[mcp + 3] = (bx, by - 0.30 * s), (bx + 0.05 * s / A, by - 0.18 * s), (bx + 0.04 * s / A, by - 0.02 * s)
    p[1] = (cx - 0.30 * s / A, cy - 0.22 * s)
    p[2] = (cx - 0.55 * s / A, cy - 0.42 * s)
    p[3] = (cx - 0.75 * s / A, cy - 0.58 * s)
    if thumb == "out":
        p[4] = (cx - 0.95 * s / A, cy - 0.72 * s)
    elif thumb == "in":
        p[3] = (cx - 0.40 * s / A, cy - 0.62 * s)
        p[4] = (cx - 0.10 * s / A, cy - 0.70 * s)
    else:
        target = {"pinch_index": 8, "pinch_middle": 12, "pinch_ring": 16, "pinch_pinky": 20, "near_index": 8}[thumb]
        tx, ty = p[target]
        gap = 0.28 * s if thumb == "near_index" else 0.02 * s
        p[4] = (tx - gap / A, ty + 0.02 * s)
    if jitter and rng is not None:
        p = [(x + rng.normal(0, jitter), y + rng.normal(0, jitter)) for x, y in p]
    return Hand([(x, y, 0.0) for x, y in p], side, score)


POINT = dict(ext=("index",), thumb="in")
V = dict(ext=("index", "middle"), thumb="in")
PALM = dict(ext=("index", "middle", "ring", "pinky"), thumb="out")
FIST = dict(ext=(), thumb="in")
PINCH = dict(ext=("index",), thumb="pinch_index")


def run(engine, frames, t0=0.0, dt=1 / 30):
    """frames: list of Hand or None. -> (events per frame, time after)"""
    out, t = [], t0
    for h in frames:
        out.append(engine.update([h] if h is not None else [], t))
        t += dt
    return out, t


QUIET = ("move", "found", "anchor", "hold", "scroll_start", "scroll_end")


def kinds(evs):
    return [e.kind for frame in evs for e in frame if e.kind not in QUIET]


def moves(evs):
    return [e for frame in evs for e in frame if e.kind == "move"]


# ── A. reading a hand ────────────────────────────────────────────────────────
@pytest.mark.parametrize("kw,pose", [(POINT, "point"), (V, "v"), (PALM, "palm"), (FIST, "fist"),
                                     (dict(ext=("index", "middle", "ring"), thumb="in"), "other")])
def test_poses_are_recognised(kw, pose):
    assert ge.features(hand(**kw)).pose == pose


def test_pinch_distance_is_measured_in_hand_sizes_so_distance_from_the_camera_does_not_matter():
    near, far = ge.features(hand(s=0.30, **PINCH)), ge.features(hand(s=0.10, **PINCH))
    assert near.pinch_index < 0.1 and far.pinch_index < 0.1
    assert abs(ge.features(hand(s=0.30, **POINT)).pinch_index - ge.features(hand(s=0.10, **POINT)).pinch_index) < 0.05


# ── B. pointing ──────────────────────────────────────────────────────────────
def test_pointing_moves_and_follows_the_tip_knuckle_midpoint():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(cx=0.3 + i * 0.01, **POINT) for i in range(10)])
    m = moves(evs)
    assert len(m) >= 6 and m[-1].x > m[0].x
    lm = hand(cx=0.39, **POINT).landmarks
    assert abs(m[-1].x - (lm[8][0] + lm[5][0]) / 2) < 1e-6


def test_the_hand_position_is_reported_every_frame_even_when_the_pointer_is_held():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + [hand(**PINCH)] * 6 + [hand(**FIST)] * 6)
    assert all(any(x.kind == "anchor" for x in f) for f in evs)


def test_with_hand_steering_a_fist_does_not_move_the_pointer():
    e = ge.GestureEngine(ge.GestureConfig(steer="hand"))
    evs, _ = run(e, [hand(cx=0.3 + i * 0.01, **FIST) for i in range(10)])
    assert moves(evs) == []


def test_with_finger_steering_a_bent_finger_still_steers():
    """Bending the index down to move the pointer down can read as a fist (a third of a small circle on the 15 Nov
    recording); with finger steering that must keep moving the pointer, not freeze it."""
    e = ge.GestureEngine()
    assert e.cfg.steer == "finger"
    evs, _ = run(e, [hand(cx=0.3 + i * 0.01, **FIST) for i in range(10)])
    assert len(moves(evs)) >= 5


def test_finger_steering_follows_the_finger_not_the_hand():
    """The anchor is the palm centre plus the index finger's own direction: moving only the finger moves it."""
    straight, bent = hand(**POINT), hand(ext=(), half=("index",), thumb="in")
    fs, fb = ge.features(straight), ge.features(bent)
    assert abs(fs.palm[0] - fb.palm[0]) < 1e-9 and abs(fs.palm[1] - fb.palm[1]) < 1e-9     # the hand did not move
    assert math.hypot(fs.finger[0] - fb.finger[0], fs.finger[1] - fb.finger[1]) > 0.05    # the finger anchor did
    e = ge.GestureEngine()
    a = [x for x in e.update([straight], 0.0) if x.kind == "anchor"][0]
    assert (a.x, a.y) == pytest.approx(fs.finger)
    e2 = ge.GestureEngine(ge.GestureConfig(steer="hand"))
    a2 = [x for x in e2.update([straight], 0.0) if x.kind == "anchor"][0]
    assert (a2.x, a2.y) == pytest.approx(fs.palm)


# ── C/D. clicks ──────────────────────────────────────────────────────────────
def pinch_cycle(hold_frames=4, open_frames=6, cx=0.5):
    return [hand(cx=cx, **PINCH)] * hold_frames + [hand(cx=cx, **POINT)] * open_frames


def test_quick_pinch_is_one_left_click_and_holding_it_does_not_repeat():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + pinch_cycle())
    assert kinds(evs).count("click") == 1


def test_pointer_holds_still_while_the_pinch_closes():
    e = ge.GestureEngine(ge.GestureConfig(steer="hand"))
    evs, _ = run(e, [hand(**POINT)] * 6 + [hand(thumb="near_index", ext=("index",))] * 3 + [hand(**PINCH)] * 4)
    assert moves(evs[6:]) == []


def test_two_quick_pinches_make_a_double_click():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + pinch_cycle(4, 8) + pinch_cycle(4, 8))   # fingers apart 0.27 s in between
    assert kinds(evs) == ["click", "double_click"]


def test_pinches_too_far_apart_are_two_single_clicks():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + pinch_cycle(4, 25) + pinch_cycle(4, 6))
    assert kinds(evs) == ["click", "click"]


def test_a_third_quick_pinch_does_not_make_a_second_double_click():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + pinch_cycle(4, 8) * 3)
    assert kinds(evs) == ["click", "double_click", "click"]


def test_jitter_at_the_pinch_threshold_does_not_click():
    """The thumb hovering right at the threshold, flickering above and below it on alternate frames."""
    e = ge.GestureEngine()
    s = 0.18
    frames = [hand(**POINT)] * 6
    for i in range(30):
        h = hand(s=s, ext=("index",), thumb="near_index")
        gap = (0.22 if i % 2 else 0.25) * s                       # either side of pinch_on = 0.23
        lm = list(h.landmarks)
        tx, ty, _z = lm[8]
        lm[4] = (tx - gap / A, ty + 0.0, 0.0)
        frames.append(Hand(lm, "Right", 0.95))
    evs, _ = run(e, frames)
    assert "click" not in kinds(evs)


# ── E. right click ───────────────────────────────────────────────────────────
def test_thumb_middle_pinch_is_one_right_click():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + [hand(ext=("index",), half=("middle",), thumb="pinch_middle")] * 8 + [hand(**POINT)] * 14)   # index points, middle bent to the thumb
    assert kinds(evs) == ["right_click"]


def test_right_click_can_use_thumb_ring_instead():
    e = ge.GestureEngine(ge.GestureConfig(right_gesture="thumb_ring"))
    evs, _ = run(e, [hand(**POINT)] * 6 + [hand(ext=("index",), half=("ring",), thumb="pinch_ring")] * 8 + [hand(**POINT)] * 14)
    assert kinds(evs) == ["right_click"]
    e2 = ge.GestureEngine(ge.GestureConfig(right_gesture="thumb_ring"))
    evs, _ = run(e2, [hand(**POINT)] * 6 + [hand(ext=("index", "middle"), thumb="pinch_middle")] * 8)
    assert "right_click" not in kinds(evs)


# ── F/G. drag ────────────────────────────────────────────────────────────────
def test_held_pinch_drags_and_release_drops():
    e = ge.GestureEngine()
    hold = [hand(cx=0.5 + i * 0.01, **PINCH) for i in range(25)]
    evs, _ = run(e, [hand(**POINT)] * 6 + hold + [hand(cx=0.75, **POINT)] * 6)
    k = kinds(evs)
    assert k == ["drag_start", "drag_end"]
    start = next(i for i, f in enumerate(evs) if any(x.kind == "drag_start" for x in f))
    m = moves(evs[start:])
    assert m[-1].x > m[0].x + 0.05                                 # the pointer follows the hand while dragging


def test_a_pinch_followed_promptly_by_movement_drags_from_where_it_was():
    e = ge.GestureEngine()
    evs, t = run(e, [hand(**POINT)] * 6)
    before = moves(evs)[-1]
    evs, _ = run(e, [hand(**PINCH)] * 4 + [hand(cx=0.5 + 0.01 * i, **PINCH) for i in range(1, 25)], t0=t)
    assert "drag_start" in kinds(evs)
    m = moves(evs)
    assert m and abs(m[0].x - before.x) < 0.02 and abs(m[0].y - before.y) < 0.02     # no jump when it starts to follow
    assert m[-1].x > m[0].x + 0.1


def test_fingers_resting_together_press_nothing_and_free_the_pointer():
    """15 Nov: the user rests thumb and index close together between clicks. That must not press, drag or click."""
    e = ge.GestureEngine()
    evs, t = run(e, [hand(**POINT)] * 6 + [hand(**PINCH)] * 40)     # 1.3 s of fingers together, hand still
    assert "drag_start" not in kinds(evs) and e.mode == "rest"
    evs, t = run(e, [hand(cx=0.5 + 0.01 * i, **PINCH) for i in range(1, 25)], t0=t)    # then the hand moves
    assert "drag_start" not in kinds(evs) and len(moves(evs)) > 10                 # pointer follows, nothing held
    evs, _ = run(e, [hand(cx=0.74, **POINT)] * 8, t0=t)                             # fingers part
    assert kinds(evs) == []                                                          # no click either


def test_a_finger_bounce_is_one_click_not_two():
    """A pinch held half a second that bounces open for 0.1 s is still one pinch."""
    e = ge.GestureEngine()
    bounce = [hand(**PINCH)] * 15 + [hand(**POINT)] * 3 + [hand(**PINCH)] * 3 + [hand(**POINT)] * 12
    evs, _ = run(e, [hand(**POINT)] * 6 + bounce)
    assert kinds(evs) == ["click"]


def test_a_quick_tap_tap_is_a_double_click():
    """The user's deliberate double click (second live check, 15 Nov): closed ~0.13 s, open for ONE frame, closed again.
    Letting go used to need three open frames, so the taps merged into one click."""
    e = ge.GestureEngine()
    taps = [hand(**PINCH)] * 4 + [hand(**POINT)] + [hand(**PINCH)] * 4 + [hand(**POINT)] * 12
    evs, _ = run(e, [hand(**POINT)] * 6 + taps)
    assert kinds(evs) == ["click", "double_click"]


def test_two_pinches_on_different_spots_are_two_clicks_not_a_double():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(cx=0.4, **POINT)] * 6 + pinch_cycle(4, 8, cx=0.4) + pinch_cycle(4, 8, cx=0.55))
    assert kinds(evs) == ["click", "click"]


def test_losing_the_hand_mid_drag_releases_the_button():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + [hand(**PINCH)] * 3 + [hand(cx=0.5 + 0.01 * i, **PINCH) for i in range(30)] + [None] * 12)
    assert kinds(evs) == ["drag_start", "drag_end", "lost"]


def test_a_brief_dropout_does_not_end_the_drag():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + [hand(**PINCH)] * 3 + [hand(cx=0.5 + 0.01 * i, **PINCH) for i in range(20)]
                 + [None] * 3 + [hand(cx=0.7, **PINCH)] * 5)
    assert kinds(evs) == ["drag_start"]


# ── H. scroll ────────────────────────────────────────────────────────────────
def scrolled(e, frames, t0=0.0):
    evs, t = run(e, frames, t0=t0)
    return [x.amount for f in evs for x in f if x.kind == "scroll"], t


def test_hold_above_where_the_v_started_scrolls_up_steadily_and_below_scrolls_down():
    """Hold-to-scroll (15 Nov 2026): the V's starting height is the centre; holding the hand above it keeps scrolling up."""
    e = ge.GestureEngine()
    _a, t = scrolled(e, [hand(cy=0.7, **V)] * 6)                     # V made: this height is the centre
    up, t = scrolled(e, [hand(cy=0.6, **V)] * 45, t0=t)             # held 0.1 of the picture higher for 1.5 s
    assert up and all(a > 0 for a in up) and sum(up) >= 6
    centre, t = scrolled(e, [hand(cy=0.7, **V)] * 30, t0=t)         # back to the centre: stops
    assert sum(centre) <= 1
    down, _ = scrolled(e, [hand(cy=0.8, **V)] * 45, t0=t)
    assert down and all(a < 0 for a in down) and sum(down) <= -6


def test_further_from_the_centre_scrolls_faster():
    def total(dy):
        e = ge.GestureEngine()
        _a, t = scrolled(e, [hand(cy=0.7, **V)] * 6)
        n, _ = scrolled(e, [hand(cy=0.7 - dy, **V)] * 30, t0=t)
        return sum(n)
    assert total(0.05) > total(0.03) > 0                          # 0.28 and 0.17 hand-heights off centre


def test_a_small_drift_inside_the_dead_zone_does_not_scroll():
    e = ge.GestureEngine()
    _a, t = scrolled(e, [hand(cy=0.7, **V)] * 6)
    n, _ = scrolled(e, [hand(cy=0.7 - 0.01, **V)] * 60, t0=t)      # 0.06 hand-heights: inside the 0.10 dead zone
    assert n == []


def test_thumb_near_the_middle_finger_in_a_v_does_not_right_click_or_block_scrolling():
    """Live check 15 Nov: in the user's V the thumb rested close to the middle finger; that was taken as a right-click
    pinch, which also stopped scrolling."""
    e = ge.GestureEngine()
    _a, t = scrolled(e, [hand(cy=0.7, **V)] * 6)
    v_thumb = dict(ext=("index", "middle"), thumb="pinch_middle")
    evs, _ = run(e, [hand(cy=0.6, **v_thumb)] * 45, t0=t)
    amounts = [x.amount for f in evs for x in f if x.kind == "scroll"]
    assert "right_click" not in kinds(evs) and sum(amounts) >= 6


def test_scroll_stops_as_soon_as_the_v_is_dropped():
    e = ge.GestureEngine()
    _a, t = scrolled(e, [hand(cy=0.7, **V)] * 6 + [hand(cy=0.6, **V)] * 20)
    n, _ = scrolled(e, [hand(cy=0.6, **POINT)] * 20, t0=t)
    assert n == []


def test_a_still_v_with_jitter_does_not_scroll():
    rng = np.random.default_rng(1)
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(cy=0.7, jitter=0.002, rng=rng, **V) for _ in range(60)])
    assert not any(x.kind == "scroll" for f in evs for x in f)


# ── I. pause / resume ────────────────────────────────────────────────────────
def test_open_palm_pauses_and_pointing_resumes_when_that_option_is_on():
    e = ge.GestureEngine(ge.GestureConfig(palm_pause=True))
    evs, t = run(e, [hand(**POINT)] * 5 + [hand(**PALM)] * 30)
    assert kinds(evs) == ["pause"] and e.paused
    evs, t = run(e, [hand(**PINCH)] * 6 + [hand(**FIST)] * 6, t0=t)
    assert kinds(evs) == [] and moves(evs) == []                   # nothing happens while paused
    evs, _ = run(e, [hand(**POINT)] * 15, t0=t)
    assert kinds(evs) == ["resume"] and not e.paused and moves(evs)


def test_a_quick_open_hand_does_not_pause():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 5 + [hand(**PALM)] * 10 + [hand(**POINT)] * 5)
    assert "pause" not in kinds(evs)


# ── M. false gestures, confidence, more than one hand ───────────────────────
def test_low_confidence_hands_are_ignored():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(score=0.3, **POINT)] * 10)
    assert moves(evs) == []


def test_tiny_far_away_hands_are_ignored():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(s=0.04, **POINT)] * 10)
    assert moves(evs) == []


def test_with_two_hands_the_chosen_side_is_followed():
    e = ge.GestureEngine(ge.GestureConfig(active_hand="left"))
    right, left = hand(cx=0.7, side="Right", **POINT), hand(cx=0.3, side="Left", **POINT)
    out = [e.update([right, left], i / 30) for i in range(8)]
    assert all(abs(m.x - left.landmarks[8][0]) < 1e-6 for m in moves(out))


def test_with_two_hands_any_side_stays_with_the_first_one():
    e = ge.GestureEngine()
    a, b = hand(cx=0.3, **POINT), hand(cx=0.7, score=0.99, **POINT)
    run(e, [a] * 5)
    out = [e.update([b, a], 1 + i / 30) for i in range(5)]
    assert all(abs(m.x - a.landmarks[8][0]) < 1e-6 for m in moves(out))


def test_random_hand_noise_makes_no_clicks():
    """Pointing and moving around for 20 s with landmark noise: no click, right click, drag or scroll."""
    rng = np.random.default_rng(7)
    e = ge.GestureEngine()
    frames = [hand(cx=0.5 + 0.15 * math.sin(i / 25), cy=0.75 + 0.05 * math.cos(i / 17), jitter=0.003, rng=rng, **POINT) for i in range(600)]
    evs, _ = run(e, frames)
    assert kinds(evs) == []


# ── a real hand (recorded fixture: landmark numbers only, from the webcam test of 14 Nov 2026) ─────────────
def replay_real(**cfg):
    import json
    from pathlib import Path
    from collections import Counter
    d = json.loads((Path(__file__).parent / "fixtures" / "air_cursor_real_hand_20261114.json").read_text())
    e = ge.GestureEngine(ge.GestureConfig(**cfg))
    per = {}
    for r in d["rows"]:
        h = Hand([tuple(p) for p in r["lm"]], r["side"], r["score"], [tuple(p) for p in r["world"]]) if r["lm"] and r["world"] else None
        c = per.setdefault(r["phase"], Counter())
        for x in e.update([h] if h else [], r["t"]):
            key = x.kind if x.kind != "scroll" else ("scroll_up" if x.amount > 0 else "scroll_down")
            c[key] += 1
    return per


def test_real_hand_pointing_moves_the_pointer_without_any_click():
    per = replay_real()
    move = per["point_move"]
    assert move["move"] >= 200 and not ({"click", "double_click", "right_click", "drag_start", "scroll_up", "scroll_down"} & set(move))


def test_real_hand_v_scrolls_palm_pauses_fist_does_nothing():
    per = replay_real(palm_pause=True)
    # The recorded V started at its lowest point, rose, and came back only to about where it began: with hold-to-scroll
    # that is "scroll up, then stop" - and no stray downward scrolling on the way back.
    assert per["v"]["scroll_up"] > 5 and per["v"]["scroll_down"] == 0
    assert per["palm"]["pause"] == 1
    assert not ({"click", "double_click", "right_click", "drag_start"} & set(per["fist"]))
    assert per["away"]["lost"] == 1


def test_real_hand_held_pinch_drags_and_thumb_middle_right_clicks():
    per = replay_real()
    assert per["pinch"]["drag_start"] == 1                         # the pinch was held closed throughout this phase
    assert per["pinch_hold"]["drag_end"] >= 1
    assert per["pinch_hold"]["right_click"] == 0                   # a fumbled pinch that touched the middle finger first
    # The thumb rested on the middle finger for about 3.5 s and let go as the "palm" step began: one right click.
    assert per["right"]["right_click"] + per["palm"]["right_click"] == 1


def replay_fixture(name, **cfg):
    import json
    from pathlib import Path
    d = json.loads((Path(__file__).parent / "fixtures" / name).read_text())
    e = ge.GestureEngine(ge.GestureConfig(**cfg))
    out = []
    for r in d["rows"]:
        h = Hand([tuple(p) for p in r["lm"]], r["side"], r["score"], [tuple(p) for p in r["world"]]) if r["lm"] and r["world"] else None
        out.append((r["phase"], e.update([h] if h else [], r["t"])))
    return out


def test_real_long_still_pinches_never_hold_the_button():
    """Second capture: pinches held still for 0.6-2.3 s. Since 15 Nov a still pinch held over a second is resting:
    it must never press the button (on its own it could start dragging whatever is under the pointer)."""
    out = replay_fixture("air_cursor_real_hand_20261114b.json")
    presses, moving_while_down, down, phase_at_press = 0, 0, False, None
    for ph, evs in out:
        for x in evs:
            if x.kind == "drag_start":
                down, phase_at_press, moved = True, ph, 0
            elif x.kind == "click":
                presses += ph == "tap"
            elif x.kind == "drag_end" and down:
                if phase_at_press == "tap" and ph == "tap":       # a tap that began and ended in the tapping step
                    presses += 1
                    moving_while_down += moved
                down = False
            elif x.kind == "move" and down:
                moved += 1
    downs = [x for ph, evs in out if ph == "tap" for x in evs if x.kind == "drag_start"]
    assert downs == [] and moving_while_down == 0


def test_real_second_capture_right_click_and_palm_pause():
    out = replay_fixture("air_cursor_real_hand_20261114b.json", palm_pause=True)
    kinds_by = {}
    for ph, evs in out:
        kinds_by.setdefault(ph, []).extend(x.kind for x in evs)
    assert kinds_by["right"].count("right_click") >= 1
    assert "pause" in kinds_by["palm"]
    assert not ({"click", "double_click", "right_click", "drag_start"} & set(kinds_by["point"]))


def test_a_right_click_waiting_for_confirmation_is_dropped_when_the_hand_leaves():
    e = ge.GestureEngine()
    evs, t = run(e, [hand(**POINT)] * 6 + [hand(ext=("index",), half=("middle",), thumb="pinch_middle")] * 6 + [hand(**POINT)] * 3)
    evs2, _ = run(e, [None] * 40 + [hand(**POINT)] * 10, t0=t)
    assert "right_click" not in kinds(evs + evs2)


# ── J/L. mapping and smoothing ───────────────────────────────────────────────
def ctl(**kw):
    """Direct (absolute) mapping: these tests feed positions straight in."""
    kw.setdefault("mode", "absolute")
    return cc.CursorController(cc.CursorConfig(**kw), preview=True, screen=lambda: (1920, 1080))


def rel(**kw):
    return cc.CursorController(cc.CursorConfig(mode="relative", **kw), preview=True, screen=lambda: (1366, 768))


def feed(c, xs, ys, t0=0.0, move=True):
    t = t0
    for x, y in zip(xs, ys):
        evs = [ge.Event("anchor", x, y)] + ([ge.Event("move", x, y)] if move else [])
        c.apply(evs, t)
        t += 1 / 30
    return t


def test_relative_slow_moves_are_fine_and_quick_flicks_go_far():
    slow, fast = rel(smoothing=0.0), rel(smoothing=0.0)
    feed(slow, [0.5 + 0.0005 * i for i in range(60)], [0.5] * 60)    # 20 camera px in 2 s
    feed(fast, [0.5 + 0.005 * i for i in range(7)], [0.5] * 7)       # the same 20 px in 0.2 s
    d_slow, d_fast = slow.pos[0] - 683, fast.pos[0] - 683
    assert 0 < d_slow < d_fast and d_fast > 3 * d_slow


def test_relative_starts_from_where_the_mouse_is():
    c = cc.CursorController(cc.CursorConfig(mode="relative"), preview=True, screen=lambda: (1366, 768), start=(100, 200))
    feed(c, [0.5 + 0.004 * i for i in range(10)], [0.5] * 10)
    assert 100 < c.pos[0] < 700 and abs(c.pos[1] - 200) < 5


def test_relative_holding_still_locks_the_pointer_against_tremor():
    rng = np.random.default_rng(4)
    c = rel(smoothing=0.65)
    t = feed(c, [0.5 + 0.004 * i for i in range(15)], [0.5] * 15)    # move, then rest
    rest_x = 0.5 + 0.004 * 14
    feed(c, [rest_x] * 10, [0.5] * 10, t0=t)
    held = c.pos
    xs = rest_x + rng.normal(0, 1.0 / 640, 150)                       # 1 camera pixel of tremor for 5 s
    ys = 0.5 + rng.normal(0, 1.0 / 480, 150)
    feed(c, list(xs), list(ys), t0=t + 10 / 30)
    assert c.locked and c.pos == held


def test_relative_a_deliberate_move_after_resting_moves_without_a_jump():
    c = rel(smoothing=0.65)
    t = feed(c, [0.5] * 20, [0.5] * 20)                               # rest: locked
    before = c.pos
    feed(c, [0.5 + 0.003 * i for i in range(1, 15)], [0.5] * 14, t0=t)
    assert c.pos[0] > before[0] + 20 and abs(c.pos[1] - before[1]) < 5


def test_relative_held_pointer_does_not_catch_up_afterwards():
    c = rel(smoothing=0.0)
    t = feed(c, [0.5 + 0.004 * i for i in range(10)], [0.5] * 10)
    held = c.pos
    t = feed(c, [0.54 + 0.004 * i for i in range(20)], [0.5] * 20, t0=t, move=False)   # hand moves while the pointer is held
    last = 0.54 + 0.004 * 19
    feed(c, [last, last], [0.5, 0.5], t0=t)                           # allowed to move again, hand where it is
    assert abs(c.pos[0] - held[0]) < 8                               # no jump by the 50 px the hand moved while held
                                                                      # (a few px of the smoothing filter settling)


def test_old_saved_settings_get_the_new_double_click_and_scroll_values_but_keep_the_users_own(monkeypatch):
    from memory import config_manager as cfgm
    store = {"air_cursor": {**ac.DEFAULTS, "double_window": 0.45, "scroll_gain": 9.0, "smoothing": 0.65, "sensitivity": 1.3}}
    store["air_cursor"].pop("pointer_mode")
    monkeypatch.setattr(cfgm, "get_pref", lambda n, d=None: store.get(n, d))
    monkeypatch.setattr(cfgm, "save_pref", lambda n, v: store.__setitem__(n, v))
    s = ac.load_settings()
    assert s["double_window"] == 0.6 and s["smoothing"] == 0.65 and s["sensitivity"] == 1.3 and s["pointer_mode"] == "relative"
    ac.save_settings({"speed": 1.2})
    assert store["air_cursor"]["version"] == ac.SETTINGS_VERSION
    store["air_cursor"]["double_window"] = 0.5                       # chosen after the upgrade: kept
    assert ac.load_settings()["double_window"] == 0.5


def test_relative_stays_on_screen():
    c = rel(smoothing=0.0)
    feed(c, [0.5 + 0.05 * i for i in range(30)], [0.5 - 0.05 * i for i in range(30)])
    assert c.pos == (1366 - 3, 2)


def test_region_maps_to_the_whole_screen_and_stays_inside_it():
    c = ctl(smoothing=0.0)
    x0, y0, x1, y1 = c.cfg.region
    assert c.map(x0, y0, 0.0) == (2, 2)
    c.reset_motion()
    assert c.map(x1, y1, 1.0) == (1920 - 3, 1080 - 3)
    c.reset_motion()
    assert c.map(0.0, 0.0, 2.0) == (2, 2) and c.map(1.0, 1.0, 3.0)[0] <= 1917   # outside the region: clamped


def test_mirrored_picture_moving_the_hand_right_moves_the_pointer_right():
    c = ctl(smoothing=0.0)
    a = c.map(0.4, 0.4, 0.0)
    b = c.map(0.6, 0.4, 0.1)
    assert b[0] > a[0]


def test_resolution_changes_are_followed():
    size = [(1920, 1080)]
    c = cc.CursorController(cc.CursorConfig(smoothing=0.0), preview=True, screen=lambda: size[0])
    x1, y1 = c.cfg.region[2], c.cfg.region[3]
    assert c.map(x1, y1, 0.0)[0] == 1917
    size[0] = (1366, 768)
    c._screen_checked = 0.0
    c.reset_motion()
    assert c.map(x1, y1, 1.0) == (1366 - 3, 768 - 3)


def test_smoothing_removes_jitter_but_follows_a_real_move_quickly():
    rng = np.random.default_rng(3)
    c = ctl(smoothing=0.6)
    nx, ny = rng.normal(0, 0.003, 90), rng.normal(0, 0.003, 90)      # fingertip jitter of 0.3% of the picture
    still = [c.map(0.5 + nx[i], 0.45 + ny[i], i / 30) for i in range(90)]
    raw_sd = np.std(nx[30:]) / 0.64 * 1920                           # the same jitter, unfiltered, in pixels
    assert np.std([p[0] for p in still[30:]]) < raw_sd * 0.5         # at least halved (measured: 32-47% left)
    t0 = 3.0
    path = [c.map(0.5 + 0.2 * min(1, i / 6), 0.45, t0 + i / 30) for i in range(20)]
    target = c.map(0.7, 0.45, t0 + 20 / 30)[0]
    reach = next(i for i, p in enumerate(path) if p[0] >= target - 0.1 * (target - path[0][0]))
    assert reach <= 10                                              # within a third of a second


def test_sensitivity_widens_movement_around_the_centre():
    lo, hi = ctl(smoothing=0.0, sensitivity=1.0), ctl(smoothing=0.0, sensitivity=1.5)
    assert abs(hi.map(0.6, 0.42, 0)[0] - 960) > abs(lo.map(0.6, 0.42, 0)[0] - 960)


# ── P. carrying out actions (no real mouse) ──────────────────────────────────
def test_events_become_actions_in_preview():
    c = ctl(smoothing=0.0)
    E = ge.Event
    c.apply([E("move", 0.5, 0.4)], 0.0)
    c.apply([E("click")], 0.1)
    c.apply([E("double_click")], 0.2)
    c.apply([E("right_click")], 0.3)
    c.apply([E("drag_start")], 0.4)
    c.apply([E("drag_end")], 0.5)
    c.apply([E("scroll", amount=2)], 0.6)
    assert [a[0] for a in c.actions] == ["move", "click", "click", "right_click", "down", "up", "scroll"]
    assert c.actions[1][1:] == c.actions[2][1:]                     # both clicks on the same pixel: a real double click


def test_pointer_dead_zone_ignores_tiny_moves():
    c = ctl(smoothing=0.0)
    c.apply([ge.Event("move", 0.5, 0.4)], 0.0)
    c.apply([ge.Event("move", 0.5005, 0.4)], 0.03)
    assert [a[0] for a in c.actions] == ["move"]


def test_stop_and_lost_release_a_held_button():
    c = ctl()
    c.apply([ge.Event("move", 0.5, 0.4), ge.Event("drag_start")], 0.0)
    c.apply([ge.Event("lost")], 0.1)
    assert c.actions[-1] == ("up",) and not c.dragging
    c.apply([ge.Event("drag_start")], 0.2)
    c.release()
    assert c.actions[-1] == ("up",) and not c.dragging


def test_real_mode_goes_through_core_inputs_with_failsafe_untouched(monkeypatch):
    import pyautogui
    from core import inputs
    calls = []
    for name in ("moveTo", "mouseDown", "mouseUp", "click", "scroll"):
        monkeypatch.setattr(pyautogui, name, lambda *a, _n=name, **k: calls.append((_n, a, k)))
    monkeypatch.setattr(inputs, "buttons_down", lambda: ["left"])
    c = cc.CursorController(cc.CursorConfig(smoothing=0.0, mode="absolute"), preview=False, screen=lambda: (1920, 1080))
    E = ge.Event
    c.apply([E("move", 0.5, 0.4)], 0.0)
    assert wait_for(lambda: any(n == "moveTo" for n, _a, _k in calls), 2.0)          # the glide thread moved the pointer
    c.apply([E("click"), E("right_click"), E("drag_start"), E("drag_end"), E("scroll", amount=-1)], 0.1)
    c.close()
    names = [n for n, _a, _k in calls if n != "moveTo"]
    assert names == ["click", "click", "mouseDown", "mouseUp", "scroll"]
    assert all(k.get("_pause") is False for n, _a, k in calls if n in ("mouseDown", "mouseUp", "moveTo"))
    assert [k.get("button") for n, _a, k in calls if n == "click"] == ["left", "right"]
    assert pyautogui.FAILSAFE is True


def test_glide_moves_the_real_pointer_smoothly_toward_the_target(monkeypatch):
    from core import inputs
    seen = []
    monkeypatch.setattr(inputs, "move_to", lambda x, y: seen.append((x, y)))
    g = cc._Glide(tau=0.03)
    g.set(100, 100)
    g.set(400, 100)
    assert wait_for(lambda: seen and seen[-1] == (400, 100), 2.0)
    g.stop()
    xs = [x for x, _y in seen]
    assert len(set(xs)) >= 5 and xs == sorted(xs)                     # many small steps, never backwards


def test_a_slow_second_pinch_still_makes_a_real_windows_double_click(monkeypatch):
    c = ctl(smoothing=0.0)
    c.double_click_ms = 340                                           # this PC's setting
    c.apply([ge.Event("move", 0.5, 0.4)], 0.0)
    c.apply([ge.Event("click")], 0.1)
    c.apply([ge.Event("double_click")], 0.6)                          # second pinch closed 0.5 s later: too late for Windows
    assert [a[0] for a in c.actions] == ["move", "click", "double"] and c.actions[1][1:] == c.actions[2][1:]


def test_a_quick_second_pinch_completes_the_double_click_with_one_more_click():
    c = ctl(smoothing=0.0)
    c.double_click_ms = 340
    c.apply([ge.Event("move", 0.5, 0.4)], 0.0)
    c.apply([ge.Event("click")], 0.1)
    c.apply([ge.Event("double_click")], 0.2)                          # immediately: within Windows' 340 ms
    assert [a[0] for a in c.actions] == ["move", "click", "click"]


def test_double_click_fires_as_the_second_pinch_closes():
    e = ge.GestureEngine()
    evs, _ = run(e, [hand(**POINT)] * 6 + pinch_cycle(4, 8) + [hand(**PINCH)] * 3)
    frames = [kinds([f]) for f in evs]
    first_pinch_frames = [i for i, k in enumerate(frames) if "double_click" in k]
    assert first_pinch_frames and first_pinch_frames[0] <= 6 + 4 + 8 + 2       # not waiting for the second release


def test_release_buttons_only_releases_what_is_held(monkeypatch):
    import pyautogui
    from core import inputs
    ups = []
    monkeypatch.setattr(pyautogui, "mouseUp", lambda **k: ups.append(k["button"]))
    monkeypatch.setattr(inputs, "buttons_down", lambda: [])
    inputs.release_buttons(("left", "right"))
    assert ups == []                                               # never a lone right-button release (it can open a menu)
    monkeypatch.setattr(inputs, "buttons_down", lambda: ["left"])
    inputs.release_buttons(("left", "right"))
    assert ups == ["left"]


# ── K. calibration and saved settings ────────────────────────────────────────
def test_calibration_learns_the_region_and_the_pinch():
    cal = hc.Calibration()
    t = 0.0
    for _ in range(40):
        cal.feed(hand(cx=0.30, cy=0.55, **POINT), t); t += 1 / 30
    assert cal.name == "bottom_right"
    for _ in range(40):
        cal.feed(hand(cx=0.68, cy=0.95, **POINT), t); t += 1 / 30
    assert cal.name == "pinch"
    for _ in range(2):
        for _ in range(6):
            cal.feed(hand(cx=0.5, **PINCH), t); t += 1 / 30
        for _ in range(6):
            cal.feed(hand(cx=0.5, **POINT), t); t += 1 / 30
    r = cal.result
    assert r and r["calibrated"]
    tl, br = hand(cx=0.30, cy=0.55, **POINT).landmarks[8], hand(cx=0.68, cy=0.95, **POINT).landmarks[8]
    assert abs(r["region"][0] - (tl[0] - hc.MARGIN)) < 0.01 and abs(r["region"][3] - (br[1] + hc.MARGIN)) < 0.01
    assert 0.10 <= r["pinch_on"] < r["pinch_off"] <= 0.55


def test_a_moving_hand_is_not_recorded_as_a_corner():
    cal = hc.Calibration()
    for i in range(90):
        cal.feed(hand(cx=0.3 + 0.004 * i, **POINT), i / 30)
    assert cal.name == "top_left"


def test_corners_too_close_together_restart_the_calibration():
    cal = hc.Calibration()
    t = 0.0
    for c in ((0.45, 0.7), (0.5, 0.75)):
        for _ in range(40):
            cal.feed(hand(cx=c[0], cy=c[1], **POINT), t); t += 1 / 30
    for _ in range(2):
        for h in [hand(**PINCH)] * 6 + [hand(**POINT)] * 6:
            cal.feed(h, t); t += 1 / 30
    assert cal.result is None and cal.name == "top_left" and "too close" in cal.message


def test_settings_are_saved_under_their_own_key_and_nothing_else_changes(monkeypatch):
    store = {"gemini_api_key": "secret", "camera_index": 1, "user_name": "x"}
    from memory import config_manager as cfgm
    monkeypatch.setattr(cfgm, "get_pref", lambda n, d=None: store.get(n, d))
    monkeypatch.setattr(cfgm, "save_pref", lambda n, v: store.__setitem__(n, v))
    s = ac.save_settings({"sensitivity": 1.4, "region": [0.2, 0.2, 0.8, 0.7]})
    assert store["air_cursor"]["sensitivity"] == 1.4 and s["region"] == [0.2, 0.2, 0.8, 0.7]
    assert store["gemini_api_key"] == "secret" and store["camera_index"] == 1 and store["user_name"] == "x"
    assert ac.load_settings()["sensitivity"] == 1.4


@pytest.mark.parametrize("bad", [{"sensitivity": 99}, {"region": [0.5, 0.5, 0.52, 0.51]}, {"pinch_on": "abc"},
                                 {"right_gesture": "nose"}, {"region": "x"}])
def test_damaged_settings_fall_back_to_safe_values(bad):
    s = ac.clean({**ac.DEFAULTS, **bad})
    assert 0.5 <= s["sensitivity"] <= 2.0 and s["region"][2] - s["region"][0] >= 0.15
    assert 0.15 <= s["pinch_on"] <= 0.5 and s["right_gesture"] in ("thumb_middle", "thumb_ring")


# ── N/O/R. the shared camera ─────────────────────────────────────────────────
class FakeCap:
    instances: list = []

    def __init__(self, index, fail_after=None, fps=200):
        self.index, self.released, self.reads = index, False, 0
        self.fail_after, self.dt = fail_after, 1 / fps
        FakeCap.instances.append(self)

    def read(self):
        time.sleep(self.dt)
        self.reads += 1
        if self.fail_after is not None and self.reads > self.fail_after:
            return False, None
        return True, np.full((48, 64, 3), self.reads % 255, np.uint8)

    def release(self):
        self.released = True


def open_counter(fail_after=None, refuse=()):
    def opener(index):
        if index in refuse:
            return None
        return FakeCap(index, fail_after)
    return opener


@pytest.fixture(autouse=True)
def _fresh_caps():
    FakeCap.instances = []
    yield


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_one_device_open_shared_by_several_consumers_and_released_by_the_last():
    cam = cm.CameraManager(opener=open_counter())
    a = cam.subscribe("preview", index=0)
    b = cam.subscribe("air-cursor", index=0)
    fa, _t, sa = a.wait(1.0)
    fb, _t, sb = b.wait(1.0)
    assert fa is not None and fb is not None and len(FakeCap.instances) == 1 and cam.opens == 1
    assert sorted(cam.consumers()) == ["air-cursor", "preview"]
    a.close()
    assert not FakeCap.instances[0].released                        # the other consumer still has it
    b.close()
    assert wait_for(lambda: FakeCap.instances[0].released) and cam.status()["state"] == "off"


def test_consumers_get_only_the_newest_frame_never_a_backlog():
    cam = cm.CameraManager(opener=open_counter())
    sub = cam.subscribe("slow", index=0)
    sub.wait(1.0)
    time.sleep(0.2)                                                   # about 40 frames arrive meanwhile
    _f, _t, seq = sub.wait(1.0)
    _f, _t, seq2 = sub.wait(1.0)
    assert seq2 - seq <= 3
    sub.close()


def test_snapshot_uses_the_running_stream_instead_of_opening_again():
    cam = cm.CameraManager(opener=open_counter())
    live = cam.subscribe("air-cursor", index=0)
    live.wait(1.0)
    frame = cam.snapshot(index=0)
    assert frame is not None and cam.opens == 1 and len(FakeCap.instances) == 1
    live.close()


def test_snapshot_alone_opens_briefly_and_releases():
    cam = cm.CameraManager(opener=open_counter())
    frame = cam.snapshot(index=0, warmup=3)
    assert frame is not None and wait_for(lambda: FakeCap.instances[-1].released)


def test_camera_that_cannot_be_opened_reports_why_and_snapshot_fails_cleanly(monkeypatch):
    monkeypatch.setattr(cm, "REOPEN_DELAYS", (0.05,))
    cam = cm.CameraManager(opener=open_counter(refuse=(3,)))
    with pytest.raises(RuntimeError, match="could not be opened"):
        cam.snapshot(index=3, timeout=0.5)
    assert wait_for(lambda: cam.status()["state"] == "off")


def test_a_camera_that_stops_delivering_is_reopened(monkeypatch):
    monkeypatch.setattr(cm, "REOPEN_DELAYS", (0.05,))
    cam = cm.CameraManager(opener=open_counter(fail_after=20))
    sub = cam.subscribe("air-cursor", index=0)
    assert wait_for(lambda: cam.opens >= 2, 5.0)                      # unplugged / taken, then back
    assert FakeCap.instances[0].released
    sub.close()


def test_rapid_subscribe_and_close_never_opens_the_device_twice_at_once():
    cam = cm.CameraManager(opener=open_counter())
    for _ in range(25):
        s = cam.subscribe("x", index=0)
        s.close()
    time.sleep(0.2)
    assert all(c.released for c in FakeCap.instances)
    s = cam.subscribe("x", index=0)
    assert s.wait(1.0)[0] is not None
    s.close()
    assert wait_for(lambda: all(c.released for c in FakeCap.instances))


def test_stop_all_releases_the_camera_whoever_holds_it():
    cam = cm.CameraManager(opener=open_counter())
    for n in ("a", "b", "c"):
        cam.subscribe(n, index=0)
    cam.stop_all()
    assert wait_for(lambda: FakeCap.instances[0].released) and cam.consumers() == []


# ── the service, end to end with a fake camera and a scripted tracker ───────
class ScriptedTracker:
    def __init__(self, script):
        self.script, self.i, self.closed = script, 0, False

    def process(self, frame, ts):
        h = self.script[min(self.i, len(self.script) - 1)]
        self.i += 1
        return SimpleNamespace(hands=[h] if h is not None else [], ms=1.0)

    def close(self):
        self.closed = True


def make_service(script, monkeypatch, store=None):
    store = store if store is not None else {}
    from memory import config_manager as cfgm
    monkeypatch.setattr(cfgm, "get_pref", lambda n, d=None: store.get(n, d))
    monkeypatch.setattr(cfgm, "save_pref", lambda n, v: store.__setitem__(n, v))
    cam = cm.CameraManager(opener=lambda i: FakeCap(i, fps=60))
    tracker = ScriptedTracker(script)
    svc = ac.AirCursor(camera=cam, tracker_factory=lambda: tracker)
    return svc, cam, tracker


def test_service_runs_gestures_in_preview_without_touching_the_mouse(monkeypatch):
    script = [hand(**POINT)] * 10 + [hand(**PINCH)] * 4 + [hand(**POINT)] * 400
    svc, cam, _t = make_service(script, monkeypatch)
    import pyautogui
    monkeypatch.setattr(pyautogui, "moveTo", lambda *a, **k: (_ for _ in ()).throw(AssertionError("mouse moved in preview")))
    assert "preview" in svc.start(preview=True)
    assert wait_for(lambda: any(a[0] == "click" for a in svc.controller.actions), 4.0)
    st = svc.status()
    assert st["running"] and st["preview"] and st["camera"] == "running" and st["fps"] >= 0
    svc.stop()
    assert not svc.running and wait_for(lambda: FakeCap.instances[-1].released)


def test_stopping_mid_drag_releases_the_button(monkeypatch):
    svc, cam, _t = make_service([hand(**POINT)] * 6 + [hand(**PINCH)] * 3
                                + [hand(cx=0.3 + 0.0002 * i, **PINCH) for i in range(2000)], monkeypatch,
                                store={"air_cursor": {"easy": False}})
    svc.start(preview=True)
    assert wait_for(lambda: svc.controller.dragging, 4.0)
    svc.stop()
    assert not svc.controller.dragging and svc.controller.actions[-1] == ("up",)


def test_pause_and_resume_from_voice_or_ui(monkeypatch):
    svc, cam, _t = make_service([hand(cx=0.3 + 0.002 * (i % 200), **POINT) for i in range(3000)], monkeypatch)
    svc.start(preview=True)
    assert wait_for(lambda: svc.controller.actions, 3.0)
    assert "paused" in svc.pause()
    n = len(svc.controller.actions)
    time.sleep(0.3)
    assert len(svc.controller.actions) == n
    svc.resume()
    assert wait_for(lambda: len(svc.controller.actions) > n, 3.0)
    svc.stop()


def test_many_rapid_start_stop_requests_end_cleanly(monkeypatch):
    svc, cam, _t = make_service([hand(**POINT)] * 50, monkeypatch)
    threads = [threading.Thread(target=(svc.start if i % 2 == 0 else svc.stop), kwargs={"preview": True} if i % 2 == 0 else {})
               for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    svc.stop()
    assert not svc.running and wait_for(lambda: all(c.released for c in FakeCap.instances), 4.0)
    assert cam.consumers() == []


def test_tracker_preflight_retries_a_missing_or_broken_install(monkeypatch):
    import sys
    from types import ModuleType
    from core import hand_tracker as ht

    monkeypatch.setattr(ht, "_mp", None)
    monkeypatch.setattr(ht, "model_ok", lambda: (True, ""))
    monkeypatch.setattr(ht.importlib.util, "find_spec", lambda name: None)
    ready, why = ht.available()
    assert not ready and "setup.py --air-cursor" in why

    monkeypatch.setattr(ht.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setitem(sys.modules, "mediapipe", ModuleType("mediapipe"))
    monkeypatch.setitem(sys.modules, "mediapipe.tasks.python", None)
    ready, why = ht.available()
    assert not ready and "could not load" in why
    monkeypatch.setitem(sys.modules, "mediapipe.tasks.python", SimpleNamespace(BaseOptions=object, vision=object()))
    assert ht.available() == (True, "")


def test_unavailable_tracking_is_reported_and_jarvis_carries_on(monkeypatch):
    from core import hand_tracker
    monkeypatch.setattr(hand_tracker, "available", lambda: (False, "The hand-tracking package (mediapipe) is not installed."))
    svc = ac.AirCursor(camera=cm.CameraManager(opener=open_counter()))
    msg = svc.start()
    assert "not available" in msg and "mediapipe" in msg and not svc.running and FakeCap.instances == []


def test_air_cursor_is_off_when_created():
    svc = ac.AirCursor(camera=cm.CameraManager(opener=open_counter()))
    assert not svc.running and FakeCap.instances == []


def test_a_mouse_failsafe_stops_air_cursor(monkeypatch):
    svc, cam, _t = make_service([hand(cx=0.3 + 0.001 * i, **POINT) for i in range(3000)], monkeypatch)
    import pyautogui
    from core import inputs

    def corner(*a, **k):
        raise pyautogui.FailSafeException("corner")
    monkeypatch.setattr(inputs, "move_to", corner)
    svc.start(preview=False)
    assert wait_for(lambda: not svc.running, 4.0)
    assert "corner" in svc.status()["error"]
    svc.stop()


# ── S. typed and spoken commands ─────────────────────────────────────────────
@pytest.mark.parametrize("text,action", [
    ("enable air cursor", "start"), ("jarvis, turn on air cursor", "start"), ("start air mouse", "start"),
    ("disable air cursor", "stop"), ("stop the air cursor", "stop"), ("turn off air cursor", "stop"),
    ("pause air cursor", "pause"), ("resume air cursor", "resume"), ("calibrate air cursor", "calibrate"),
    ("air cursor status", "status"),
])
def test_typed_commands_route_to_the_tool(text, action):
    from core.command_router import route
    assert route(text) == ("air_cursor", {"action": action})


@pytest.mark.parametrize("text,args", [
    ("set air cursor sensitivity to 1.5", {"action": "set", "setting": "sensitivity", "value": "1.5"}),
    ("increase cursor sensitivity", {"action": "set", "setting": "sensitivity", "value": "up"}),
    ("make the air cursor smoother", {"action": "set", "setting": "smoothing", "value": "up"}),
])
def test_setting_changes_route_to_the_tool(text, args):
    from core.command_router import route
    assert route(text) == ("air_cursor", args)


def test_tool_starts_stops_and_changes_settings(monkeypatch):
    from actions import air_cursor_control as tool
    svc, cam, _t = make_service([hand(**POINT)] * 500, monkeypatch)
    monkeypatch.setattr(ac, "service", lambda: svc)
    assert "Air Cursor is on" in tool.air_cursor({"action": "start"}) and svc.running and not svc.preview
    out = tool.air_cursor({"action": "set", "setting": "sensitivity", "value": "up"})
    assert "1.2" in out and svc.settings["sensitivity"] == pytest.approx(1.2)
    assert "paused" in tool.air_cursor({"action": "pause"})
    assert "resumed" in tool.air_cursor({"action": "resume"})
    assert "stopped" in tool.air_cursor({"action": "stop"}) and not svc.running
    assert "is on" not in tool.air_cursor({"action": "status"})


def test_tool_calibrate_asks_the_ui(monkeypatch):
    from actions import air_cursor_control as tool
    svc, cam, _t = make_service([hand(**POINT)] * 50, monkeypatch)
    monkeypatch.setattr(ac, "service", lambda: svc)
    shown = []
    svc.ui_hooks["calibrate"] = lambda: shown.append(1)
    assert "calibration" in tool.air_cursor({"action": "calibrate"}).lower() and shown == [1]


def test_tool_is_registered_with_a_permission_level_and_no_card():
    from core import permissions
    from actions import air_cursor_control as tool
    assert tool.TOOL["name"] == "air_cursor" and tool.TOOL["handler"] is tool.air_cursor
    level, _why = permissions.classify("air_cursor", {"action": "start"})
    assert level == permissions.Level.MODIFY and not permissions.needs_runtime_gate("air_cursor", {"action": "start"})


# ── Q. the JARVIS window ─────────────────────────────────────────────────────
@pytest.fixture
def qapp():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_settings_page_builds_and_its_controls_reach_the_service(qapp, monkeypatch):
    from core import air_cursor_ui as acu
    svc, cam, _t = make_service([hand(**POINT)] * 3000, monkeypatch)
    page = acu.AirCursorPage(svc)
    assert page._start_btn.text().upper().startswith("START")
    page._preview_box.setChecked(True)
    page._start_btn.click()
    assert wait_for(lambda: svc.running, 3.0) and svc.preview
    page._sens.setValue(150)
    assert svc.settings["sensitivity"] == pytest.approx(1.5)
    assert page._mode_combo.currentIndex() == 0 and svc.controller.cfg.steer == "finger"
    page._mode_combo.setCurrentIndex(1)                              # Hand (touchpad style)
    assert svc.settings["steer"] == "hand" and svc.settings["pointer_mode"] == "relative"
    assert svc.engine.cfg.steer == "hand" and svc.controller.cfg.steer == "hand"
    page._mode_combo.setCurrentIndex(0)
    assert svc.settings["steer"] == "finger"
    page._start_btn.click()
    assert wait_for(lambda: not svc.running, 3.0)
    page.close()


def test_indicator_shows_the_state_without_taking_clicks(qapp):
    from PyQt6.QtCore import Qt
    from core import air_cursor_ui as acu
    ind = acu.AirCursorIndicator()
    ind.show_status({"running": True, "preview": False, "paused": False, "camera": "running", "hand": True, "gesture": "point",
                     "mode": "pointer", "fps": 28.4, "latency_ms": 41.0, "calibrated": True, "last_action": "", "error": ""})
    txt = ind.text()
    assert "AIR CURSOR ACTIVE" in txt and "HAND DETECTED" in txt and "28 FPS" in txt and "POINTER" in txt
    assert ind.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    ind.show_status({"running": True, "preview": False, "paused": False, "camera": "running", "hand": False, "gesture": "none",
                     "mode": "lost", "fps": 0, "latency_ms": 0, "calibrated": False, "last_action": "", "error": ""})
    assert "TRACKING LOST" in ind.text()
    ind.show_status({"running": False, "error": ""})
    assert not ind.isVisible()
    ind.close()


def test_calibration_screen_tracks_in_preview_saves_and_restores(qapp, monkeypatch):
    from core import air_cursor_ui as acu
    store = {}
    svc, cam, _t = make_service([hand(**POINT)] * 5000, monkeypatch, store)
    ov = acu.CalibrationOverlay(svc)
    assert "started" in ov.begin().lower()
    assert svc.running and svc.preview                              # the mouse is never driven while calibrating
    ov.cal.result = {"region": [0.2, 0.2, 0.75, 0.7], "pinch_on": 0.15, "pinch_off": 0.3, "calibrated": True, "calibrated_at": "x"}
    ov._tick()
    assert store["air_cursor"]["calibrated"] and store["air_cursor"]["region"] == [0.2, 0.2, 0.75, 0.7]
    ov.close()
    assert wait_for(lambda: not svc.running, 4.0)                  # it was off before calibration, so it is off again
    assert wait_for(lambda: all(c.released for c in FakeCap.instances), 4.0)


def test_settings_hub_has_an_air_cursor_tab(qapp):
    import ui
    hub = ui.SettingsHubModal()
    labels = [b.text() for b in hub._tab_btns]
    assert any("Air Cursor" in t for t in labels)
    hub.close()



# ── the recording of 15 Nov 2026 (the problems the user reported) ───────────
def replay_with_pointer(name, steer="hand"):
    """The 15 Nov morning recording was of whole-hand steering, so it is replayed with steer="hand" by default."""
    import json
    from pathlib import Path
    from collections import Counter
    d = json.loads((Path(__file__).parent / "fixtures" / name).read_text())
    e = ge.GestureEngine(ge.GestureConfig(steer=steer))
    c = cc.CursorController(cc.CursorConfig(smoothing=0.65, mode="relative", steer=steer), preview=True,
                            screen=lambda: (1366, 768), start=(683, 384))
    per, t0 = {}, {}
    for r in d["rows"]:
        h = Hand([tuple(p) for p in r["lm"]], r["side"], r["score"], [tuple(p) for p in r["world"]]) if r["lm"] and r["world"] else None
        n0 = len(c.actions)
        evs = e.update([h] if h else [], r["t"])
        done = c.apply(evs, r["t"])
        t0.setdefault(r["phase"], r["t"])
        ph = per.setdefault(r["phase"], {"acts": Counter(), "pos": [], "scroll": 0, "paused": 0, "timed": [], "clicks": [],
                                         "gaps": []})
        ph["paused"] += e.paused
        ph.setdefault("done", Counter()).update(done)
        if h is not None:
            ph["gaps"].append((r["t"], ge.features(h).pinch_index))
        for a in c.actions[n0:]:
            if a[0] == "scroll":
                ph["scroll"] += a[1]
            elif a[0] != "move":
                ph["acts"][a[0]] += 1
                if a[0] in ("click", "double"):
                    ph["clicks"].append((r["t"], (a[1], a[2])))
        if c.pos is not None:
            ph["pos"].append(c.pos)
            ph["timed"].append((r["t"] - t0[r["phase"]], r["t"], c.pos))
    return per


def test_real_open_hand_steers_and_never_pauses():
    per = replay_with_pointer("air_cursor_real_hand_20261115.json")
    assert sum(p["paused"] for p in per.values()) == 0              # was: paused for most of the session
    pos = np.array(per["move"]["pos"], float)
    assert np.ptp(pos[:, 0]) > 200                                  # the open hand moved the pointer


def test_real_holding_still_keeps_the_pointer_steady():
    per = replay_with_pointer("air_cursor_real_hand_20261115.json")
    pos = np.array(per["still"]["pos"], float)
    assert np.ptp(pos[:, 0]) < 100 and np.ptp(pos[:, 1]) < 100      # was 202 x 288 px before steering by the palm
    # One real pinch at the very end of this step (closed 5.94-6.00 s, open 6.03 s): since letting go of a short tap
    # takes one clearly open frame, its click falls in this step instead of the next. Nothing before it.
    early = [tc for tc, _p in per["still"]["clicks"] if tc - per["still"]["timed"][0][1] < 5.9]
    assert early == [] and per["still"]["acts"]["down"] == 0


def test_real_double_clicks_and_single_clicks():
    per = replay_with_pointer("air_cursor_real_hand_20261115.json")
    assert per["double"]["done"]["double click"] >= 2               # was 0: Windows saw two single clicks
    # The "single" step held 4 pairs of very short taps (closed 0.10 s, closed again 0.1 s later) - the same rhythm as the
    # user's deliberate tap-tap double clicks of the second live check - and 4 clicks. Until 15 Nov evening the second tap
    # was thrown away as a bounce; now each pair is a double click.
    singles = per["single"]["done"]
    assert singles["double click"] == 4 and 3 <= singles["click"] <= 5 and per["single"]["acts"]["down"] == 0


def test_real_holding_the_v_low_scrolls_down():
    per = replay_with_pointer("air_cursor_real_hand_20261115.json")
    assert per["v_down"]["scroll"] <= -5                            # was -1 with the old dead zone


# ── finger steering: the recording of 15 Nov 2026, hand resting, only the index finger moving ────────────
FINGER_REC = "air_cursor_real_finger_20261115.json"


def test_real_finger_alone_moves_the_pointer_far():
    """The user: "I don't want to move my whole hand, just my index finger". Left-right and up-down, hand resting."""
    per = replay_with_pointer(FINGER_REC, steer="finger")
    lr = np.array([p for tt, _t, p in per["f_lr"]["timed"] if tt >= 2.7], float)
    ud = np.array([p for tt, _t, p in per["f_ud"]["timed"] if tt >= 0.5], float)
    assert np.ptp(lr[:, 0]) > 500                                   # a finger swing crosses a good part of the 1366 px screen
    assert np.ptp(ud[:, 1]) > 350
    hand_per = replay_with_pointer(FINGER_REC, steer="hand")        # the same finger movement with hand steering: hardly any
    hl = np.array([p for tt, _t, p in hand_per["f_lr"]["timed"] if tt >= 2.7], float)
    assert np.ptp(hl[:, 0]) < 150


def test_real_finger_held_still_locks_the_pointer():
    per = replay_with_pointer(FINGER_REC, steer="finger")
    still = np.array([p for tt, _t, p in per["f_lr"]["timed"] if 0.3 <= tt < 2.6], float)   # finger at rest before moving
    assert np.ptp(still[:, 0]) <= 6 and np.ptp(still[:, 1]) <= 6


def test_real_finger_clicks_land_where_the_finger_pointed():
    """Pinching bends the index ~60 camera px down and back: before the rewind and settle every click landed ~150 px
    off. Compared with where the pointer was when the gap was widest just before each click."""
    per = replay_with_pointer(FINGER_REC, steer="finger")
    errors = []
    for ph in ("f_point", "f_click"):
        hist = [(t, p) for _tt, t, p in per[ph]["timed"]]
        for tc, at in per[ph]["clicks"]:
            win = [(g, t) for t, g in per[ph]["gaps"] if tc - 1.0 < t < tc - 0.2]
            t_open = max(win)[1]
            aim = [p for t, p in hist if t <= t_open][-1]
            errors.append(math.hypot(at[0] - aim[0], at[1] - aim[1]))
    assert len(errors) == 6                                         # the user pinched once while pointing, 5 times after
    assert np.median(errors) < 30 and max(errors) < 80
    acts = per["f_click"]["acts"]
    assert acts["down"] == 0 and acts["right_click"] == 0


def test_real_finger_movement_alone_never_clicks():
    per = replay_with_pointer(FINGER_REC, steer="finger")
    for ph in ("f_still", "f_lr", "f_ud", "f_circle"):
        assert not per[ph]["acts"], ph


def test_pinch_start_puts_the_pointer_back_where_the_fingers_began_to_close():
    c = rel(smoothing=0.0)
    t = feed(c, [0.5 + 0.004 * i for i in range(10)], [0.5] * 10)
    t_close, before = t, c.pos
    t = feed(c, [0.536] * 4, [0.5 + 0.02 * i for i in range(4)], t0=t)    # the finger dips toward the thumb
    assert c.pos[1] > before[1] + 20
    c.apply([ge.Event("anchor", 0.536, 0.56), ge.Event("hold", t=t_close - 1 / 30)], t)
    assert math.hypot(c.pos[0] - before[0], c.pos[1] - before[1]) < 3


def test_after_letting_go_the_finger_springing_back_does_not_move_the_pointer():
    e = ge.GestureEngine()
    evs, t = run(e, [hand(**POINT)] * 6 + [hand(**PINCH)] * 4)
    evs2, _ = run(e, [hand(cy=0.70, **POINT)] * 12, t0=t)              # released, finger moving back up
    flat = [x.kind for f in evs2 for x in f]
    assert "click" in flat
    i_click = next(i for i, f in enumerate(evs2) if any(x.kind == "click" for x in f))
    settle_frames = int(ge.SETTLE * 30)
    assert all(x.kind != "move" for f in evs2[i_click:i_click + settle_frames] for x in f)
    assert any(x.kind == "move" for f in evs2[i_click + settle_frames + 1:] for x in f)


def test_steer_setting_defaults_to_finger_and_old_saves_get_it(monkeypatch):
    from memory import config_manager as cfgm
    store = {"air_cursor": {**{k: v for k, v in ac.DEFAULTS.items() if k != "steer"}, "version": 3, "smoothing": 0.7}}
    monkeypatch.setattr(cfgm, "get_pref", lambda n, d=None: store.get(n, d))
    monkeypatch.setattr(cfgm, "save_pref", lambda n, v: store.__setitem__(n, v))
    s = ac.load_settings()
    assert s["steer"] == "finger" and s["smoothing"] == 0.7
    assert ac.clean({**s, "steer": "elbow"})["steer"] == "finger"
    ac.save_settings({"steer": "hand"})
    assert ac.load_settings()["steer"] == "hand"


FINGER_LIVE = "air_cursor_real_finger_live_20261115.json"     # live finger check of 15 Nov 2026 (landmark numbers only)


def test_real_finger_moving_down_past_the_thumb_does_not_click():
    """Live check: bending the index down to move the pointer down put the fingertip in front of the thumb. The picture
    showed them together (gap 0.11) but in 3D they stayed 0.45-0.66 apart: 4 clicks just from steering. Now none."""
    per = replay_with_pointer(FINGER_LIVE, steer="finger")
    early = [tc for tc, _p in per["move"]["clicks"] if tc - per["move"]["timed"][0][1] < 7.5]
    assert early == []


def test_real_letting_go_while_forming_the_v_does_not_click():
    per = replay_with_pointer(FINGER_LIVE, steer="finger")
    assert per["scroll_up"]["acts"]["double"] == 0
    assert per["scroll_up"]["acts"]["click"] <= 2                  # was 3 clicks and a double click


def test_a_one_frame_tracking_jump_while_pinched_is_not_a_drag():
    e = ge.GestureEngine()
    frames = [hand(**POINT)] * 6 + [hand(**PINCH)] * 3 + [hand(cx=0.62, **PINCH)] + [hand(**PINCH)] * 3 + [hand(**POINT)] * 6
    evs, _ = run(e, frames)
    assert "drag_start" not in kinds(evs) and kinds(evs).count("click") == 1


def test_real_second_live_check_tap_tap_double_clicks_and_target_clicks():
    """Second live finger check: the double-click step had quick tap-taps (closed ~0.13 s, open one frame). With the
    user's saved release threshold of 0.38 and the 3-frame release, none of them registered."""
    per = replay_with_pointer("air_cursor_real_finger_live2_20261115.json", steer="finger")
    assert per["double"]["done"]["double click"] >= 2
    for ph in ("target1", "target2", "target3"):
        assert per[ph]["done"]["click"] >= 1, ph                    # every target got a click (live: 2 of 3 had none)
    for ph in ("ready", "still", "move"):
        assert not ({"click", "double click", "drag", "right click"} & set(per[ph]["done"])), ph


def test_saved_release_threshold_from_the_old_slider_is_repaired(monkeypatch):
    from memory import config_manager as cfgm
    store = {"air_cursor": {**ac.DEFAULTS, "pinch_on": 0.23, "pinch_off": 0.38, "sensitivity": 1.2, "version": 3}}
    monkeypatch.setattr(cfgm, "get_pref", lambda n, d=None: store.get(n, d))
    monkeypatch.setattr(cfgm, "save_pref", lambda n, v: store.__setitem__(n, v))
    s = ac.load_settings()
    assert s["pinch_off"] == pytest.approx(0.29) and s["sensitivity"] == 1.2
    store["air_cursor"] = {**store["air_cursor"], "calibrated": True}          # a calibration keeps its own values
    assert ac.load_settings()["pinch_off"] == pytest.approx(0.38)


def test_default_release_threshold_survives_cleaning_and_bad_version_5_saves_are_repaired(monkeypatch):
    # 0.23 + 0.06 == 0.29000000000000004: clean() used to treat the default 0.29 as too close and save 0.38 instead.
    assert ac.clean(dict(ac.DEFAULTS))["pinch_off"] == pytest.approx(0.29)
    from memory import config_manager as cfgm
    store = {"air_cursor": {**ac.DEFAULTS, "pinch_off": 0.38, "version": 5}}
    monkeypatch.setattr(cfgm, "get_pref", lambda n, d=None: store.get(n, d))
    monkeypatch.setattr(cfgm, "save_pref", lambda n, v: store.__setitem__(n, v))
    assert ac.load_settings()["pinch_off"] == pytest.approx(0.29)
    assert ac.save_settings({"sensitivity": 1.1})["pinch_off"] == pytest.approx(0.29)
    assert store["air_cursor"]["pinch_off"] == pytest.approx(0.29) and store["air_cursor"]["version"] == ac.SETTINGS_VERSION


def test_easy_mode_is_opt_in_and_the_old_default_is_switched_off(monkeypatch):
    # Live camera test of 4 Dec 2026: easy mode moved the pointer 0 px in 20 s; the original mode moved it.
    assert ac.DEFAULTS["easy"] is False
    from memory import config_manager as cfgm
    store = {"air_cursor": {**ac.DEFAULTS, "easy": True, "version": 6}}           # saved while easy was the default
    monkeypatch.setattr(cfgm, "get_pref", lambda n, d=None: store.get(n, d))
    monkeypatch.setattr(cfgm, "save_pref", lambda n, v: store.__setitem__(n, v))
    assert ac.load_settings()["easy"] is False
    ac.save_settings({"easy": True})                                               # the user ticks it: that sticks
    assert ac.load_settings()["easy"] is True


def test_pinch_slider_keeps_the_release_just_above_the_pinch(qapp, monkeypatch):
    from core import air_cursor_ui as acu
    svc, cam, _t = make_service([hand(**POINT)] * 300, monkeypatch)
    page = acu.AirCursorPage(svc)
    page._pinch.setValue(20)
    assert svc.settings["pinch_on"] == pytest.approx(0.20) and svc.settings["pinch_off"] == pytest.approx(0.26)
    page.close()


def test_real_third_live_check_every_target_gets_its_click_and_thumb_middle_is_a_right_click():
    """Third live finger check: each target step got a thumb+index click. In the double-click step the thumb touched the
    MIDDLE fingertip (3D 0.03-0.10, index 1.0-1.5 away, hand open): that is the right-click gesture, as designed."""
    per = replay_with_pointer("air_cursor_real_finger_live3_20261115.json", steer="finger")
    for ph in ("target1", "target2", "target3"):
        assert per[ph]["done"]["click"] >= 1, ph
    assert per["double"]["done"]["right click"] == 3 and per["double"]["done"]["click"] == 0


def test_real_tap_tap_double_click_check():
    """Double-click-only live check (thumb + index, pointing hand). Taps here were 0.21-0.42 apart in 3D (a 0.40 limit
    dropped first taps) and opened only to 0.29-0.35 in the picture between taps (a 0.33 'clearly open' bar merged
    pairs): 3 double clicks before, now 7 of the ~7 tap pairs; no right clicks or drags."""
    per = replay_with_pointer("air_cursor_real_finger_double_20261115.json", steer="finger")
    done = per["double"]["done"]
    assert done["double click"] >= 6 and done["right click"] == 0 and done["drag"] == 0


def test_one_finger_sweep_reaches_the_whole_screen_width():
    """19 Nov 2026: "I can't control it all over my screen". On the user's own recording, with the user's saved settings
    (sensitivity 1.2, speed 1.07, smoothing 0.73), one left-right sweep moved the pointer only 958 of 1366 px. Per-axis gain
    (a wide, short screen; a narrow, tall finger swing) must now cover the width, and still the full height."""
    import json
    from pathlib import Path
    d = json.loads((Path(__file__).parent / "fixtures" / FINGER_REC).read_text())
    e = ge.GestureEngine(ge.GestureConfig(steer="finger"))
    c = cc.CursorController(cc.CursorConfig(mode="relative", steer="finger", sensitivity=1.2, speed=1.07, smoothing=0.73),
                            preview=True, screen=lambda: (1366, 768), start=(683, 384))
    pos: dict = {}
    for r in d["rows"]:
        h = Hand([tuple(p) for p in r["lm"]], r["side"], r["score"], [tuple(p) for p in r["world"]]) if r["lm"] and r["world"] else None
        c.apply(e.update([h] if h else [], r["t"]), r["t"])
        if c.pos is not None:
            pos.setdefault(r["phase"], []).append(c.pos)
    assert np.ptp(np.array(pos["f_lr"], float)[:, 0]) >= 0.95 * 1366
    assert np.ptp(np.array(pos["f_ud"], float)[:, 1]) >= 0.95 * 768


# ── window mode: the V-like shape (thumb on ring / little fingertip) held still 2 s (4 Dec 2026) ─────────────────────
WIN = dict(ext=("index", "middle", "ring", "pinky"), thumb="pinch_pinky")
OPEN = dict(ext=("index", "middle", "ring", "pinky"), thumb="out")


def window_frames(dx=0.0, dy=0.0, hold=70, steps=8, stay=12, after=6, s=0.18):
    """Touch and hold still (`hold` frames at 30 fps), move the palm dx / dy hand sizes over `steps` frames, stay there
    `stay` frames, let go."""
    fr = [hand(**OPEN)] * 4 + [hand(**WIN)] * hold
    end = dict(cx=0.5 + dx * s / A, cy=0.75 + dy * s)
    for i in range(1, steps + 1):
        fr.append(hand(cx=0.5 + dx * s / A * i / steps, cy=0.75 + dy * s * i / steps, **WIN))
    return fr + [hand(**end, **WIN)] * stay + [hand(**end, **OPEN)] * after


@pytest.mark.parametrize("dy,want", [(-0.6, "maximize"), (0.6, "minimize")])
def test_window_mode_up_maximizes_and_down_minimizes(dy, want):
    assert kinds(run(ge.GestureEngine(), window_frames(dy=dy))[0]) == ["window_mode", want]


def test_window_mode_left_and_right_step_through_windows_and_letting_go_switches():
    assert kinds(run(ge.GestureEngine(), window_frames(dx=0.8))[0]) == ["window_mode", "switch_step", "switch_step", "switch_end"]
    evs, _ = run(ge.GestureEngine(), window_frames(dx=-0.4))
    assert [e.amount for f in evs for e in f if e.kind == "switch_step"] == [-1]


def test_a_short_hold_no_movement_or_a_hand_dropping_while_letting_go_does_nothing():
    assert kinds(run(ge.GestureEngine(), window_frames(hold=45, steps=0, stay=0))[0]) == []          # 1.5 s: never opens
    assert kinds(run(ge.GestureEngine(), window_frames(steps=0, stay=0))[0]) == ["window_mode", "window_cancel"]
    # Live test of 4 Dec: the hand fell as the fingers parted and the menu minimized a window. A pick must be held.
    assert kinds(run(ge.GestureEngine(), window_frames(dy=0.6, steps=3, stay=0))[0]) == ["window_mode", "window_cancel"]


def test_losing_the_hand_while_switching_cancels_and_never_leaves_alt_down():
    fr = window_frames(dx=0.5, after=0) + [None] * 15
    assert kinds(run(ge.GestureEngine(), fr)[0])[-3:] == ["switch_step", "switch_cancel", "lost"]


def test_the_window_menu_never_clicks_moves_or_scrolls():
    evs, _ = run(ge.GestureEngine(), window_frames(dy=-0.6))
    opened = next(i for i, f in enumerate(evs) if any(e.kind == "window_mode" for e in f))
    menu = evs[opened:len(evs) - 5]                      # up to and including the frame it lets go (then the hand is free)
    assert not [e for f in menu for e in f if e.kind in ("move", "click", "right_click", "drag_start", "scroll")]

def test_controller_holds_alt_only_while_switching_and_always_lets_go():
    c = cc.CursorController(preview=True, screen=lambda: (1920, 1080), start=(960, 540))
    E = ge.Event
    assert c.apply([E("switch_step", amount=1), E("switch_step", amount=1)], 0.0) == ["next window", "next window"]
    assert c.apply([E("switch_end")], 0.1) == ["switched"]
    assert c.actions == [("switch", 1), ("switch", 1), ("switch_end",)] and not c._alt
    c.apply([E("switch_step", amount=-1)], 0.2)
    c.close()                                                            # Air Cursor stopped mid-switch
    assert c.actions[-1] == ("alt_up",) and not c._alt


def test_no_recording_of_the_users_hand_ever_opens_window_mode():
    """About 20,000 real frames of pointing, clicking, dragging, scrolling and resting: window mode must never open."""
    import json
    from pathlib import Path
    for fp in sorted((Path(__file__).parent / "fixtures").glob("air_cursor_real_*.json")):
        d = json.loads(fp.read_text())
        for steer in ("finger", "hand"):
            e = ge.GestureEngine(ge.GestureConfig(steer=steer))
            for r in d["rows"]:
                h = Hand([tuple(p) for p in r["lm"]], r["side"], r["score"], [tuple(p) for p in r["world"]]) if r["lm"] and r["world"] else None
                evs = e.update([h] if h else [], r["t"])
                assert not [x for x in evs if x.kind.startswith(("window", "switch")) or x.kind in ("maximize", "minimize")], (fp.name, r["phase"])

def test_window_mode_never_resizes_the_lock_screen_desktop_or_a_window_without_that_button(monkeypatch):
    # Found on 4 Dec 2026: with the PC locked, the window in front was the lock screen (Windows.UI.Core.CoreWindow).
    import win32con, win32gui
    from core import inputs
    shown = []
    monkeypatch.setattr(win32gui, "ShowWindow", lambda h, cmd: shown.append((h, cmd)))
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: 42)
    monkeypatch.setattr(win32gui, "GetWindowPlacement", lambda h: (0, win32con.SW_SHOWNORMAL, 0, 0, 0))
    for cls in ("Windows.UI.Core.CoreWindow", "Progman", "Shell_TrayWnd", "MultitaskingViewFrame"):
        monkeypatch.setattr(win32gui, "GetClassName", lambda h, c=cls: c)
        monkeypatch.setattr(win32gui, "GetWindowLong", lambda h, i: win32con.WS_MINIMIZEBOX | win32con.WS_MAXIMIZEBOX)
        assert inputs.minimize_foreground() is False and inputs.toggle_maximize_foreground() == "", cls
    monkeypatch.setattr(win32gui, "GetClassName", lambda h: "Notepad")
    monkeypatch.setattr(win32gui, "GetWindowLong", lambda h, i: 0)                  # a fixed-size dialog: no buttons
    assert inputs.minimize_foreground() is False and inputs.toggle_maximize_foreground() == ""
    assert shown == []
    monkeypatch.setattr(win32gui, "GetWindowLong", lambda h, i: win32con.WS_MINIMIZEBOX | win32con.WS_MAXIMIZEBOX)
    assert inputs.toggle_maximize_foreground() == "maximize" and inputs.minimize_foreground() is True
    assert shown == [(42, win32con.SW_MAXIMIZE), (42, win32con.SW_MINIMIZE)]
    def gone(h):
        raise win32gui.error(1400, "GetClassName", "Invalid window handle.")
    monkeypatch.setattr(win32gui, "GetClassName", gone)                             # window closed meanwhile
    assert inputs.minimize_foreground() is False