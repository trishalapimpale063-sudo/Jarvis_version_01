"""
core/skills/schema.py — what a learned desktop skill is.

A skill is plain data (JSON on disk). Nothing in it depends on a chat history or on an AI model remembering anything: the
runner reads these fields and nothing else.

Targets are described by meaning first (UI Automation name, role, automation id, the visible text next to them) and only
as a last resort by a position inside the window. A step that had a meaningful target when it was taught is never run
from coordinates: if that control cannot be found again, the app has changed and the run stops.
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

SCHEMA_VERSION = 1
STEP_KINDS = ("launch", "focus", "click", "type", "key", "scroll", "wait", "tool", "specialist_reviews")
STATUSES = ("draft", "approved", "disabled")
_PARAM_RE = re.compile(r"\{([a-z][a-z0-9_]{0,39})\}")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")

DEFAULT_ERROR_RULES = [
    {"when": "target_missing", "do": "stop", "say": "The control I was taught is not there any more, so I stopped instead of clicking blindly."},
    {"when": "unexpected_window", "do": "stop", "say": "A different window came up than when I was taught, so I stopped."},
    {"when": "unexpected_dialog", "do": "stop", "say": "A dialog appeared that was not part of the lesson, so I stopped."},
    {"when": "app_missing", "do": "open_with_open_app", "say": "The app was not open, so I opened it with the normal open_app tool."},
    {"when": "user_moved_mouse", "do": "stop", "say": "You moved the mouse, so I handed control back to you."},
]


def slug(text: str, limit: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "p_" + s
    return s[:limit].rstrip("_") or "p"


def placeholders(text: Any) -> set[str]:
    if isinstance(text, str):
        return set(_PARAM_RE.findall(text))
    if isinstance(text, dict):
        out: set[str] = set()
        for v in text.values():
            out |= placeholders(v)
        return out
    if isinstance(text, (list, tuple)):
        out = set()
        for v in text:
            out |= placeholders(v)
        return out
    return set()


def fill(value: Any, params: dict[str, str]) -> Any:
    """Put the parameter values into a template. Unknown placeholders are left as they are (validation catches them)."""
    if isinstance(value, str):
        return _PARAM_RE.sub(lambda m: str(params.get(m.group(1), m.group(0))), value)
    if isinstance(value, dict):
        return {k: fill(v, params) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, params) for v in value]
    return value


@dataclass
class Target:
    """How to find the thing a step acts on, best evidence first."""
    name: str = ""                 # UI Automation name, may hold {param}
    role: str = ""                 # UI Automation control type: Button, Edit, ListItem ...
    automation_id: str = ""
    class_name: str = ""
    text: str = ""                 # visible text at the spot (OCR) when the control has no name; may hold {param}
    window_process: str = ""       # e.g. notepad.exe
    rel_x: float = -1.0            # position inside the window (0..1), used ONLY when allow_coordinates is true
    rel_y: float = -1.0
    allow_coordinates: bool = False

    @property
    def semantic(self) -> bool:
        return bool(self.name or self.automation_id or self.text)

    def describe(self) -> str:
        label = self.name or self.text or self.automation_id
        if label and self.role:
            return f"the '{label}' {self.role.lower()}"
        if label:
            return f"'{label}'"
        if self.allow_coordinates and self.rel_x >= 0:
            return f"the spot at {self.rel_x:.0%} across, {self.rel_y:.0%} down the window"
        return "an unnamed control"

    @classmethod
    def from_dict(cls, d: dict | None) -> Optional["Target"]:
        if not d:
            return None
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**known)


@dataclass
class Parameter:
    name: str
    description: str = ""
    type: str = "text"
    required: bool = True
    example: str = ""              # the value shown in the demonstration, kept on this PC only, for the review screen
    default: str = ""              # used when the request gives no value (a "fixed" parameter)
    sensitive: bool = False        # never logged, never shown, never sent to a model

    @classmethod
    def from_dict(cls, d: dict) -> "Parameter":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class Step:
    id: int
    kind: str
    description: str = ""
    target: Optional[Target] = None
    text: str = ""                 # for type steps; may hold {param}
    keys: str = ""                 # for key steps: "enter", "ctrl+s"
    amount: int = 0                # for scroll steps (wheel notches, negative = down)
    double: bool = False
    button: str = "left"
    app: str = ""                  # for launch / focus steps
    tool: str = ""                 # for tool steps: an existing JARVIS tool
    args: dict = field(default_factory=dict)
    expect: dict = field(default_factory=dict)   # {"window_process": "...", "window_title_contains": "...", "timeout": 6}
    irreversible: bool = False
    risk_reason: str = ""
    wait_after: float = 0.4
    optional: bool = False

    @classmethod
    def from_dict(cls, d: dict) -> "Step":
        kw = {k: d[k] for k in cls.__dataclass_fields__ if k in d and k != "target"}
        kw["target"] = Target.from_dict(d.get("target"))
        return cls(**kw)


@dataclass
class Skill:
    id: str
    name: str
    application: str = ""          # main app, e.g. "notepad.exe"
    app_label: str = ""            # how to open it with open_app, e.g. "Notepad"
    purpose: str = ""
    triggers: list = field(default_factory=list)          # "send {message} to {recipient} on slack"
    preconditions: list = field(default_factory=list)     # [{"type": "app_available", "app": "Notepad"}]
    parameters: list = field(default_factory=list)        # [Parameter]
    steps: list = field(default_factory=list)             # [Step]
    expected_result: str = ""
    verification: list = field(default_factory=list)      # [{"type": "window_process", "value": "..."}]
    error_handling: list = field(default_factory=lambda: [dict(r) for r in DEFAULT_ERROR_RULES])
    confirmation: dict = field(default_factory=lambda: {"required": False, "before_steps": [], "reason": ""})
    version: int = 1
    confidence: float = 0.5
    status: str = "draft"
    source: str = "demonstration"
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    history: list = field(default_factory=list)
    stats: dict = field(default_factory=lambda: {"runs": 0, "succeeded": 0, "last_run": 0.0, "last_result": ""})
    notes: list = field(default_factory=list)              # what the review should point out (low-confidence steps ...)
    ui_signature: list = field(default_factory=list)       # [[role, name]] of stable controls seen in the lesson (UI-change check)
    schema_version: int = SCHEMA_VERSION

    # ── helpers ────────────────────────────────────────────────────────────
    @staticmethod
    def new_id(name: str) -> str:
        return f"{slug(name, 28)}_{uuid.uuid4().hex[:6]}"

    def param(self, name: str) -> Optional[Parameter]:
        return next((p for p in self.parameters if p.name == name), None)

    def step(self, sid: int) -> Optional[Step]:
        return next((s for s in self.steps if s.id == sid), None)

    @property
    def risky_steps(self) -> list[Step]:
        return [s for s in self.steps if s.irreversible]

    def needs_confirmation(self) -> bool:
        return bool(self.confirmation.get("required")) or bool(self.risky_steps)

    def renumber(self) -> None:
        old_to_new = {}
        for i, s in enumerate(self.steps, 1):
            old_to_new[s.id] = i
            s.id = i
        self.confirmation["before_steps"] = sorted({old_to_new[i] for i in self.confirmation.get("before_steps", []) if i in old_to_new})

    def sync_confirmation(self) -> None:
        """Every irreversible step is listed; a skill with one always needs a yes before it runs."""
        risky = [s.id for s in self.steps if s.irreversible]
        self.confirmation["before_steps"] = risky
        if risky:
            self.confirmation["required"] = True
            if not self.confirmation.get("reason"):
                self.confirmation["reason"] = "; ".join(sorted({s.risk_reason or "cannot be undone" for s in self.risky_steps}))

    # ── (de)serialisation ──────────────────────────────────────────────────
    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Skill":
        kw = {k: d[k] for k in cls.__dataclass_fields__ if k in d and k not in ("parameters", "steps")}
        kw.setdefault("id", cls.new_id(d.get("name") or "skill"))
        kw.setdefault("name", kw["id"])
        sk = cls(**kw)
        sk.parameters = [Parameter.from_dict(p) for p in d.get("parameters") or [] if isinstance(p, dict) and p.get("name")]
        sk.steps = [Step.from_dict(s) for s in d.get("steps") or [] if isinstance(s, dict)]
        return sk


def validate(sk: Skill) -> list[str]:
    """Problems that make a skill unsafe or impossible to run. An empty list means it may be approved."""
    out: list[str] = []
    if not sk.name.strip():
        out.append("the skill has no name")
    if not sk.steps:
        out.append("the skill has no steps")
    names = [p.name for p in sk.parameters]
    for n in names:
        if not _NAME_RE.match(n):
            out.append(f"parameter name '{n}' must be lower-case letters, digits and _")
    if len(set(names)) != len(names):
        out.append("two parameters have the same name")
    ids = [s.id for s in sk.steps]
    if len(set(ids)) != len(ids):
        out.append("two steps have the same number")
    used: set[str] = set()
    for s in sk.steps:
        if s.kind not in STEP_KINDS:
            out.append(f"step {s.id} has an unknown kind '{s.kind}'")
            continue
        if s.kind == "click" and (s.target is None or (not s.target.semantic and not s.target.allow_coordinates)):
            out.append(f"step {s.id} clicks something it cannot find again (no name, no text, no position)")
        if s.kind == "type" and not s.text:
            out.append(f"step {s.id} types nothing")
        if s.kind == "key" and not s.keys:
            out.append(f"step {s.id} presses no key")
        if s.kind == "tool" and not s.tool:
            out.append(f"step {s.id} names no tool")
        if s.kind == "specialist_reviews":
            from core.prime.workflow import review_steps
            try:
                if len(sk.steps) != 1 or set(s.args) != {"proposal", "objective"} or not isinstance(
                        s.args["objective"], str) or not 0 < len(s.args["objective"]) <= 1000:
                    raise ValueError("Use one bounded, local review workflow")
                review_steps(s.args["proposal"])
            except (TypeError, KeyError, ValueError) as exc:
                out.append(str(exc))
        if s.kind in ("launch", "focus") and not (s.app or (s.target and s.target.window_process)):
            out.append(f"step {s.id} does not say which app")
        used |= placeholders(s.text) | placeholders(s.args) | placeholders(s.keys)
        if s.target:
            used |= placeholders(s.target.name) | placeholders(s.target.text)
    for t in sk.triggers:
        used_in_trigger = placeholders(t)
        for u in used_in_trigger - set(names):
            out.append(f"trigger '{t}' uses {{{u}}}, which is not a parameter")
    for u in sorted(used - set(names)):
        out.append(f"a step uses {{{u}}}, which is not a parameter")
    if sk.risky_steps and not sk.confirmation.get("required"):
        out.append("the skill has an irreversible step but does not ask for confirmation")
    return out


def missing_values(sk: Skill, values: dict[str, str]) -> list[str]:
    return [p.name for p in sk.parameters if p.required and not str(values.get(p.name) or p.default or "").strip()]


def resolve_values(sk: Skill, values: dict[str, str]) -> dict[str, str]:
    out = {}
    for p in sk.parameters:
        v = values.get(p.name)
        out[p.name] = str(v).strip() if v not in (None, "") else p.default
    return out
