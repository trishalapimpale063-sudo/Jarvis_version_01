"""
core/tool_result.py — what really happened when a tool ran.

Tools in this project return plain sentences, and the voice model, the text brain and the task engine all
have to work out from those words whether anything happened. This module is the one place that reads them.
``ToolResult.output`` is always the original sentence, so nothing that reads tool text has to change.

An attempt is never a completion: anything that is parked, unconfirmed or unverified is its own status.
"""
from __future__ import annotations

import enum
import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any


class Status(str, enum.Enum):
    SUCCESS = "success"
    FAILED = "failed"
    PARTIAL = "partial"
    CONFIRMATION_REQUIRED = "confirmation_required"   # parked until a person presses Confirm
    NEEDS_INPUT = "needs_input"                       # the tool asked the user something; nothing was done yet
    VERIFICATION_REQUIRED = "verification_required"   # it was attempted, but the result could not be seen
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class ErrorKind(str, enum.Enum):
    NONE = ""
    VALIDATION = "validation"
    PERMISSION = "permission"
    NOT_FOUND = "not_found"
    NETWORK = "network"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    CRASH = "tool_crash"
    UNVERIFIED = "unverified"
    DUPLICATE = "duplicate"
    LOCKED = "locked"
    UNKNOWN = "unknown"


FAILURE_WORDS = re.compile(
    r"\bnot verified\b|\bcould not\b|\bcouldn'?t\b|\bfailed\b|\bnot found\b|\bnot installed\b|\bunable to\b|\bunknown tool\b|"
    r"\bplease specify\b|\bno application name\b|\bno goal given\b|\bno steps provided\b|\bno results\b|\bexecution error\b|"
    r"\bnot visible\b|\bi can'?t\b|\bnothing to\b|\btell me\b|"
    r"\bnot sent\b", re.I)          # "...so the message was NOT sent" is not a success ("Nothing was sent." after a draft is)

# These tools hand back text from elsewhere (web pages, the screen, a document, an email). The word "failed" inside
# that text says nothing about the tool, so only the opening of the reply is read for them.
CONTENT_TOOLS = {
    "web_search", "screen_process", "observe_screen", "answer_question", "file_processor", "youtube_video", "recall_memory",
    "open_email", "search_email", "inspect_page", "weather_report", "flight_finder", "system_status", "code_workspace",
}
_HEAD_CHARS = 40


def says_failed(output: str, tool: str = "") -> bool:
    text = output or ""
    if tool in CONTENT_TOOLS:
        text = (text.strip().splitlines() or [""])[0][:_HEAD_CHARS]
    return bool(FAILURE_WORDS.search(text))


def _kind_of(text: str) -> ErrorKind:
    t = text.lower()
    if "locked" in t:
        return ErrorKind.LOCKED
    if any(k in t for k in ("not found", "not installed", "no results", "not visible", "unknown tool")):
        return ErrorKind.NOT_FOUND
    if any(k in t for k in ("internet", "network", "connection")):
        return ErrorKind.NETWORK
    if any(k in t for k in ("please specify", "no application name", "no goal given", "no steps provided")):
        return ErrorKind.VALIDATION
    if "access denied" in t or "permission denied" in t or "blocked for safety" in t:
        return ErrorKind.PERMISSION
    return ErrorKind.UNKNOWN


def classify(output: str, tool: str = "") -> tuple[Status, ErrorKind]:
    """Read one tool sentence. Markers are checked first because they are written on purpose."""
    text = str(output or "")
    if not text.strip():
        return Status.VERIFICATION_REQUIRED, ErrorKind.UNVERIFIED
    head = text[:200].lower()
    if "[CONFIRMATION_PENDING]" in text:
        return Status.CONFIRMATION_REQUIRED, ErrorKind.NONE
    if "[ASK_USER]" in text:
        return Status.NEEDS_INPUT, ErrorKind.NONE
    if head.startswith(("stopped on request", "cancelled", "canceled")):
        return Status.CANCELLED, ErrorKind.CANCELLED
    if "did not finish within" in head or head.startswith("timed out") or " timed out" in head:
        return Status.TIMED_OUT, ErrorKind.TIMEOUT
    if head.startswith(("not verified", "outcome unknown", "unknown outcome", "unverified", "cannot confirm",
                        "could not verify", "unable to verify", "uncertain outcome", "possibly completed")) or "pressed send" in head:
        return Status.VERIFICATION_REQUIRED, ErrorKind.UNVERIFIED
    if head.startswith("task partial"):
        return Status.PARTIAL, ErrorKind.UNKNOWN
    if head.startswith(("refused:", "not run:", "i did not change", "there is no journaled change")):
        return Status.FAILED, ErrorKind.VALIDATION
    if says_failed(text, tool):
        return Status.FAILED, _kind_of(text)
    return Status.SUCCESS, ErrorKind.NONE


@dataclass
class ToolResult:
    tool: str
    status: Status
    output: str = ""
    error_kind: ErrorKind = ErrorKind.NONE
    level: int = 0
    duration: float = 0.0
    data: dict[str, Any] = field(default_factory=dict)

    exit_code: int | None = None
    verification_status: str = "unverified"
    changed_state: bool | None = None

    @property
    def confirmation_required(self):
        return self.status == Status.CONFIRMATION_REQUIRED

    def as_text(self):
        return ToolOutput(self)

    @property
    def ok(self) -> bool:
        return self.status == Status.SUCCESS

    @property
    def finished(self) -> bool:
        """False while the action may still happen (parked behind a confirmation or a question)."""
        return self.status not in (Status.CONFIRMATION_REQUIRED, Status.NEEDS_INPUT)

    def __str__(self) -> str:
        return self.output

    def as_dict(self) -> dict:
        d = asdict(self)
        d["status"], d["error_kind"] = self.status.value, self.error_kind.value
        d["confirmation_required"] = self.confirmation_required
        return d

    @classmethod
    def from_output(cls, tool: str, output, **kw) -> "ToolResult":
        if isinstance(output, ToolOutput):
            output = output.result
        if isinstance(output, cls):
            return replace(output, tool=tool, **kw)
        if output is None or not str(output).strip():
            return cls(tool, Status.VERIFICATION_REQUIRED, "NOT VERIFIED: no result was returned.",
                       ErrorKind.UNVERIFIED, data={"empty_result": True}, **kw)
        if not isinstance(output, str):
            return cls(tool, Status.VERIFICATION_REQUIRED, "NOT VERIFIED: tool returned an unsupported result type.",
                       ErrorKind.UNVERIFIED, data={"type": type(output).__name__}, **kw)
        text = str(output)
        kw.setdefault("data", {"status_source": "legacy_text"})
        status, kind = classify(text, tool)
        return cls(tool=tool, status=status, output=text, error_kind=kind, **kw)

    @classmethod
    def failure(cls, tool: str, message: str, kind: ErrorKind = ErrorKind.UNKNOWN, status: Status = Status.FAILED, **kw) -> "ToolResult":
        return cls(tool=tool, status=status, output=message, error_kind=kind, **kw)


class ToolOutput(str):
    """A string for desktop and voice callers that preserves evidence inside the process."""
    def __new__(cls, result):
        value = super().__new__(cls, result.output)
        value.result = result
        return value
