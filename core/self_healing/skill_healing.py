"""
core/self_healing/skill_healing.py — a learned skill whose control was renamed or moved.

When a skill step's control cannot be found by its taught name, and the Self-Healing Agent is on:
    1. look at the controls the app shows NOW (UI Automation), never at an old screen position;
    2. keep only controls of the same role whose name is clearly similar to the taught one;
    3. exactly one clear winner -> use it for this run (supervised mode asks first); none or several -> stop, do not guess;
    4. an irreversible step (send, delete ...) is never redirected to another control — it stops and asks;
    5. after a successful, verified run the change is offered as a NEW DRAFT version of the skill. The approved skill is
       not touched; approving the draft saves it as the next version, and every earlier version stays restorable.
"""
from __future__ import annotations

import difflib
import re
from typing import Optional

from core.permissions import CONSEQUENTIAL

MIN_SCORE = 0.6
MIN_MARGIN = 0.15


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).strip()


def similarity(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    r = difflib.SequenceMatcher(None, a, b).ratio()
    wa, wb = set(a.split()), set(b.split())
    if wa and wb:
        r = max(r, len(wa & wb) / len(wa | wb))
    return r


def _center(c) -> tuple[int, int]:
    if hasattr(c, "center"):
        return tuple(c.center)
    return int(getattr(c, "x", 0)), int(getattr(c, "y", 0))


def reacquire(controls: list, target, irreversible: bool) -> tuple[Optional[tuple[int, int, str]], str]:
    """-> ((x, y, new name), why) or (None, why it stopped)."""
    if irreversible:
        return None, "this step cannot be undone, so I will not aim it at a different control"
    want = target.name or target.text
    if not want or "{" in want:
        return None, "the taught control is a value from the request, so there is nothing safe to substitute"
    cands = []
    for c in controls or []:
        name = getattr(c, "name", "") or getattr(c, "text", "")
        role = getattr(c, "role", "")
        if not name or (target.role and role and role != target.role):
            continue
        if CONSEQUENTIAL.search(name) and not CONSEQUENTIAL.search(want):
            continue                                            # never swap a harmless button for a Send / Delete one
        cands.append((similarity(want, name), name, c))
    cands.sort(key=lambda x: -x[0])
    if not cands or cands[0][0] < MIN_SCORE:
        return None, f"no control like '{want}' is there any more"
    if len(cands) > 1 and cands[0][0] - cands[1][0] < MIN_MARGIN:
        return None, f"both '{cands[0][1]}' and '{cands[1][1]}' could be '{want}', so I did not guess"
    score, name, c = cands[0]
    x, y = _center(c)
    return (x, y, name), f"'{want}' is now called '{name}' (similarity {score:.0%})"


def propose_update(store, skill, healed: list[tuple[int, str, str]]) -> Optional[str]:
    """Save a DRAFT copy of the skill with the renamed controls. Returns a sentence for the user, or None."""
    from core.skills.schema import Skill
    if not healed:
        return None
    d = Skill.from_dict(skill.to_dict())
    changed = []
    for sid, old, new in healed:
        st = d.step(sid)
        if st is None or st.target is None:
            continue
        if st.target.name == old:
            st.target.name = new
        elif st.target.text == old:
            st.target.text = new
        else:
            continue
        st.description = re.sub(re.escape(old), new, st.description) if old in st.description else st.description
        changed.append(f"step {sid}: '{old}' → '{new}'")
    if not changed:
        return None
    d.status = "draft"
    d.notes = list(d.notes) + ["Proposed by Self-Healing after a verified run: " + "; ".join(changed)]
    store.save_draft(d)
    return ("The app had changed, so I found the control by its new name: " + "; ".join(changed) +
            ". I saved this as a proposed update; say 'approve the skill' to keep it (the current version stays restorable).")
