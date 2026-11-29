"""
core/self_healing — the Self-Healing Agent: detect a failed or unverified action, decide whether a safe correction exists,
apply it within a strict budget, verify the result, and otherwise stop and say why.

It is optional. With mode "off" (the default until you switch it on in Settings → Self-Healing) every call goes exactly
the way it did before. It never runs a consequential action (send, delete, publish) a second time, never clicks a
remembered screen position, never clicks unknown dialogs, and never executes anything a model writes.

    failure_classifier.py   failure codes + "confirmed failure" vs "uncertain outcome"
    policies.py             settings, risk policy, retry budget, circuit breaker
    observe.py              state observer (cheap window/dialog reads) and action verifier (postconditions)
    records.py              execution ledger (duplicate prevention), recovery memory (validated strategies), incident log
    recovery_manager.py     the planner and executor
    skill_healing.py        a learned skill whose control moved: find it again safely and PROPOSE the skill update
    ui.py                   Settings → Self-Healing
"""
from __future__ import annotations


def active() -> bool:
    try:
        from core.self_healing.recovery_manager import manager
        return manager().active()
    except Exception:
        return False


def stop_now() -> None:
    """Voice interruption / Stop: no further corrective actions for what is running now."""
    try:
        from core.self_healing.recovery_manager import manager
        manager().stop_now()
    except Exception:
        pass
