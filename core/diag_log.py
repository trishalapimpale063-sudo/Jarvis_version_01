"""core/diag_log.py - local diagnostics log (logs/jarvis.log).

Mirrors everything the app prints to a rotating file so a problem can be diagnosed after the fact
("it disconnected at 18:04", "the task stopped after open_app"). Console output is unchanged.

Privacy: file stays on this computer; API keys / tokens / authorization values are redacted before
they are written; no microphone audio is ever printed by the app, so none can be logged.
"""
from __future__ import annotations

import re
import sys
import threading
import time
from pathlib import Path

_PATTERNS = [
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_KEY]"),
    # OpenAI / DeepSeek / Anthropic style keys ("sk-...", "sk-proj-...", "sk-ant-...") wherever they appear, labelled or not
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_KEY]"),
    # "Authorization: Bearer <token>" / "Bearer <token>" (the generic rule below would only eat the word "Bearer")
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"\bya29\.[0-9A-Za-z_\-]{10,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)\b(api[_-]?key|x-goog-api-key|authorization|bearer|access[_-]?token|secret)(['\"]?\s*[:=]\s*['\"]?)(?!\[REDACTED)[^\s'\",;]{8,}"),
     r"\1\2[REDACTED]"),
    (re.compile(r"(?i)([?&]key=)[^&\s]+"), r"\1[REDACTED]"),
]


def redact(text: str) -> str:
    for rx, rep in _PATTERNS:
        text = rx.sub(rep, text)
    return text


class _Tee:
    """File-like wrapper: passes everything to the real stream and mirrors whole lines to the log."""

    def __init__(self, stream, fh, lock):
        self._stream, self._fh, self._lock = stream, fh, lock
        self._buf = ""

    def write(self, s):
        n = len(s) if isinstance(s, str) else 0
        if self._stream is not None:
            try:
                n = self._stream.write(s)
            except Exception:
                pass
        try:
            if isinstance(s, str):
                self._buf += s
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    if line.strip():
                        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                        with self._lock:
                            self._fh.write(f"{stamp} {redact(line)}\n")
                            self._fh.flush()
        except Exception:
            pass            # logging must never break the app
        return n

    def flush(self):
        try:
            if self._stream is not None:
                self._stream.flush()
        except Exception:
            pass

    # Started without a console (pythonw, a shortcut) there is no real stream at all. Libraries still ask these
    # questions of sys.stderr: uvicorn asks isatty() while setting up its log format, and an AttributeError there
    # stopped the phone dashboard from starting on every such launch.
    def isatty(self) -> bool:
        try:
            return bool(self._stream is not None and self._stream.isatty())
        except Exception:
            return False

    def writable(self) -> bool:
        return True

    @property
    def encoding(self) -> str:
        return getattr(self._stream, "encoding", None) or "utf-8"

    @property
    def errors(self) -> str:
        return getattr(self._stream, "errors", None) or "replace"

    @property
    def closed(self) -> bool:
        return False

    def __getattr__(self, name):       # encoding, isatty, reconfigure, fileno, ...
        if self._stream is None:
            raise AttributeError(name)
        return getattr(self._stream, name)


def _rotate(path: Path, max_bytes: int, backups: int) -> None:
    try:
        if path.exists() and path.stat().st_size > max_bytes:
            for i in range(backups, 0, -1):
                src = path.with_suffix(f".log.{i - 1}") if i > 1 else path
                dst = path.with_suffix(f".log.{i}")
                if src.exists():
                    if dst.exists():
                        dst.unlink()
                    src.rename(dst)
    except Exception:
        pass


def install(log_dir, max_bytes: int = 2_000_000, backups: int = 2):
    """Start mirroring stdout/stderr to <log_dir>/jarvis.log. Returns the log path, or None on failure."""
    try:
        d = Path(log_dir)
        d.mkdir(parents=True, exist_ok=True)
        path = d / "jarvis.log"
        _rotate(path, max_bytes, backups)
        fh = open(path, "a", encoding="utf-8", errors="replace")
        lock = threading.Lock()
        sys.stdout = _Tee(sys.stdout, fh, lock)
        sys.stderr = _Tee(sys.stderr, fh, lock)
        print(f"[JARVIS Log] ---- session start (python {sys.version.split()[0]}) -> {path} ----")
        return path
    except Exception:
        return None
