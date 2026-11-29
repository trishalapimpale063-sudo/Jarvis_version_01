"""
core/audit.py — a local record of everything JARVIS changed or tried to send.

Written to logs/actions.jsonl on this computer. Message bodies, addresses, paths and goals are not stored: only which
argument names were present and a short fingerprint, enough to tell two calls apart or spot a repeat.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

MAX_BYTES = 2_000_000
_SAFE_VALUES = ("action", "platform", "angle", "mode", "where")
_lock = threading.Lock()


def _base() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


LOG_PATH = Path(os.environ.get("JARVIS_AUDIT_LOG") or _base() / "logs" / "actions.jsonl")


def fingerprint(tool: str, args: dict | None) -> str:
    try:
        raw = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        raw = repr(args)
    return hashlib.sha256(f"{tool}\0{raw}".encode("utf-8", "replace")).hexdigest()[:16]


def record(tool: str, level: int, status: str, duration: float = 0.0, args: dict | None = None, note: str = "") -> None:
    """Never raises: losing an audit line must not fail the action it describes."""
    try:
        a = args or {}
        row = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "tool": tool, "level": int(level), "status": status,
               "ms": int(duration * 1000), "args": sorted(a), "fp": fingerprint(tool, a),
               **{k: str(a[k])[:40] for k in _SAFE_VALUES if a.get(k)}}
        if note:
            row["note"] = note[:120]
        line = json.dumps(row, ensure_ascii=False)
        with _lock:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > MAX_BYTES:
                LOG_PATH.replace(LOG_PATH.with_suffix(".jsonl.1"))
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def recent(limit: int = 50) -> list[dict]:
    try:
        lines = LOG_PATH.read_text(encoding="utf-8").splitlines()[-limit:]
        return [json.loads(x) for x in lines if x.strip()]
    except Exception:
        return []
