"""
actions/desktop_skill.py — the `desktop_skill` tool: Teach Mode and learned desktop skills.

Discovered by core/action_loader.py like every other action, so the voice model, the typed-chat brain, the task engine
and the command router all reach it through the same doorway (core/tool_runtime.py: permissions, audit).
The work is done by core/skills/engine.py.
"""
from __future__ import annotations

import json
import re


def _values(raw) -> dict:
    """'recipient=Bob; message=see you at 5' or a JSON object -> dict."""
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    text = str(raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:
            pass
    out = {}
    for part in re.split(r"\s*[;\n]\s*|\s*,\s*(?=[a-z_][a-z0-9_]*\s*[=:])", text):
        m = re.match(r"^\s*([a-z_][a-z0-9_]*)\s*[=:]\s*(.*?)\s*$", part, re.I)
        if m:
            out[m.group(1).lower()] = m.group(2).strip(" \"'“”")
    return out


def desktop_skill(parameters=None, player=None, speak=None, **_):
    from core.skills.engine import engine
    p = parameters or {}
    action = str(p.get("action") or "status").lower().strip().replace(" ", "_").replace("-", "_")
    e = engine()
    task = str(p.get("task") or "").strip()
    name = str(p.get("skill") or p.get("name") or "").strip()
    if action in ("discover", "check", "can_you", "find"):
        d = e.discover(task or str(p.get("request") or ""))
        return d.message
    if action in ("teach_start", "start", "teach", "learn", "start_teach_mode"):
        return e.teach_start(task, force=str(p.get("force", "")).lower() in ("true", "1", "yes"))
    if action in ("teach_anyway", "force_teach"):
        return e.teach_start(task, force=True)
    if action in ("teach_stop", "finish", "done", "stop_teach_mode"):
        return e.teach_stop()
    if action in ("teach_cancel", "cancel_teach"):
        return e.teach_cancel()
    if action in ("review", "show_draft", "show", "describe"):
        return e.review(name)
    if action in ("correct", "edit", "change", "fix"):
        change = p.get("change") or task
        return e.correct(change, skill=name)
    if action in ("approve", "save", "accept"):
        return e.approve()
    if action in ("discard", "reject"):
        return e.discard()
    if action in ("list", "skills"):
        return e.list_text()
    if action in ("run", "use", "do", "execute"):
        return e.run(name, _values(p.get("values")), request=str(p.get("request") or task or ""))
    if action in ("stop", "abort", "halt"):
        return e.stop()
    if action in ("delete", "remove", "forget"):
        return e.delete(name)
    if action in ("enable", "disable"):
        return e.set_enabled(name, action == "enable")
    if action in ("rollback", "undo_version"):
        try:
            v = int(p.get("version") or 0)
        except ValueError:
            v = 0
        return e.rollback(name, v)
    st = e.status()
    bits = ["Teach Mode is on" + (f" for: {st['task']}" if st["task"] else "") + f" ({st['events']} things seen)" if st["teaching"] else "Teach Mode is off"]
    if st["running"]:
        bits.append(f"running '{st['running']}'")
    if st["draft"]:
        bits.append(f"draft '{st['draft']}' waits for review")
    bits.append(f"{st['skills']} learned skill(s)")
    return "; ".join(bits) + "."


TOOL = {
    "name": "desktop_skill",
    "description": (
        "Learned desktop skills and Teach Mode (the user shows JARVIS once how to do something in a Windows app; JARVIS "
        "saves it as a reusable skill). FIRST use your other tools whenever one fits; this is for what they cannot do. "
        "action=discover with task: says whether a tool, plugin or learned skill already does it (use before offering to learn). "
        "action=teach_start with task: start watching a demonstration (it refuses tasks JARVIS already knows unless the user "
        "says teach anyway -> action=teach_anyway). action=teach_stop: finish and show the draft for review. "
        "action=correct with change (plain words, e.g. 'rename parameter text to note', 'step 4 sends', 'remove step 3'). "
        "action=approve / discard the draft. action=run with skill (name) and values ('recipient=Bob; message=hi') or "
        "request (the user's own words); a skill with an irreversible step always waits for an on-screen confirmation. "
        "action=stop stops a running skill at once (or finishes Teach Mode). Also list, review, delete, enable, disable, "
        "rollback, status. Everything is stored on this PC; nothing typed in password fields is recorded."),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "discover | teach_start | teach_anyway | teach_stop | teach_cancel | review | "
                                                        "correct | approve | discard | list | run | stop | delete | enable | disable | rollback | status"},
            "task": {"type": "STRING", "description": "What the user wants learned or checked, in their words"},
            "skill": {"type": "STRING", "description": "Name of a learned skill (run, review, delete, correct an approved one)"},
            "values": {"type": "STRING", "description": "Values for the skill, e.g. 'recipient=Bob; message=see you at 5'"},
            "request": {"type": "STRING", "description": "The user's own words, used to fill in the skill's values"},
            "change": {"type": "STRING", "description": "A correction to the draft, in plain words"},
            "version": {"type": "STRING", "description": "For rollback: the version to go back to"},
        },
        "required": ["action"],
    },
    "handler": desktop_skill,
}
