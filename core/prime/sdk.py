"""Version 1.0 JSON wire contract. Host grants never travel in AgentRequest.context."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
import re
from typing import Protocol


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def decode(raw):
    def unique(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("Duplicate field")
        return out

    def invalid(_):
        raise ValueError("Non-finite number")

    def finite(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite number")
        return number
    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid, parse_float=finite)


@dataclass(frozen=True)
class AgentManifest:
    agent_id: str
    version: str
    profession: str
    tools: tuple[str, ...]
    capabilities: tuple[str, ...]

    @classmethod
    def parse(cls, doc, agent, version):
        if (doc["agent_id"], doc["protocol_version"], doc["agent_version"], doc["entry_point"]) != (
                agent, "1.0", version, agent + ":execute_task"):
            raise ValueError("Manifest identity, version or protocol differs from the approved package")
        tools = doc["available_tools"]
        caps = doc["capabilities"]
        if not isinstance(tools, list) or not tools or len(set(tools)) != len(tools):
            raise ValueError("Invalid tool list")
        if not all(isinstance(t, str) and re.fullmatch(r"[a-z0-9_-]+", t) for t in tools):
            raise ValueError("Invalid tool name")
        if not isinstance(caps, list) or not all(isinstance(t, str) for t in caps):
            raise ValueError("Invalid capabilities")
        return cls(agent, version, doc["profession"], tuple(tools), tuple(caps))


@dataclass(frozen=True)
class AgentRequest:
    task_id: str
    agent_id: str
    query: str
    objective: str
    context: dict = field(default_factory=dict)
    constraints: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    deadline_seconds: float = 30
    max_model_calls: int = 0
    max_output_tokens: int = 0
    protocol_version: str = "1.0"

    def wire(self):
        doc = decode(encode(asdict(self)))
        if (self.protocol_version != "1.0" or not isinstance(self.task_id, str) or not re.fullmatch(r"[A-Za-z0-9][\w.:-]{0,95}", self.task_id)
                or not isinstance(self.agent_id, str) or not re.fullmatch("[a-z]+", self.agent_id) or not isinstance(self.context, dict)
                or not all(isinstance(s, str) and s.strip() and len(s) <= 8000 for s in (self.query, self.objective))
                or type(self.deadline_seconds) not in (int, float) or not 0 < self.deadline_seconds <= 3600
                or type(self.max_model_calls) is not int or not 0 <= self.max_model_calls <= 100
                or type(self.max_output_tokens) is not int or not 0 <= self.max_output_tokens <= 65536
                or any(not isinstance(seq, list) or len(seq) > 64 or
                       any(not isinstance(s, str) or not 0 < len(s) <= 256 for s in seq)
                       for seq in (self.constraints, self.allowed_tools)) or len(encode(doc)) > 100000):
            raise ValueError("Invalid version 1.0 request")
        return doc


STATUSES = {"completed", "partial", "failed", "cancelled", "blocked", "needs_clarification"}
LIST_FIELDS = ("findings", "calculations", "assumptions", "sources", "risks", "limitations",
               "verification", "suggested_next_steps", "errors")


@dataclass(frozen=True)
class AgentResult:
    data: dict

    @classmethod
    def parse(cls, raw, request):
        if not isinstance(raw, dict):
            raise ValueError("Specialist result must be an object")
        serialized = encode(raw)
        if len(serialized) > 2_000_000:
            raise ValueError("Specialist response exceeds the frame limit")
        data = decode(serialized)
        if (data.get("task_id") != request.task_id or data.get("agent_id") != request.agent_id
                or data.get("protocol_version") != "1.0" or not isinstance(data.get("status"), str) or data["status"] not in STATUSES
                or not isinstance(data.get("summary"), str)
                or type(data.get("requires_confirmation")) is not bool
                or any(not isinstance(data.get(k), list) for k in LIST_FIELDS)
                or not isinstance(data.get("usage"), dict)):
            raise ValueError("Specialist returned an invalid or mismatched result")
        for field_name in ("sources", "findings", "calculations", "errors", "verification", "suggested_next_steps"):
            if any(not isinstance(row, dict) for row in data[field_name]):
                raise ValueError("Invalid structured row in " + field_name)
        for field_name in ("assumptions", "risks", "limitations"):
            if any(not isinstance(row, str) for row in data[field_name]):
                raise ValueError("Invalid text row in " + field_name)
        if data["status"] == "completed" and not data["summary"].strip():
            raise ValueError("Completed specialist response needs a nonempty summary")
        for key, value in data["usage"].items():
            if key.endswith(("_tokens", "_calls")) or key in {"tokens", "calls"}:
                if type(value) is not int or value < 0:
                    raise ValueError("Invalid nonnegative usage count: " + key)
        identifiers = [row.get("id") for row in data["sources"]]
        if any(not isinstance(item, str) or not item.strip() or len(item) > 256 for item in identifiers):
            raise ValueError("Missing or malformed evidence identifier")
        sources = set(identifiers)
        if len(sources) != len(identifiers):
            raise ValueError("Duplicate evidence identifier")
        missing = set()
        for calc in data["calculations"]:
            if isinstance(calc.get("value"), str) and calc["value"].strip().lower() in {"nan", "inf", "+inf", "-inf", "infinity", "-infinity", "+infinity"}:
                raise ValueError("Non-finite calculation value")
        for finding in data["findings"] + data["calculations"]:
            refs = finding.get("source_ids", [])
            if not isinstance(refs, list) or not all(isinstance(s, str) for s in refs):
                raise ValueError("Invalid evidence reference")
            missing.update(set(refs) - sources)
        if missing:
            data["limitations"].append("Some evidence references could not be resolved in this result.")
            data["verification"].append({"check": "host_source_references", "status": "failed",
                                         "detail": "Missing source identifiers: " + ", ".join(sorted(missing))[:500]})
            if data["status"] == "completed":
                data["status"] = "partial"
        return cls(data)


@dataclass(frozen=True)
class AgentContext:
    """Selected by the caller for exactly one specialist. Snapshots never contain paths."""
    agent_id: str
    files: dict[str, bytes] = field(default_factory=dict)
    online: bool = False
    local_inference: bool = False


class ModelGateway(Protocol):
    async def complete(self, request: dict, timeout: float) -> dict: ...


@dataclass(frozen=True)
class Limits:
    activations: int = 5
    tool_calls: int = 56
    model_calls: int = 0
    input_tokens: int = 32000
    output_tokens: int = 4000
    seconds: float = 45
    concurrent: int = 2
    review_rounds: int = 1
    depth: int = 1
    dollars: float = 0

    def __post_init__(self):
        for key in ("activations", "tool_calls", "model_calls", "input_tokens", "output_tokens",
                    "concurrent", "review_rounds", "depth"):
            if type(getattr(self, key)) is not int or getattr(self, key) < 0:
                raise ValueError("Expected a nonnegative integer limit")
        if not 1 <= self.concurrent <= 10 or not 0 < self.seconds <= 300 or not math.isfinite(self.dollars) or self.dollars < 0:
            raise ValueError("Invalid time, cost or concurrency limit")


class TaskStop(Exception):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
