"""
tools/air_cursor_reach.py — how much of the screen can the user reach with Air Cursor? Measured on the user's own
recorded finger sessions (tests/fixtures/air_cursor_real_finger*.json: landmark numbers only), replayed through the real
gesture engine and cursor controller, with the user's saved settings.

    python tools/air_cursor_reach.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from core import cursor_controller as cc          # noqa: E402
from core import gesture_engine as ge             # noqa: E402
from core.hand_tracker import Hand                # noqa: E402

FIX = sorted((ROOT / "tests" / "fixtures").glob("air_cursor_real_finger*.json"))
W, H = 1366, 768


def replay(path: Path, **cfg) -> dict:
    d = json.loads(path.read_text())
    e = ge.GestureEngine(ge.GestureConfig(steer="finger"))
    c = cc.CursorController(cc.CursorConfig(mode="relative", steer="finger", **cfg), preview=True,
                            screen=lambda: (W, H), start=(W // 2, H // 2))
    pos, anchors = [], []
    for r in d["rows"]:
        h = Hand([tuple(p) for p in r["lm"]], r["side"], r["score"], [tuple(p) for p in r["world"]]) if r["lm"] and r["world"] else None
        evs = e.update([h] if h else [], r["t"])
        c.apply(evs, r["t"])
        if h is not None and e.info.get("anchor") is not None:
            anchors.append(e.info["anchor"])
        if c.pos is not None:
            pos.append(c.pos)
    p = np.array(pos, float) if pos else np.zeros((1, 2))
    cells = {(int(x * 8 // W), int(y * 5 // H)) for x, y in p}
    return {"x_range": float(np.ptp(p[:, 0])), "y_range": float(np.ptp(p[:, 1])), "cells": len(cells),
            "left": float(p[:, 0].min()), "right": float(p[:, 0].max()), "top": float(p[:, 1].min()), "bottom": float(p[:, 1].max())}


def report(label: str, **cfg) -> dict:
    rows = {f.name.replace("air_cursor_real_", "").replace(".json", ""): replay(f, **cfg) for f in FIX}
    print(f"\n{label}")
    for n, r in rows.items():
        print(f"  {n:22s} x {r['x_range']:6.0f}/{W}  y {r['y_range']:5.0f}/{H}  screen cells reached {r['cells']:2d}/40  "
              f"(x {r['left']:.0f}..{r['right']:.0f}, y {r['top']:.0f}..{r['bottom']:.0f})")
    return rows


if __name__ == "__main__":
    report("current settings (sensitivity 1.2, speed 1.07, smoothing 0.73)", sensitivity=1.2, speed=1.07, smoothing=0.73)
