"""Easy-mode acceptance uses recorded intentions only. No system mouse events."""

import importlib.util
from pathlib import Path
import pytest
from core.gesture_engine import GestureEngine, GestureConfig
from core.cursor_controller import CursorConfig, CursorController

spec = importlib.util.spec_from_file_location(
    "cursor_test_poses", Path(__file__).with_name("test_air_cursor.py")
)
poses = importlib.util.module_from_spec(spec)
spec.loader.exec_module(poses)


@pytest.mark.parametrize("size", [0.075, 0.16, 0.3])
def test_deliberate_click_scroll_reposition_and_loss(size):
    eng = GestureEngine(GestureConfig(easy=True))

    def h(p, y=0.7):
        return poses.hand(cy=y, s=size, **p)

    frames = [h(poses.POINT)] * 10 + [h(poses.PINCH)] * 60 + [h(poses.POINT)] * 10
    frames += [h(poses.PALM)] * 15 + [h(poses.V)] * 12 + [h(poses.V, 0.56)] * 5
    frames += (
        [h(poses.PALM, 0.82)] * 12
        + [None] * 8
        + [h(poses.PINCH)] * 8
        + [h(poses.POINT)] * 9
    )
    events, _ = poses.run(eng, frames)
    kinds = [e.kind for group in events for e in group]
    assert kinds.count("click") == 1 and not {
        "right_click",
        "drag_start",
        "double_click",
    }.intersection(kinds)
    assert any(e.kind == "scroll" and e.amount > 0 for group in events for e in group)
    assert not any(e.kind == "scroll" for group in events[112:] for e in group)
    assert not any(
        e.kind in {"move", "click", "scroll"} for group in events[80:95] for e in group
    )


@pytest.mark.parametrize("geometry", [(1920, 1080), (3840, 2160), (1366, 768)])
@pytest.mark.parametrize("gain", [0.5, 1.0, 2.0])
def test_calibrated_edges_survive_sensitivity(geometry, gain):
    ctrl = CursorController(
        CursorConfig(mode="absolute", sensitivity=gain),
        preview=True,
        screen=lambda: geometry,
    )
    try:
        x0, y0, x1, y1 = ctrl.cfg.region
        for t, (x, y, right, bottom) in enumerate(
            [
                (x0, y0, False, False),
                (x1, y0, True, False),
                (x1, y1, True, True),
                (x0, y1, False, True),
            ]
        ):
            for n in range(100):
                pos = ctrl.map(x, y, t * 4 + n / 30)
            assert abs(pos[0] - (geometry[0] - 1 if right else 0)) <= 3
            assert abs(pos[1] - (geometry[1] - 1 if bottom else 0)) <= 3
    finally:
        ctrl.close()


def test_negative_monitor_origin(monkeypatch):
    from core import cursor_controller

    monkeypatch.setattr(
        cursor_controller, "monitors", lambda: {"left": (-1920, -160, 0, 920)}
    )
    ctrl = CursorController(CursorConfig(mode="absolute", monitor="left"), preview=True)
    try:
        x0, y0, x1, y1 = ctrl.cfg.region
        assert ctrl.map(x0, y0, 1) == (-1918, -158)
        for n in range(120):
            last = ctrl.map(x1, y1, 2 + n / 30)
        assert last == (-3, 917)
    finally:
        ctrl.close()
