"""
actions/manage_schedule.py — see, pause and cancel everything JARVIS does on its own.

Nothing here creates background work. It only lists and controls what the user already asked for: reminders in Windows Task
Scheduler, monitored topics, and the occasional spoken check-in.
"""
from __future__ import annotations

import csv
import io
import subprocess
import time
from pathlib import Path

_CNW = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}
PREFIX = "JARVISReminder_"


def _reminder_dir() -> Path:
    return Path.home() / ".jarvis" / "reminders"


def _reminders() -> list[dict]:
    """Every pending reminder. Each one has its own small script in the reminders folder (it deletes itself after
    firing), so only those tasks are asked about. Listing all of Task Scheduler instead took about 7 seconds."""
    rows = []
    folder = _reminder_dir()
    for script in sorted(folder.glob(PREFIX + "*.py")) if folder.exists() else []:
        name = script.stem
        r = subprocess.run(["schtasks", "/Query", "/TN", name, "/FO", "CSV", "/V"], capture_output=True, text=True, errors="replace", timeout=15, **_CNW)
        if r.returncode != 0:
            continue                                   # the task is gone (fired, or removed by hand)
        row = next(csv.DictReader(io.StringIO(r.stdout)), None) or {}
        rows.append({"name": name, "next": row.get("Next Run Time", ""), "status": row.get("Scheduled Task State") or row.get("Status", "")})
    return rows


def _match(rows: list[dict], which: str) -> list[dict]:
    q = which.strip().lower()
    return [r for r in rows if q and (q in r["name"].lower() or q in r["next"].lower())]


def _one(which: str):
    rows = _reminders()
    if which.strip().lower() in ("", "latest", "last") and len(rows) == 1:
        return rows[0], ""
    hits = _match(rows, which)
    if len(hits) == 1:
        return hits[0], ""
    if not hits:
        return None, f"No reminder matches '{which}'."
    return None, f"Several reminders match '{which}'. [ASK_USER] Which one: " + "; ".join(r["next"] for r in hits[:5])


def _schtasks(*args) -> tuple[bool, str]:
    r = subprocess.run(["schtasks", *args], capture_output=True, text=True, errors="replace", timeout=25, **_CNW)
    return r.returncode == 0, (r.stderr or r.stdout).strip()[:160]


def manage_schedule(parameters: dict = None, response=None, player=None, session_memory=None) -> str:
    p = parameters or {}
    action = str(p.get("action") or "list").lower().strip()
    kind = str(p.get("kind") or "").lower().strip()
    which = str(p.get("which") or "").strip()
    from actions import background_monitor as bm
    from memory.config_manager import get_pref, save_pref

    if action == "list":
        lines = []
        try:
            rem = _reminders()
            lines.append("Reminders: " + ("; ".join(f"{r['next']} ({r['status']})" for r in rem) if rem else "none"))
        except Exception as e:
            lines.append(f"Reminders: could not read Task Scheduler ({e})")
        mons = bm.monitor_rows()
        lines.append("Monitored topics: " + (", ".join(f"{m['topic']}{' (paused)' if m['paused'] else ''}" for m in mons) if mons else "none"))
        until = float(get_pref("proactive_paused_until", 0) or 0)
        state = "off" if not get_pref("proactive_enabled", True) else (f"paused until {time.strftime('%H:%M', time.localtime(until))}" if until > time.time() else "on")
        lines.append(f"Spoken check-ins: {state}")
        return "\n".join(lines)

    if kind in ("checkins", "check_ins", "proactive"):
        if action == "pause":
            mins = int(p.get("minutes") or 0)
            if mins > 0:
                save_pref("proactive_paused_until", time.time() + mins * 60)
                return f"Spoken check-ins paused for {mins} minutes."
            save_pref("proactive_enabled", False)
            return "Spoken check-ins are off until you turn them back on."
        if action == "resume":
            save_pref("proactive_enabled", True)
            save_pref("proactive_paused_until", 0)
            return "Spoken check-ins are back on."
        return "For check-ins I can pause or resume."

    if kind in ("monitor", "topic"):
        if action == "pause":
            return bm.set_monitor_paused(which, True)
        if action == "resume":
            return bm.set_monitor_paused(which, False)
        if action == "cancel":
            return bm.remove_monitor(which)
        return "For monitored topics I can pause, resume or cancel."

    # reminders
    if action not in ("pause", "resume", "cancel"):
        return f"Unknown action '{action}'. Use list, pause, resume or cancel."
    try:
        row, problem = _one(which)
    except Exception as e:
        return f"Could not read Task Scheduler: {e}"
    if row is None:
        return problem
    if action == "cancel":
        ok, err = _schtasks("/Delete", "/TN", row["name"], "/F")
        if not ok:
            return f"Could not cancel the reminder: {err}"
        (_reminder_dir() / f"{row['name']}.py").unlink(missing_ok=True)
        return f"Cancelled the reminder for {row['next']}."
    ok, err = _schtasks("/Change", "/TN", row["name"], "/DISABLE" if action == "pause" else "/ENABLE")
    return f"{'Paused' if action == 'pause' else 'Resumed'} the reminder for {row['next']}." if ok else f"Could not change the reminder: {err}"


TOOL = {
    "name": "manage_schedule",
    "description": "Lists, pauses, resumes or cancels what JARVIS does on its own: reminders, monitored topics and spoken check-ins. It never creates new background work.",
    "parameters": {"type": "OBJECT", "properties": {
        "action": {"type": "STRING", "description": "list (default) | pause | resume | cancel"},
        "kind": {"type": "STRING", "description": "reminder (default) | monitor | checkins"},
        "which": {"type": "STRING", "description": "The reminder's date or time, or the monitored topic"},
        "minutes": {"type": "INTEGER", "description": "checkins: how long to pause. Leave out to turn them off."},
    }, "required": []},
    "handler": manage_schedule,
}
