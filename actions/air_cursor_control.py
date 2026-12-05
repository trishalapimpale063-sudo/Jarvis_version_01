"""
actions/air_cursor_control.py — the `air_cursor` tool: start, stop, pause, resume, calibrate and tune Air Cursor.

Reached the same way as every other tool: the voice model calls it, or a typed command is routed to it by
core/command_router.py. There is no second speech recogniser.
"""
from __future__ import annotations

from core import air_cursor as ac

_STEPS = {"sensitivity": 0.2, "smoothing": 0.15, "speed": 0.2}
_WORDS_UP = {"up", "more", "higher", "increase", "faster", "+"}
_WORDS_DOWN = {"down", "less", "lower", "decrease", "slower", "-"}


def _describe(st: dict) -> str:
    if not st["running"]:
        return "Air Cursor is off." + (f" Last problem: {st['error']}" if st.get("error") else "")
    parts = ["Air Cursor is running" + (" in preview (the mouse is not moved)" if st["preview"] else "")]
    parts.append("paused" if st["paused"] else ("a hand is detected" if st["hand"] else "no hand in view"))
    parts.append(f"{st['fps']:.0f} frames a second")
    if not st["calibrated"]:
        parts.append("not calibrated yet")
    return ", ".join(parts) + "."


def air_cursor(parameters=None, response=None, player=None, session_memory=None) -> str:
    p = parameters or {}
    action = str(p.get("action") or "status").lower().strip().replace(" ", "_")
    svc = ac.service()
    if action in ("start", "enable", "on", "turn_on"):
        return svc.start(preview=str(p.get("preview", "")).lower() in ("true", "1", "yes"))
    if action in ("stop", "disable", "off", "turn_off"):
        return svc.stop()
    if action == "pause":
        return svc.pause()
    if action in ("resume", "continue", "unpause"):
        return svc.resume()
    if action == "calibrate":
        fn = svc.ui_hooks.get("calibrate")
        if fn is None:
            return "The calibration screen needs the JARVIS window, which is not available right now."
        fn()
        return ("The calibration screen is open. Follow its three steps: point at the top-left target, then the "
                "bottom-right one, then pinch twice.")
    if action == "set":
        setting = str(p.get("setting") or "sensitivity").lower().strip()
        if setting not in _STEPS:
            return f"I can change sensitivity, smoothing or speed, not '{setting}'."
        raw = str(p.get("value", "")).strip().lower()
        cur = float(svc.settings[setting])
        if raw in _WORDS_UP:
            new = cur + _STEPS[setting]
        elif raw in _WORDS_DOWN:
            new = cur - _STEPS[setting]
        else:
            try:
                new = float(raw)
            except ValueError:
                return f"Tell me a number for {setting}, or say higher or lower."
        lo, hi = ac.LIMITS[setting]
        new = round(min(hi, max(lo, new)), 2)
        svc.update_settings(**{setting: new})
        return f"Air Cursor {setting} set to {new:g} (range {lo:g} to {hi:g})."
    return _describe(svc.status())


TOOL = {
    "name": "air_cursor",
    "description": (
        "Air Cursor: the user controls the Windows mouse with hand gestures in front of the webcam (point or open hand "
        "to move, thumb-index pinch to click, two pinches to double-click, pinch and move to drag, thumb-middle pinch to "
        "right-click, V of two fingers raised or lowered to scroll, the V with the thumb on the ring or little fingertip "
        "held completely still 2 s opens window mode: then move up / down / sideways and let go to maximize / minimize / "
        "switch windows). Use for 'enable/start/turn on Air Cursor' (action=start), "
        "'disable/stop Air Cursor' (stop), 'pause/resume Air Cursor', 'calibrate Air Cursor', 'change the cursor "
        "sensitivity / smoothing / speed' (action=set with setting and value: a number or up/down), and 'is Air Cursor "
        "on?' (status). Everything runs on this PC; no camera picture is sent anywhere."),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "start | stop | pause | resume | calibrate | set | status"},
            "setting": {"type": "STRING", "description": "For action=set: sensitivity | smoothing | speed"},
            "value": {"type": "STRING", "description": "For action=set: a number, or up / down"},
            "preview": {"type": "BOOLEAN", "description": "For action=start: true = track and show gestures without moving the mouse"},
        },
        "required": ["action"],
    },
    "handler": air_cursor,
}
