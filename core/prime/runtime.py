"""One trusted desktop coordinator for finite, read-only specialist work."""
from __future__ import annotations

import asyncio
import base64
import math
from collections import deque
from dataclasses import asdict
from pathlib import Path
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import uuid

from .registry import Registry, TOOLS, VERSIONS
from .router import Route, classify
from .sdk import AgentContext, AgentRequest, AgentResult, Limits, TaskStop, decode, encode

WORKER = Path(__file__).with_name("worker.py")
FRAME = 2_000_000
FILE_TYPES = {"atlas": {".json"}, "forge": {".py", ".js", ".ts", ".txt"}, "oracle": {".txt", ".md"},
              "quantum": {".csv"}, "sentinel": {".py", ".json", ".txt", ".kt", ".toml", ".xml"},
              "athena": {".txt", ".md"}}


def snapshot(agent, name, blob):
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,80}", name) or ".." in name
            or Path(name).suffix.lower() not in FILE_TYPES.get(agent, set())
            or name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
            or re.search(r"password|credential|secret|api[_-]?keys|token", name, re.I)
            or not isinstance(blob, bytes) or not 0 < len(blob) <= 240000):
        raise ValueError("Select a supported non-secret text file of up to 240 KB.")
    return AgentContext(agent, {name: blob})


def snapshots(agent, entries):
    files = {}
    for name, blob in entries:
        snapshot(agent, name, blob)
        if name.casefold() in {f.casefold() for f in files}:
            raise ValueError("Choose files with distinct names")
        files[name] = blob
    maximum = 1 if agent == "quantum" else 12
    if not 1 <= len(files) <= maximum or sum(map(len, files.values())) > 600000:
        raise ValueError(f"Select up to {maximum} files within a total of 600 KB")
    return AgentContext(agent, files)


class Activity:
    def __init__(self):
        self.lock = threading.RLock()
        self.history = deque(maxlen=160)
        self.listeners = set()

    def add(self, task, stage, agent="", **details):
        event = {"task": task, "agent": agent, "stage": stage, "time": time.time(), **details}
        with self.lock:
            self.history.append(event)
            listeners = tuple(self.listeners)
        for fn in listeners:
            try:
                fn(event.copy())
            except (RuntimeError, ReferenceError):
                pass

    def rows(self):
        with self.lock:
            return list(self.history)


class Budget:
    """All mutations happen on the parent event loop, ahead of the operation."""
    def __init__(self, limits, cancel):
        self.limits, self.cancel = limits, cancel
        self.slots = asyncio.Semaphore(limits.concurrent)
        self.deadline = time.monotonic() + limits.seconds
        self.calls = self.tools = self.activations = 0
        self.inputs = self.outputs = 0
        self.input_reported = self.output_reported = self.reported = 0
        self.reserved_cost = self.reported_cost = 0.0
        self.violation = ""

    def check(self):
        if self.violation:
            raise TaskStop("budget", self.violation)
        if self.cancel.is_set():
            raise TaskStop("cancelled", "Cancelled by the caller.")
        if time.monotonic() >= self.deadline:
            raise TaskStop("deadline", "The parent task reached its time limit.")

    def admit(self, kind):
        self.check()
        field, limit = {"activation": ("activations", self.limits.activations),
                        "tool": ("tools", self.limits.tool_calls)}[kind]
        if getattr(self, field) >= limit:
            raise TaskStop("budget", "The parent " + kind + " budget is exhausted.")
        setattr(self, field, getattr(self, field) + 1)

    async def model(self, gateway, payload):
        self.check()
        if gateway is None or self.calls >= self.limits.model_calls:
            raise TaskStop("budget", "The parent model-call allowance is exhausted.")
        # Conservative UTF-8 byte bound for tokenized text plus framing and schema.
        inputs = len(encode(payload).encode()) + 256
        outputs = min(payload["max_tokens"], self.limits.output_tokens - self.outputs)
        if type(outputs) is not int or outputs <= 0 or self.inputs + inputs > self.limits.input_tokens:
            raise TaskStop("budget", "Insufficient parent token allowance.")
        amount = gateway.estimate(inputs, outputs)
        if not math.isfinite(amount) or amount < 0 or self.reserved_cost + amount > self.limits.dollars:
            raise TaskStop("budget", "The call exceeds the parent spending allowance.")
        self.calls += 1
        self.inputs += inputs
        self.outputs += outputs
        self.reserved_cost += amount
        reply = await gateway.complete({**payload, "max_tokens": outputs}, self.deadline - time.monotonic())
        used_in, used_out = reply.get("input_tokens"), reply.get("output_tokens")
        if all(type(v) is int and v >= 0 for v in (used_in, used_out)):
            self.inputs += used_in - inputs
            self.outputs += used_out - outputs
            self.input_reported += used_in
            self.output_reported += used_out
            self.reported += 1
            cost = gateway.estimate(used_in, used_out)
            self.reserved_cost += cost - amount
            self.reported_cost += cost
            if (not math.isfinite(cost) or cost < 0 or used_out > outputs or self.inputs > self.limits.input_tokens
                    or self.outputs > self.limits.output_tokens or self.reserved_cost > self.limits.dollars):
                self.violation = "Reported usage exceeded the token or spending allowance."
        elif used_in is not None or used_out is not None:
            self.violation = "Provider returned invalid usage for the parent budget."
        self.check()
        return reply

    def usage(self):
        return {"activations": self.activations, "tool_calls": self.tools, "model_calls": self.calls,
                "reported_calls": self.reported, "reported_input_tokens": self.input_reported,
                "reported_output_tokens": self.output_reported, "reserved_input_tokens": self.inputs,
                "reserved_output_tokens": self.outputs, "reserved_usd": self.reserved_cost,
                "estimated_usd_from_reported_usage": self.reported_cost}


def child_env():
    keys = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "PROGRAMDATA", "LOCALAPPDATA",
            "USERPROFILE", "PATH", "LANG", "LC_ALL"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    return env


async def worker(package, packet, on_frame):
    with tempfile.TemporaryDirectory(prefix="jarvis-prime-") as scratch:
        process = await asyncio.create_subprocess_exec(
            str(package.python), "-I", "-S", "-B", "-X", "pycache_prefix=" + scratch, "-u",
            str(WORKER), str(package.directory), package.manifest.agent_id,
            cwd=scratch, env=child_env(), limit=FRAME, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
        try:
            process.stdin.write((encode(packet) + "\n").encode())
            await process.stdin.drain()
            while True:
                line = await process.stdout.readline()
                if not line or len(line) > FRAME:
                    raise ValueError("Worker exited without a bounded protocol response")
                frame = decode(line)
                kind, value = frame["kind"], frame["value"]
                if kind in ("result", "health", "error"):
                    return kind, value
                try:
                    reply = {"value": await on_frame(kind, value)}
                except TaskStop as exc:
                    if exc.code not in {"rate_limited", "provider_unavailable"}:
                        raise
                    reply = {"error": exc.code}
                process.stdin.write((encode(reply) + "\n").encode())
                await process.stdin.drain()
        finally:
            process.stdin.close()
            if process.returncode is None:
                try:
                    if os.name == "nt":
                        process.kill()
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await process.wait()


def prepare_context(agent, scope, reports, query=""):
    files = scope.files if scope else {}
    if files and agent == "atlas":
        steps = []
        for blob in files.values():
            statement = decode(blob.decode("utf-8-sig"))
            if not isinstance(statement, dict) or statement.get("operation") not in {"income_statement","balance_sheet","cash_flow_statement"}:
                raise ValueError("Select JSON statements containing a supported operation and its numerical inputs")
            steps.append({"tool":"statement_analyzer","inputs":statement})
        return {"steps":steps}
    if files and agent == "oracle":
        return {"mode": "documents"}
    if files and agent == "athena" and re.search(r"\b(document|question bank|attached|textbook)\b",query,re.I):
        topic = re.search(r"\b(?:find|locate|retrieve)\s+(.{1,160}?)\s+questions?\b",query,re.I)
        return {"tool":"document_search","inputs":{"kind":"question","query":topic[1] if topic else ""}}
    if files and agent == "quantum":
        return {"dataset": next(iter(files))}
    if files and agent == "sentinel" and any(name.casefold() == "androidmanifest.xml" for name in files):
        return {"mode": "android"}
    if files and agent == "sentinel" and re.search(r"\bsource code\b",query,re.I) and all(name.lower().endswith(".py") for name in files):
        return {"mode":"source"}
    if reports and agent == "nexus":
        rows = []
        for r in reports:
            view = {k: r[k] for k in ("protocol_version", "task_id", "agent_id", "status", "summary",
                                      "assumptions", "limitations")}
            view["findings"] = [{k: f[k] for k in ("text", "source_ids") if k in f} for f in r["findings"][:12]]
            view["sources"] = [{k: s[k] for k in ("id", "name", "kind", "date", "url", "limitation") if k in s}
                               for s in r["sources"][:24]]
            rows.append({"agent_id": r["agent_id"], "objective": r["objective"], "result": view,
                         "model": r.get("model") or "deterministic"})
        return {"reports": rows, "review_round": 1}
    if scope and scope.online and agent == "oracle":
        return {"mode": "academic"}
    return {}


class Coordinator:
    def __init__(self, registry=None):
        self.registry = registry or Registry()
        self.activity = Activity()

    async def health(self, agent):
        state = self.registry.state(agent)
        if state in {"DISABLED", "UNAVAILABLE"}:
            return state
        try:
            package = self.registry.package(agent)
            package.verify()
            kind, value = await asyncio.wait_for(worker(package, {"health": True}, None), 12)
            state = (value["state"] if kind == "health" and value["version"] == package.manifest.version
                     else value if kind == "error" else "INCOMPATIBLE")
        except ValueError:
            state = "INCOMPATIBLE"
        except Exception:
            state = "INITIALIZATION_FAILED"
        self.registry.record(agent, state)
        return state

    async def run(self, route: Route, *, scopes=(), limits=None, cancel=None, gateway=None, model_agents=None,
                  _budget=None, project_id=None, design_brief=None, artifact_sink=None, peer_reports=()):
        if not route.agents or len(set(route.agents)) != len(route.agents) or any(a not in VERSIONS for a in route.agents):
            raise ValueError("Select known, unique specialists")
        if not route.query.strip() or len(route.query) > 8000:
            raise ValueError("Enter an objective of 1 to 8000 characters")
        scopes = tuple(scopes)
        by_agent = {s.agent_id: s for s in scopes}
        if len(by_agent) != len(scopes) or not by_agent.keys() <= set(route.agents):
            raise ValueError("Scope must belong to one selected specialist")
        for scope in scopes:
            if scope.online:
                from core import egress
                if egress.blocks_cloud():           # the worker is another process: refuse the grant here
                    raise ValueError("Local-only mode is on, so online research is switched off.")
            if scope.online and (scope.agent_id != "oracle" or scope.files):
                raise ValueError("Choose local documents or an authorized public research objective")
            if scope.files:
                snapshots(scope.agent_id, scope.files.items())
        budget = _budget or Budget(limits or Limits(), cancel or threading.Event())
        limits = budget.limits
        model_agents = set(model_agents if model_agents is not None else route.agents)
        gateways = gateway if isinstance(gateway, dict) else dict.fromkeys(model_agents, gateway)
        from .gateway import LocalGateway
        if any(s.files and gateways.get(s.agent_id) and not
               (s.local_inference and type(gateways[s.agent_id]) is LocalGateway) for s in scopes):
            raise ValueError("Selected files are local-only. Model sharing requires a separate text objective.")
        parent = project_id or uuid.uuid4().hex[:12]
        if not re.fullmatch(r"[a-f0-9]{12}", parent):
            raise ValueError("Invalid task identity")
        if design_brief is not None and (route.agents != ("muse",) or artifact_sink is None):
            raise ValueError("Design export requires a task-local MUSE destination")
        started = time.monotonic()
        emit = lambda stage, agent="", **kw: self.activity.add(parent, stage, agent, **kw)
        emit("received")
        emit("classified", category=route.category, agents=list(route.agents))
        results = []
        unresolved = []

        async def invoke(agent, reports=()):
            tick = time.monotonic()
            try:
                async with budget.slots:
                    budget.check()
                    if not limits.depth:
                        raise TaskStop("budget", "Specialist depth allowance is zero.")
                    state = self.registry.state(agent)
                    if state in {"DISABLED", "UNAVAILABLE", "INCOMPATIBLE"}:
                        raise TaskStop(state.lower(), agent.upper() + " is " + state.lower() + ".")
                    package = self.registry.package(agent)
                    try:
                        package.verify()
                    except ValueError as exc:
                        self.registry.record(agent, "INCOMPATIBLE")
                        raise TaskStop("incompatible", str(exc)) from exc
                    budget.admit("activation")
                    scope = by_agent.get(agent)
                    context = prepare_context(agent, scope, reports, route.query)
                    selected_gateway = gateways.get(agent)
                    use_model = bool(selected_gateway and agent in model_agents)
                    if use_model:
                        context["use_model"] = True
                    online = bool(scope and scope.online)
                    tools = sorted(TOOLS[agent])
                    baseline = None
                    if agent == "quantum" and scope and scope.files:
                        baseline = re.search(r"\btrain (?:a )?(?:lightweight )?baseline (?:model )?(?:to predict|for) ([a-zA-Z_][a-zA-Z0-9_]{0,63})\b",route.query,re.I)
                    if baseline:
                        context = {"steps":[{"tool":"dataset_loader","inputs":{"dataset":"main","file":next(iter(scope.files))}},
                                            {"tool":"data_quality_auditor","inputs":{"dataset":"main"}},
                                            {"tool":"descriptive_statistics","inputs":{"dataset":"main"}},
                                            {"tool":"visualization_generator","inputs":{"dataset":"main","auto":True}},
                                            {"tool":"baseline_model_trainer","inputs":{"dataset":"main","target":baseline[1]}}]}
                        tools.append("baseline_model_trainer")
                    if design_brief is not None and agent == "muse":
                        context.update(mode="app", brief=design_brief, export="html", theme="dark")
                        tools.append("prototype_exporter")
                    objective = route.query
                    if len(route.agents) > 1:
                        focus = {"titan": "Assess the customer problem and commercial assumptions",
                                 "atlas": "Assess supplied costs and financial assumptions",
                                 "oracle": "Check the available evidence and identify gaps",
                                 "muse": "Check design and accessibility requirements", "forge": "Review implementation evidence",
                                 "athena": "Check the academic derivation and units", "quantum": "Check the statistical evidence",
                                 "sentinel": "Check defensive security and privacy boundaries", "chronos": "Order the tasks and dependencies",
                                 "nexus": "Review the supporting evidence, disagreements and decision assumptions"}
                        if agent in focus:
                            objective = (focus[agent] + " for this question. " + route.query)[:8000]
                    req = AgentRequest(parent + "-" + agent, agent, route.query, objective, context,
                                       [] if use_model or online else ["offline"], tools,
                                       max(.01, budget.deadline - time.monotonic()),
                                       limits.model_calls if use_model else 0,
                                       limits.output_tokens if use_model else 0)
                    emit("selected", agent, objective=req.objective[:320], depends_on=[r["agent_id"] for r in reports])
                    packet = {"request": req.wire(), "files": {k: base64.b64encode(v).decode() for k, v in
                              (scope.files if scope else {}).items()}, "grants": {"model": selected_gateway.model if use_model else None,
                              "online": online, "tool_calls": limits.tool_calls, "design_export": design_brief is not None and agent == "muse",
                              "baseline":bool(baseline)}}
                    if agent=="sentinel" and project_id:
                        packet["grants"]["specialist_tools"]={"muse":sorted(TOOLS["muse"] | {"prototype_exporter"})}
                    emit("context_prepared", agent, files=len(packet["files"]), online=online)

                    async def frame(kind, value):
                        budget.check()
                        if agent in self.registry.disabled:
                            raise TaskStop("disabled", "Specialist disabled during execution.")
                        if kind == "html" and agent == "muse" and design_brief is not None:
                            return artifact_sink(value)
                        if kind == "tool" and isinstance(value, str) and value in tools:
                            budget.admit("tool")
                            emit("tool", agent, name=value)
                            budget.check()
                            return True
                        if kind == "model" and use_model:
                            emit("model_requested", agent, model=selected_gateway.model)
                            call_start = time.monotonic()
                            try:
                                reply = await budget.model(selected_gateway, value)
                            except TaskStop as error:
                                emit("model_error", agent, model=selected_gateway.model, code=error.code, message=str(error)[:240])
                                unresolved.append({"agent":agent,"code":error.code,
                                                   "message":f"{agent.upper()} · {selected_gateway.model}: {error}"[:360]})
                                raise
                            emit("model_result", agent, model=selected_gateway.model,
                                 elapsed_ms=round((time.monotonic() - call_start) * 1000, 1),
                                 input_tokens=reply.get("input_tokens"), output_tokens=reply.get("output_tokens"))
                            return reply
                        raise TaskStop("permission_denied", "Worker requested an ungranted capability.")

                    kind, value = await worker(package, packet, frame)
                    budget.check()
                    if kind == "error":
                        self.registry.record(agent, value)
                        raise TaskStop(value.lower(), agent.upper() + " reported " + value + ".")
                    data = AgentResult.parse(value, req).data
                    data["granted_tools"] = tools
                    self.registry.record(agent, "AVAILABLE")
                    data["objective"] = req.objective
                    data["model"] = selected_gateway.model if use_model and data["usage"].get("model_calls") else None
                    data["elapsed_ms"] = round((time.monotonic() - tick) * 1000, 1)
                    results.append(data)
                    from .synthesis import visual_spec
                    try:
                        visual = visual_spec(data)
                    except (ValueError, KeyError, TypeError, AttributeError):
                        visual = None
                    proposal = None
                    if agent == "chronos" and data["status"] == "completed":
                        from .workflow import review_steps
                        for calc in data["calculations"]:
                            plan = calc.get("inputs", {}).get("host_plan")
                            if plan:
                                try:
                                    review_steps(plan)
                                    proposal = plan
                                except (ValueError, TypeError, KeyError):
                                    pass
                                break
                    emit("result", agent, status=data["status"], elapsed_ms=data["elapsed_ms"],
                         summary=data["summary"][:400], checks=len(data["verification"]),
                         sources=[s.get("name", s.get("id", "")) for s in data["sources"] if isinstance(s, dict)][:8],
                         visual=visual, proposal=proposal, objective=req.objective[:1000] if proposal else None)
            except TaskStop as exc:
                unresolved.append({"agent": agent, "code": exc.code, "message": str(exc)})
                emit("stopped", agent, code=exc.code)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
                from core.diag_log import redact
                reason = redact(str(exc))[:180] if isinstance(exc, ValueError) else type(exc).__name__
                unresolved.append({"agent": agent, "code": "invalid_response", "message": agent.upper()+" could not complete the request: "+reason})
                emit("failed", agent, error=type(exc).__name__)

        async def work():
            review = "nexus" in route.agents and len(route.agents) > 1
            await asyncio.gather(*(invoke(a, peer_reports if a == "nexus" else ()) for a in route.agents if a != "nexus" or not review))
            if review:
                shareable = [r for r in results if r["status"] in {"completed", "partial", "needs_clarification"} and not (by_agent.get(r["agent_id"]) and by_agent[r["agent_id"]].files)]
                if limits.review_rounds and shareable:
                    emit("review_requested", "nexus")
                    await invoke("nexus", tuple(sorted(shareable, key=lambda r: route.agents.index(r["agent_id"]))))
                else:
                    unresolved.append({"agent": "nexus", "code": "review_unavailable", "message": "Review needs findings and an available review round."})

        job = asyncio.create_task(work())
        try:
            while not job.done():
                budget.check()
                await asyncio.wait({job}, timeout=min(.05, max(.001, budget.deadline - time.monotonic())))
            await job
        except TaskStop as exc:
            unresolved.append({"agent": "jarvis", "code": exc.code, "message": str(exc)})
        finally:
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        results.sort(key=lambda r: route.agents.index(r["agent_id"]))
        status = "cancelled" if budget.cancel.is_set() else "partial" if unresolved else "completed"
        if status == "completed" and any(r["status"] != "completed" for r in results):
            status = results[0]["status"] if len(results) == 1 else "partial"
        elapsed = round((time.monotonic() - started) * 1000, 1)
        usage = budget.usage()
        emit(status, elapsed_ms=elapsed, usage=usage)
        return {"task_id": parent, "status": status, "results": results, "errors": unresolved,
                "usage": usage, "elapsed_ms": elapsed}


_default = None
_lock = threading.Lock()


def coordinator():
    global _default
    with _lock:
        if _default is None:
            _default = Coordinator()
        return _default
