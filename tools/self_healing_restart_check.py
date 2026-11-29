"""
tools/self_healing_restart_check.py — restart safety, across two REAL Python processes (no JARVIS window or voice).

    python tools/self_healing_restart_check.py

Phase "before" (process 1) leaves behind, in a temp folder, what a crash would: a task checkpoint where a read step is
done, a WhatsApp send was RUNNING (outcome unknown), and a confirmation was WAITING; plus a recovery-memory record, an
incident and an uncertain send in the ledger. Phase "after" (process 2, a fresh interpreter = a restart) resumes the
task with a runner that counts every call, and checks what survived. Nothing is sent: the runner is a counter.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def before(work: Path) -> None:
    from core.self_healing.records import ExecutionLedger, IncidentLog, RecoveryMemory
    tasks = work / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    steps = [
        {"step_id": 1, "description": "look up the time", "tool_name": "system_status", "parameters": {}, "depends_on": []},
        {"step_id": 2, "description": "send the note", "tool_name": "send_message",
         "parameters": {"receiver": "Test Contact", "message_text": "synthetic", "platform": "WhatsApp"}, "depends_on": [1]},
        {"step_id": 3, "description": "post the issue", "tool_name": "github_create_issue", "parameters": {"repo": "o/r", "title": "t"},
         "depends_on": []},
    ]
    (tasks / "crash1.json").write_text(json.dumps({"id": "crash1", "goal": "restart test", "started": 0, "updated": 0,
        "state": {"1": "done", "2": "running", "3": "waiting"}, "variables": {}, "steps": steps,
        "results": {"1": {"output": "CPU 5%", "status": "success", "error": ""}}}), encoding="utf-8")
    RecoveryMemory(work / "recovery_memory.json").record("notepad", "open_app", "POSTCONDITION_FAILED", "wait_for_window", True)
    IncidentLog(work / "recovery.jsonl").write({"tool": "open_app", "code": "POSTCONDITION_FAILED", "final": "RECOVERED", "ms": 900})
    led = ExecutionLedger(path=work / "ledger.json")
    a = led.begin("send_message", 3, "fp1", {"receiver": "x"})
    led.set(a, "RESULT_UNCERTAIN")
    print(json.dumps({"phase": "before", "ledger_entries": len(led.recent())}))


def after(work: Path) -> None:
    from core import task_engine as te
    from core.self_healing import policies
    from core.self_healing.records import ExecutionLedger, IncidentLog, RecoveryMemory
    from core.self_healing.recovery_manager import RecoveryManager
    calls: list[str] = []

    def runner(tool, params):
        calls.append(tool)
        if tool == "github_create_issue":
            return "[CONFIRMATION_PENDING] I have put a confirmation on screen for: post the issue. Say ONE short sentence."
        return "Done."
    out = te.TaskExecutionEngine().resume("crash1", runner)
    m = RecoveryManager(memory=RecoveryMemory(work / "recovery_memory.json"), log=IncidentLog(work / "recovery.jsonl"),
                        ledger=ExecutionLedger(path=work / "ledger.json"), settings_fn=lambda: {**policies.DEFAULTS, "mode": "safe"})
    b = policies.Budget.from_settings(m._settings())
    res = {"phase": "after", "calls": calls, "status": out.get("status"), "completed": out.get("completed"),
           "send_repeated": "send_message" in calls, "read_step_repeated": "system_status" in calls,
           "confirmation_asked_again_not_executed": calls.count("github_create_issue") == 1 and out.get("status") == "CONFIRMATION_PENDING",
           "recovery_memory_kept": bool(m.memory.ranking("notepad", "open_app", "POSTCONDITION_FAILED")),
           "incident_log_kept": len(m.log.recent()) == 1, "uncertain_send_still_held": m.ledger.blocking("send_message", "fp1") is not None,
           "stop_flag_reset": not m.cancel.is_set(), "fresh_budget": (b.retries, b.actions) == (0, 0)}
    print(json.dumps(res))


if __name__ == "__main__":
    if len(sys.argv) == 3:
        sys.path.insert(0, str(ROOT))
        os.environ["JARVIS_TASK_DIR"] = str(Path(sys.argv[2]) / "tasks")
        (before if sys.argv[1] == "before" else after)(Path(sys.argv[2]))
        raise SystemExit(0)
    work = Path(tempfile.mkdtemp(prefix="selfheal_restart_"))
    env = {**os.environ, "JARVIS_AUDIT_LOG": str(work / "audit.jsonl")}
    for phase in ("before", "after"):
        r = subprocess.run([sys.executable, __file__, phase, str(work)], capture_output=True, text=True, env=env, cwd=str(ROOT))
        print(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-800:])
