"""
core/intent.py — what kind of request is this? No AI model involved.

The difference that matters most is between answering a question and doing something on the computer, and between one
action and several that depend on each other.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_VERBS = (r"open|launch|start|close|find|search|look\s+up|locate|read|check|click|type|write|create|make|rename|move|copy|delete|send|"
          r"reply|email|message|text|play|pause|download|upload|save|run|test|fix|install|go\s+to|visit|navigate|set|turn|summari[sz]e|"
          r"extract|compare|list|show|edit|update|attach|schedule|remind|kholo|bhejo|chalao|dhundo")
_STEP_JOIN = re.compile(rf"(?:\b(?:and\s+then|then|after\s+that|afterwards|next|once\s+(?:that'?s\s+)?done|finally)\b[,\s]*(?:{_VERBS})\b|"
                        rf"(?:,|;|\band\b)\s*(?:then\s+)?(?:{_VERBS})\b)", re.I)
_FIRST_VERB = re.compile(rf"^\W*(?:(?:hey|ok|okay|jarvis|please|sir|can\s+you|could\s+you|would\s+you)\W+)*(?:{_VERBS})\b", re.I)
_CONDITIONAL = re.compile(r"\b(?:if|unless|only\s+if|in\s+case|when\s+it(?:'s|\s+is)|agar)\b.+?(?:,|\bthen\b|\bwarna\b|\botherwise\b|\bsend\b|\bopen\b|\bplay\b|\bdelete\b)", re.I)
_QUESTION = re.compile(r"^\W*(?:what|who|why|how|when|where|which|is|are|does|do|did|can\s+(?:a|an|the|we|i)\b|explain|define|describe|kya|kyu|kaise|kab|kaun)\b|\?\s*$", re.I)
_FOLLOWUP = re.compile(r"^\W*(?:and\s+|also\s+|now\s+|then\s+)?(?:do\s+(?:it|that|the\s+same)|same\s+(?:thing|for)|that\s+one|this\s+one|the\s+(?:first|second|third|last)\s+one|again|try\s+again|continue|go\s+on|"
                       r"not\s+that|instead)\b", re.I)
_SCREEN = re.compile(r"\b(?:this|my|the\s+current|the\s+open|current)\s+(?:screen|window|app|tab|page|pdf|document|file)\b|\bon\s+(?:my|the)\s+screen\b|\bin\s+this\b", re.I)
_EARLIER = re.compile(r"\b(?:last\s+time|earlier|previous(?:ly)?|before|yesterday|remember|you\s+said|i\s+(?:said|told\s+you|asked)|we\s+(?:talked|discussed|worked|were)|that\s+project|my\s+project|as\s+usual|like\s+always)\b", re.I)


@dataclass
class Intent:
    kind: str                    # question | command | multi_step | conditional | followup | chat
    refers_screen: bool = False
    refers_past: bool = False

    @property
    def needs_plan(self) -> bool:
        return self.kind in ("multi_step", "conditional")


def analyze(text: str) -> Intent:
    t = (text or "").strip()
    screen, past = bool(_SCREEN.search(t)), bool(_EARLIER.search(t))
    if not t:
        return Intent("chat")
    is_command = bool(_FIRST_VERB.search(t))
    is_question = bool(_QUESTION.search(t)) and not is_command
    if _FOLLOWUP.search(t):
        return Intent("followup", screen, past)
    if not is_question and _CONDITIONAL.search(t) and (is_command or re.match(r"^\W*(?:if|unless|agar|only\s+if)\b", t, re.I)):
        return Intent("conditional", screen, past)
    if is_command and _STEP_JOIN.search(t):
        return Intent("multi_step", screen, past)
    if is_question:
        return Intent("question", screen, past)
    return Intent("command" if is_command else "chat", screen, past)
