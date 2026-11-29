"""
core/self_healing/failure_classifier.py — what went wrong, as a code, with the evidence and how sure we are.

`confirmed` failure: the tool itself says nothing happened (not found, invalid arguments, refused ...).
`uncertain` outcome: something may have happened (a timeout after the action started, a crash mid-way, "pressed send but
could not confirm"). An uncertain outcome is NEVER treated as a failure that may simply be repeated.
"""
from __future__ import annotations

import enum
import re
from dataclasses import dataclass, field


class Code(str, enum.Enum):
    APP_NOT_FOUND = "APP_NOT_FOUND"
    APP_NOT_READY = "APP_NOT_READY"
    WINDOW_NOT_FOUND = "WINDOW_NOT_FOUND"
    WRONG_ACTIVE_WINDOW = "WRONG_ACTIVE_WINDOW"
    MODAL_DIALOG = "MODAL_DIALOG"
    ELEMENT_NOT_FOUND = "ELEMENT_NOT_FOUND"
    ELEMENT_STALE = "ELEMENT_STALE"
    ELEMENT_NOT_INTERACTABLE = "ELEMENT_NOT_INTERACTABLE"
    AMBIGUOUS_TARGET = "AMBIGUOUS_TARGET"
    NAVIGATION_TIMEOUT = "NAVIGATION_TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    AUTHENTICATION_REQUIRED = "AUTHENTICATION_REQUIRED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    CAPTCHA_REQUIRED = "CAPTCHA_REQUIRED"
    VISION_LOW_CONFIDENCE = "VISION_LOW_CONFIDENCE"
    POSTCONDITION_FAILED = "POSTCONDITION_FAILED"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    TOOL_CRASH = "TOOL_CRASH"
    INVALID_TOOL_ARGUMENTS = "INVALID_TOOL_ARGUMENTS"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    RESULT_UNCERTAIN = "RESULT_UNCERTAIN"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    USER_CANCELLED = "USER_CANCELLED"
    WRONG_RECIPIENT = "WRONG_RECIPIENT"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    DUPLICATE_BLOCKED = "DUPLICATE_BLOCKED"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"


@dataclass
class Failure:
    code: Code
    uncertain: bool = False                 # the action may have happened
    evidence: list = field(default_factory=list)
    detail: str = ""

    def as_dict(self) -> dict:
        return {"code": self.code.value, "uncertain": self.uncertain, "evidence": list(self.evidence)[:6]}


# Ordered: the first matching rule wins. Each rule: (pattern, code, uncertain)
_RULES: list[tuple[re.Pattern, Code, bool]] = [
    (re.compile(r"stopped on request|cancelled|canceled|user did not confirm", re.I), Code.USER_CANCELLED, False),
    (re.compile(r"captcha", re.I), Code.CAPTCHA_REQUIRED, False),
    (re.compile(r"login_required|sign ?in (?:yourself|required)|log ?in (?:required|page)|not signed in|session (?:has )?expired", re.I),
     Code.AUTHENTICATION_REQUIRED, False),
    (re.compile(r"pressed send|not verified: .*sent|sent but could not|may have (?:partly )?happened|may have been sent", re.I),
     Code.RESULT_UNCERTAIN, True),
    (re.compile(r"not done again|already ran moments ago|duplicate", re.I), Code.DUPLICATE_BLOCKED, False),
    (re.compile(r"needs? (?:a |an )?\w+(?:, \w+)*\. please specify|please specify|invalid (?:argument|parameter)|missing (?:argument|parameter)|"
                r"because it needs", re.I), Code.INVALID_TOOL_ARGUMENTS, False),
    (re.compile(r"access denied|permission denied|blocked for safety|not allowed", re.I), Code.PERMISSION_DENIED, False),
    (re.compile(r"rate limit|429|quota|resource_exhausted", re.I), Code.RATE_LIMITED, False),
    (re.compile(r"no ai key|all ai providers failed|no (?:vision )?model answered|provider", re.I), Code.PROVIDER_UNAVAILABLE, False),
    (re.compile(r"several .* match|more than one|which one", re.I), Code.AMBIGUOUS_TARGET, False),
    (re.compile(r"header (?:does not|didn'?t) show|wrong (?:chat|person|recipient)|changed away from", re.I), Code.WRONG_RECIPIENT, False),
    (re.compile(r"not installed|could not find (?:the )?(?:app|application|program)|no app(?:lication)? (?:called|named)", re.I),
     Code.APP_NOT_FOUND, False),
    (re.compile(r"did not become ready|not ready|still loading|never (?:showed|appeared)", re.I), Code.APP_NOT_READY, False),
    (re.compile(r"dialog .* (?:open|appeared)|modal|unexpected dialog", re.I), Code.MODAL_DIALOG, False),
    (re.compile(r"lost focus|wrong window|not in (?:the )?front|could not bring .* to the front", re.I), Code.WRONG_ACTIVE_WINDOW, False),
    (re.compile(r"(?:window|tab)\b.*\bnot found|no (?:target )?window|no window", re.I), Code.WINDOW_NOT_FOUND, False),
    (re.compile(r"stale", re.I), Code.ELEMENT_STALE, False),
    (re.compile(r"not (?:clickable|interactable|enabled)|disabled", re.I), Code.ELEMENT_NOT_INTERACTABLE, False),
    (re.compile(r"(?:element|button|control|field|link|item|text)\b.*\bnot (?:found|visible)|could not (?:find|locate)|no such element", re.I),
     Code.ELEMENT_NOT_FOUND, False),
    (re.compile(r"low confidence|not sure (?:which|what)|unreadable", re.I), Code.VISION_LOW_CONFIDENCE, False),
    (re.compile(r"(?:file|folder|path)\b.*\b(?:not found|does not exist)|no such file", re.I), Code.FILE_NOT_FOUND, False),
    (re.compile(r"navigation|page (?:did not|didn'?t) load|err_|net::|timed? ?out while loading", re.I), Code.NAVIGATION_TIMEOUT, False),
    (re.compile(r"network|connection (?:error|reset|refused)|could not reach|internet", re.I), Code.NETWORK_ERROR, False),
    (re.compile(r"did not finish within|timed out|timeout", re.I), Code.TOOL_TIMEOUT, False),
    (re.compile(r"task partial|partly", re.I), Code.PARTIAL, True),
    (re.compile(r"not verified|could not (?:confirm|verify)", re.I), Code.RESULT_UNCERTAIN, True),
]


def classify(output: str, tool: str = "", *, status: str = "", exception: BaseException | None = None,
             level: int = 1, started: bool = True) -> Failure:
    """Map one tool outcome to a failure code. `level` matters for timeouts: a Level 2/3 tool that timed out after it
    started may have acted, so the outcome is uncertain rather than failed."""
    text = str(output or "")
    ev = [f"tool={tool}", f"status={status or 'unknown'}"]
    if exception is not None:
        ev.append(f"exception={type(exception).__name__}")
        if isinstance(exception, TimeoutError):
            return Failure(Code.TOOL_TIMEOUT, uncertain=started and level >= 2, evidence=ev)
        return Failure(Code.TOOL_CRASH, uncertain=started and level >= 2, evidence=ev, detail=str(exception)[:200])
    if status == "cancelled":
        return Failure(Code.USER_CANCELLED, evidence=ev)
    if status == "timed_out":
        return Failure(Code.TOOL_TIMEOUT, uncertain=started and level >= 2, evidence=ev + ["the action was running when time ran out"])
    for rx, code, unc in _RULES:
        m = rx.search(text)
        if m:
            ev.append(f"matched '{m.group(0)[:60]}'")
            uncertain = unc or (status == "verification_required")
            if code == Code.TOOL_TIMEOUT:
                uncertain = started and level >= 2
            if code in (Code.TOOL_CRASH,) or status == "failed" and "tool_crash" in text.lower():
                uncertain = level >= 2
            return Failure(code, uncertain=uncertain, evidence=ev)
    if status == "verification_required":
        return Failure(Code.RESULT_UNCERTAIN, uncertain=True, evidence=ev)
    if status == "failed" and re.search(r"failed: \w+error|tool '.*' failed", text, re.I):
        return Failure(Code.TOOL_CRASH, uncertain=level >= 2, evidence=ev)
    return Failure(Code.UNKNOWN, uncertain=level >= 2, evidence=ev)
