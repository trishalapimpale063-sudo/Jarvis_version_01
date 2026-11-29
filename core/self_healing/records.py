"""
core/self_healing/records.py — what the Self-Healing Agent remembers and reports.

    ExecutionLedger   one record per attempt of an action (task id, step id, attempt id, tool, risk level, a fingerprint of
                      the arguments, execution state, verification state). Its job: a consequential action (Level 3) whose
                      last attempt has an UNKNOWN outcome is not run again automatically. Kept in memory.
    RecoveryMemory    which recovery STRATEGY worked for which (app, tool, failure code), with success/failure counts.
                      Only strategy ids from the fixed list are stored — no window titles, messages, paths or screenshots.
                      A strategy counts as "validated" after 2 verified successes and more successes than failures.
    IncidentLog       logs/recovery.jsonl: one line per recovery incident (codes, strategy, attempts, verification,
                      latency, final status). Failed recoveries are logged too. No argument values.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

STATES = ("PENDING", "PRECONDITION_CHECKED", "RUNNING", "VERIFYING", "SUCCEEDED", "FAILED", "RESULT_UNCERTAIN",
          "RECOVERY_PENDING", "AWAITING_CONFIRMATION", "CANCELLED", "BLOCKED")
UNCERTAIN_HOLD_S = 15 * 60          # an unknown-outcome send is not repeated automatically for this long


def _base() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent.parent


@dataclass
class Attempt:
    attempt_id: str
    task_id: str
    step_id: str
    tool: str
    level: int
    fingerprint: str
    arg_names: list
    state: str = "PENDING"
    verification: str = "unchecked"
    started: float = field(default_factory=time.time)
    ended: float = 0.0


class ExecutionLedger:
    """persist=True: uncertain Level-3 attempts (tool, argument fingerprint, time; no values) survive a restart, so an
    identical request after JARVIS restarts is still held until the user has checked."""

    def __init__(self, keep: int = 500, path: Path | None = None):
        self._lock = threading.Lock()
        self._attempts: list[Attempt] = []
        self._keep = keep
        self.path = Path(path) if path else None
        if self.path is not None:
            try:
                rows = json.loads(self.path.read_text(encoding="utf-8"))
                now = time.time()
                self._attempts = [Attempt(**r) for r in rows if isinstance(r, dict) and now - float(r.get("started", 0)) < UNCERTAIN_HOLD_S]
            except Exception:
                self._attempts = []

    def _persist(self) -> None:
        if self.path is None:
            return
        try:
            keep = [asdict(a) for a in self._attempts if a.level >= 3 and a.state in ("RESULT_UNCERTAIN", "RUNNING", "VERIFYING")
                    and time.time() - a.started < UNCERTAIN_HOLD_S]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(keep), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            pass

    def begin(self, tool: str, level: int, fingerprint: str, args: dict, task_id: str = "", step_id: str = "") -> Attempt:
        a = Attempt(uuid.uuid4().hex[:12], task_id or "-", str(step_id or "-"), tool, int(level), fingerprint, sorted(args or {}))
        with self._lock:
            self._attempts.append(a)
            del self._attempts[:-self._keep]
        return a

    def set(self, a: Attempt, state: str, verification: str | None = None) -> None:
        assert state in STATES
        with self._lock:
            a.state = state
            if verification is not None:
                a.verification = verification
            if state in ("SUCCEEDED", "FAILED", "RESULT_UNCERTAIN", "CANCELLED", "BLOCKED"):
                a.ended = time.time()
            if a.level >= 3:
                self._persist()

    def blocking(self, tool: str, fingerprint: str) -> Optional[Attempt]:
        """An earlier attempt of the same consequential action whose outcome is unknown (or still running)."""
        now = time.time()
        with self._lock:
            for a in reversed(self._attempts):
                if a.tool == tool and a.fingerprint == fingerprint and a.level >= 3:
                    if a.state in ("RESULT_UNCERTAIN", "RUNNING", "VERIFYING") and now - a.started < UNCERTAIN_HOLD_S:
                        return a
                    return None
        return None

    def recent(self, n: int = 50) -> list[dict]:
        with self._lock:
            return [asdict(a) for a in self._attempts[-n:]]

    def clear(self) -> None:
        with self._lock:
            self._attempts.clear()
            self._persist()


def default_dir() -> Path:
    return Path(os.environ.get("JARVIS_RECOVERY_DIR") or _base() / "memory" / "recovery")


class RecoveryMemory:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else Path(os.environ.get("JARVIS_RECOVERY_DIR") or _base() / "memory" / "recovery") / "recovery_memory.json"
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def key(app: str, tool: str, code: str) -> str:
        return f"{(app or '-').lower()[:40]}|{tool}|{code}"

    def record(self, app: str, tool: str, code: str, strategy: str, verified_ok: bool) -> None:
        with self._lock:
            d = self._load()
            rec = d.setdefault(self.key(app, tool, code), {}).setdefault(strategy, {
                "strategy_id": strategy, "success_count": 0, "failure_count": 0, "last_verified": 0.0, "version": 1})
            if verified_ok:
                rec["success_count"] += 1
                rec["last_verified"] = time.time()
            else:
                rec["failure_count"] += 1
            rec["approval_status"] = "validated" if rec["success_count"] >= 2 and rec["success_count"] > rec["failure_count"] else "observed"
            self._save(d)

    def ranking(self, app: str, tool: str, code: str) -> dict:
        """strategy -> score; unknown strategies score 0; strategies that only ever failed are negative."""
        recs = self._load().get(self.key(app, tool, code), {})
        return {s: (r["success_count"] * 2 if r.get("approval_status") == "validated" else r["success_count"]) - r["failure_count"]
                for s, r in recs.items()}

    def all(self) -> dict:
        return self._load()

    def clear(self) -> None:
        with self._lock:
            self._save({})


class IncidentLog:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else Path(os.environ.get("JARVIS_RECOVERY_LOG") or _base() / "logs" / "recovery.jsonl")
        self._lock = threading.Lock()

    def write(self, row: dict) -> None:
        try:
            line = json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **row}, ensure_ascii=False)
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > 2_000_000:
                    self.path.replace(self.path.with_suffix(".jsonl.1"))
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:
            pass

    def recent(self, n: int = 50) -> list[dict]:
        try:
            return [json.loads(x) for x in self.path.read_text(encoding="utf-8").splitlines()[-n:] if x.strip()]
        except Exception:
            return []

    def clear(self) -> None:
        with self._lock:
            try:
                self.path.unlink()
            except OSError:
                pass

    def metrics(self) -> dict:
        """Honest totals: a recovery counts as successful only when the intended outcome was verified."""
        rows = self.recent(5000)
        total = len(rows)
        rec = [r for r in rows if r.get("final") == "RECOVERED"]
        lat = sorted(float(r.get("ms", 0)) for r in rec)
        return {"incidents": total, "recovered_verified": len(rec),
                "stopped_safely": sum(r.get("final") == "STOPPED" for r in rows),
                "recovery_failed": sum(r.get("final") == "FAILED" for r in rows),
                "uncertain": sum(r.get("final") == "UNCERTAIN" for r in rows),
                "recovery_rate": round(len(rec) / total, 3) if total else None,
                "mean_ms": round(sum(lat) / len(lat), 1) if lat else None,
                "p95_ms": lat[max(0, int(len(lat) * 0.95) - 1)] if lat else None,
                "retries": sum(int(r.get("retries", 0)) for r in rows), "llm_calls": sum(int(r.get("llm_calls", 0)) for r in rows)}
