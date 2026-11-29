"""
core/self_healing/policies.py — the settings, the risk policy and the retry policy.

Settings ("self_healing" in config/api_keys.json, changed in Settings → Self-Healing):
    mode            off | safe | supervised     (default off: the feature ships disabled until you switch it on)
    max_retries     automatic retries of one safe, repeatable action             (default 2)
    max_actions     corrective actions per task step, all kinds together         (default 3)
    step_deadline   seconds one step may spend recovering                        (default 45)
    llm_diagnosis   may an AI model suggest a strategy for an unfamiliar failure  (default false)

Risk (from core/permissions.py, never from what a model says):
    Level 1  reads, looks, opens          retried automatically within the budget
    Level 2  reversible changes            corrected only when the first attempt certainly did NOT happen
    Level 3  sends, deletes, publishes     never retried or repeated by recovery; an uncertain outcome stops and asks
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from core.self_healing.failure_classifier import Code, Failure

DEFAULTS = {"mode": "off", "max_retries": 2, "max_alternatives": 1, "max_actions": 3, "step_deadline": 45.0,
            "llm_diagnosis": False}
MODES = ("off", "safe", "supervised")


def settings() -> dict:
    try:
        from memory.config_manager import get_pref
        s = get_pref("self_healing", {}) or {}
    except Exception:
        s = {}
    out = dict(DEFAULTS)
    out.update({k: v for k, v in s.items() if k in DEFAULTS})
    if out["mode"] not in MODES:
        out["mode"] = "off"
    out["max_retries"] = max(0, min(5, int(out["max_retries"])))
    out["max_actions"] = max(0, min(6, int(out["max_actions"])))
    out["step_deadline"] = max(5.0, min(300.0, float(out["step_deadline"])))
    return out


def save_settings(**changes) -> dict:
    from memory.config_manager import save_pref
    s = {**settings(), **{k: v for k, v in changes.items() if k in DEFAULTS}}
    save_pref("self_healing", s)
    return settings()


def reset_settings() -> dict:
    from memory.config_manager import save_pref
    save_pref("self_healing", dict(DEFAULTS))
    return settings()


# ── risk ──────────────────────────────────────────────────────────────────────────────────────────────────────
NEVER_AUTOMATIC = {Code.AUTHENTICATION_REQUIRED, Code.SESSION_EXPIRED, Code.CAPTCHA_REQUIRED, Code.PERMISSION_DENIED,
                   Code.USER_CANCELLED, Code.INVALID_TOOL_ARGUMENTS, Code.WRONG_RECIPIENT, Code.AMBIGUOUS_TARGET,
                   Code.DUPLICATE_BLOCKED, Code.MODAL_DIALOG, Code.APP_NOT_FOUND}


def level_of(tool: str, args: dict) -> int:
    from core import permissions
    return int(permissions.classify(tool, args)[0])


FILE_MUTATORS = {"move_file", "rename_file", "copy_file", "create_folder", "file_controller", "file_processor", "desktop_control"}


def may_repeat(tool: str, args: dict, failure: Failure) -> tuple[bool, str]:
    """May the ORIGINAL action be run again?"""
    lvl = level_of(tool, args)
    if tool in FILE_MUTATORS and lvl >= 2:
        return False, "file changes are never repeated automatically (nothing is overwritten or deleted by recovery)"
    if failure.code in NEVER_AUTOMATIC:
        return False, f"{failure.code.value} needs you, not a retry"
    if lvl >= 3:
        return False, "it may send, delete or publish something; recovery never repeats such actions"
    if failure.uncertain:
        return False, "the first attempt may already have happened"
    if lvl == 2 and failure.code not in (Code.APP_NOT_READY, Code.WINDOW_NOT_FOUND, Code.WRONG_ACTIVE_WINDOW,
                                         Code.ELEMENT_NOT_FOUND, Code.ELEMENT_STALE, Code.NETWORK_ERROR, Code.PROVIDER_UNAVAILABLE,
                                         Code.RATE_LIMITED, Code.NAVIGATION_TIMEOUT, Code.POSTCONDITION_FAILED):
        return False, "a change was asked for and it is not clear that repeating it is harmless"
    return True, ""


# ── budget ────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Budget:
    max_retries: int = 2
    max_alternatives: int = 1
    max_actions: int = 3
    deadline: float = 45.0
    started: float = field(default_factory=time.monotonic)
    retries: int = 0
    alternatives: int = 0
    actions: int = 0
    seen_states: list = field(default_factory=list)

    @classmethod
    def from_settings(cls, s: dict | None = None) -> "Budget":
        s = s or settings()
        return cls(int(s["max_retries"]), int(s["max_alternatives"]), int(s["max_actions"]), float(s["step_deadline"]))

    def left(self) -> float:
        return self.deadline - (time.monotonic() - self.started)

    def can(self, kind: str) -> tuple[bool, str]:
        if self.left() <= 0:
            return False, "the recovery time for this step ran out"
        if self.actions >= self.max_actions:
            return False, f"{self.max_actions} corrective actions were already tried"
        if kind == "retry" and self.retries >= self.max_retries:
            return False, f"it was already retried {self.retries} times"
        if kind == "alternative" and self.alternatives >= self.max_alternatives:
            return False, "the alternative plan was already used"
        return True, ""

    def spend(self, kind: str) -> None:
        self.actions += 1
        if kind == "retry":
            self.retries += 1
        elif kind == "alternative":
            self.alternatives += 1

    def same_state_again(self, state_key: str) -> bool:
        """The same failure in the same desktop state twice: repeating it again will not help."""
        repeated = state_key in self.seen_states
        self.seen_states.append(state_key)
        return repeated

    def backoff(self) -> float:
        return min(4.0, 0.5 * (2 ** max(0, self.retries)))          # 0.5 s, 1 s, 2 s, 4 s


class CircuitBreaker:
    """A tool that failed N times in a row is not retried automatically for a while."""

    def __init__(self, threshold: int = 4, cool: float = 120.0):
        self.threshold, self.cool = threshold, cool
        self._fails: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def open(self, tool: str) -> bool:
        return time.monotonic() < self._open_until.get(tool, 0.0)

    def record(self, tool: str, ok: bool) -> None:
        if ok:
            self._fails.pop(tool, None)
            return
        n = self._fails.get(tool, 0) + 1
        self._fails[tool] = n
        if n >= self.threshold:
            self._open_until[tool] = time.monotonic() + self.cool
            self._fails[tool] = 0


BREAKER = CircuitBreaker()
