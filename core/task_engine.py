"""
core/task_engine.py — General Task Execution Engine for Multi-Step Computer Use.

Runs a plan: each step is checked, run, observed, verified and, where that is safe, retried.

    * A step never runs before the steps it depends on have succeeded. With no dependencies given, a plan is strictly in order.
    * Read-only lookups that do not depend on each other may run side by side. Anything using the mouse, keyboard or a window never does.
    * A step parked behind a confirmation pauses the task, and the task continues from that step once the person answers.
    * Progress is written to disk after every step, so a task can be inspected or resumed after a crash or restart.
    * A step that might have sent something and was interrupted is never run again automatically.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from core import computer_observer
from core import confirm
from core import permissions
from core import tool_runtime
from core.operation_guard import exclusive, interruptible
from core.tool_result import ToolResult, Status, classify as classify_output, says_failed


def output_says_failed(output: str, tool: str = "") -> bool:
    """Did the tool itself report that the step did not happen? A step only counts as done when it did."""
    return says_failed(output, tool)


def required_params(tool_name: str) -> list[str]:
    """The parameters a registered tool cannot work without."""
    try:
        from core.tool_bus import BUS
        for d in BUS.declarations():
            if d.get("name") == tool_name:
                return list((d.get("parameters") or {}).get("required") or [])
    except Exception:
        pass
    return []


def infer_parameters(tool_name: str, description: str, goal: str) -> dict:
    """Voice models sometimes send a step with no parameters. Recover what the step plainly says."""
    text = (description or "").strip()
    if tool_name == "open_app":
        m = re.search(r"\b(?:open|launch|start)\s+(?:the\s+)?(.+?)(?:\s+(?:app|application|program))?[.!]?$", text, re.I)
        return {"app_name": m.group(1).strip()} if m else {}
    if tool_name == "ui_task":
        return {"goal": text} if text else {}
    if tool_name == "play_media":
        m = re.search(r"\bplay\s+[\"'“]?(.+?)[\"'”]?(?:\s+on\s+(spotify|youtube).*)?[.!]?$", text, re.I)
        return ({"query": m.group(1).strip(), **({"platform": m.group(2).lower()} if m.group(2) else {})}) if m else {}
    if tool_name == "send_message":
        for src in (text, goal or ""):
            m = re.search(r"\bsend\b.*?[\"'“‘](.+?)[\"'”’].*?\bto\s+(.+?)[.!]?$", src, re.I)
            if m:
                return {"message_text": m.group(1).strip(), "receiver": m.group(2).strip(), "platform": "WhatsApp"}
            m = re.search(r"\bsend\s+(?:him|her|them)\s+[\"'“‘]?(.+?)[\"'”’]?[.!]?$", src, re.I)
            n = re.search(r"\b(?:for|to)\s+[\"'“‘]?([A-Z][\w ]+?)[\"'”’]?(?:,| and\b| in\b)", goal or "")
            if m and n:
                return {"message_text": m.group(1).strip(), "receiver": n.group(1).strip(), "platform": "WhatsApp"}
    return {}


@dataclass
class TaskStep:
    step_id: int
    description: str
    tool_name: str
    parameters: dict[str, Any] = field(default_factory=dict)
    expected_window: Optional[str] = None
    expected_file: Optional[str] = None
    expected_url: Optional[str] = None
    requires_confirmation: bool = False
    confirmation_title: Optional[str] = None
    recovery_strategy: Optional[str] = None  # e.g. "broaden_search", "retry_focus", "fallback_shortcut"
    depends_on: Optional[list[int]] = None   # None: the step before it. []: nothing.
    condition: Optional[dict[str, Any]] = None
    on_failure: str = "stop"                 # stop | continue
    retries: int = 0
    timeout: Optional[float] = None


@dataclass
class StepResult:
    step_id: int
    tool_name: str
    description: str
    success: bool
    output: str
    observed_state: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    recovered: bool = False
    status: str = ""


class ExecutionContext:
    def __init__(self, goal: str = ""):
        self.goal = goal
        self.target_app: str = ""
        self.variables: dict[str, Any] = {}
        self.history: list[StepResult] = []
        self.current_step_index: int = 0
        self.active_window: Optional[str] = None
        self.last_result: str = ""

    def interpolate_params(self, params: dict[str, Any]) -> dict[str, Any]:
        """Replaces placeholders like {last_file}, {target_path}, {step_1} with context variables."""
        def replace(v):
            if isinstance(v, str):
                # A result is data: do not expand placeholders introduced by a result.
                return re.sub(r"\{([A-Za-z_][A-Za-z_0-9]*)\}",
                              lambda m: str(self.variables[m[1]]) if m[1] in self.variables else m[0], v)
            if isinstance(v, dict):
                return {k: replace(value) for k, value in v.items()}
            if isinstance(v, list):
                return [replace(value) for value in v]
            return v
        return replace(params)


# Step states kept on disk.
PENDING, RUNNING, DONE, FAILED, SKIPPED, BLOCKED, WAITING, UNKNOWN = ("pending", "running", "done", "failed", "skipped", "blocked", "waiting", "unknown")
_TERMINAL = {DONE, FAILED, SKIPPED, BLOCKED, UNKNOWN}
MAX_PARALLEL = 3
KEEP_CHECKPOINTS = 30


def _base() -> Path:
    return Path(__file__).resolve().parent.parent


CHECKPOINT_DIR = Path(os.environ.get("JARVIS_TASK_DIR") or _base() / "memory" / "tasks")


class _Run:
    def __init__(self, task_id: str, goal: str, steps: list[TaskStep], runner):
        self.id, self.goal, self.steps, self.runner = task_id, goal, steps, runner
        self.state: dict[int, str] = {s.step_id: PENDING for s in steps}
        self.results: dict[int, StepResult] = {}
        self.context = ExecutionContext(goal=goal)
        self.context.task_id = task_id               # for the Self-Healing Agent's ledger
        self.cancel = threading.Event()
        self.started = time.time()
        self.outcome: Optional[dict] = None
        self.lock = threading.Lock()

    def step(self, sid: int) -> TaskStep:
        return next(s for s in self.steps if s.step_id == sid)


def _coerce_ids(v) -> Optional[list[int]]:
    if v is None:
        return None
    out = []
    for x in (v if isinstance(v, (list, tuple)) else [v]):
        if type(x) is int or isinstance(x, str) and x.isdecimal():
            out.append(int(x))
        else:
            raise ValueError("dependencies must be step ids")
    return out


def parse_steps(steps: list) -> list[TaskStep]:
    if not isinstance(steps, list) or not steps:
        raise ValueError("the plan has no steps")
    parsed: list[TaskStep] = []
    for idx, s in enumerate(steps, 1):
        if isinstance(s, TaskStep):
            parsed.append(s)
        elif isinstance(s, dict):
            sid = s.get("step_id", s.get("id", idx))
            if not (type(sid) is int or isinstance(sid, str) and sid.isdecimal()):
                raise ValueError("step ids must be positive integers")
            parsed.append(TaskStep(
                step_id=int(sid),
                description=s.get("description", f"Step {idx}"),
                tool_name=s.get("tool_name") or s.get("tool") or s.get("action", ""),
                parameters=s.get("parameters", s.get("params", {})),
                expected_window=s.get("expected_window"),
                expected_file=s.get("expected_file"),
                expected_url=s.get("expected_url"),
                requires_confirmation=bool(s.get("requires_confirmation", False)),
                confirmation_title=s.get("confirmation_title"),
                recovery_strategy=s.get("recovery_strategy"),
                depends_on=_coerce_ids(s.get("depends_on")),
                condition=s.get("condition"),
                on_failure=s.get("on_failure") if s.get("on_failure") in ("stop", "continue") else "stop",
                retries=max(0, min(3, int(s.get("retries") or 0))),
                timeout=float(s["timeout"]) if s.get("timeout") else None,
            ))
        else:
            raise ValueError("a step is not an object")
    return parsed


def graph_problem(steps: list[TaskStep]) -> str:
    """'' when the plan can run; otherwise what is wrong with it."""
    ids = [s.step_id for s in steps]
    if any(type(sid) is not int or sid <= 0 for sid in ids):
        return "step ids must be positive integers"
    if len(set(ids)) != len(ids):
        return "two steps have the same id"
    known = set(ids)
    deps = {}
    for s in steps:
        if not isinstance(s.parameters, dict):
            return f"step {s.step_id} has invalid parameters"
        if s.depends_on is not None and (not isinstance(s.depends_on, list) or any(type(d) is not int for d in s.depends_on)):
            return f"step {s.step_id} has invalid dependencies"
        condition = s.condition
        if condition is not None:
            if (not isinstance(condition, dict) or type(condition.get("step")) is not int
                    or not set(condition) <= {"step", "contains", "not_contains", "status"}
                    or not (set(condition) - {"step"})
                    or any(not isinstance(v, str) or not v.strip() for k, v in condition.items() if k != "step")):
                return f"step {s.step_id} has an invalid condition"
        deps[s.step_id] = set(s.depends_on or []) | _result_dependencies(s)
    for sid, ds in deps.items():
        missing = ds - known
        if missing:
            return f"step {sid} depends on a step that does not exist ({sorted(missing)[0]})"
    left = dict(deps)
    while left:
        free = [k for k, v in left.items() if not (v & set(left))]
        if not free:
            return "the steps depend on each other in a circle"
        for k in free:
            left.pop(k)
    return ""


def _result_dependencies(step: TaskStep) -> set[int]:
    """A condition or result placeholder also requires its producer to finish."""
    def refs(value):
        if isinstance(value, str):
            return {int(sid) for sid in re.findall(r"\{step_(\d+)\}", value)}
        if isinstance(value, dict):
            return set().union(*(refs(v) for v in value.values()))
        if isinstance(value, list):
            return set().union(*(refs(v) for v in value))
        return set()
    found = refs(step.parameters)
    if step.condition:
        found.add(step.condition["step"])
    return found


def _apply_default_order(steps: list[TaskStep]) -> None:
    """A plan that says nothing about dependencies is a strict sequence; one that says something is taken at its word."""
    if any(s.depends_on is not None for s in steps):
        for s in steps:
            s.depends_on = s.depends_on or []
    else:
        for prev, s in zip([None] + steps[:-1], steps):
            s.depends_on = [prev.step_id] if prev else []
    for s in steps:
        s.depends_on = sorted(set(s.depends_on) | _result_dependencies(s))


class TaskExecutionEngine:
    def __init__(self, action_runner: Optional[Callable[[str, dict], str]] = None, logger: Optional[Callable[[str], None]] = None):
        self.action_runner = action_runner
        self.logger = logger or print
        self.progress: Optional[Callable[[str], None]] = None
        self._runs: dict[str, _Run] = {}
        self._lock = threading.Lock()

    def _log(self, msg: str):
        self.logger(f"[TaskEngine] {msg}")

    def _say_progress(self, msg: str) -> None:
        if self.progress:
            try:
                self.progress(msg)
            except Exception:
                pass

    # ── one step ────────────────────────────────────────────────────────────
    def execute_step(
        self,
        step: TaskStep,
        context: ExecutionContext,
        runner: Optional[Callable[[str, dict], str]] = None,
        cancel: Optional[threading.Event] = None,
        continuation=None,
    ) -> StepResult:
        run_fn = runner or self.action_runner
        if run_fn is None:
            return StepResult(step.step_id, step.tool_name, step.description, False, "", error="No action runner available to execute tool.", status=Status.FAILED.value)

        interpolated_params = context.interpolate_params(step.parameters)
        needed = required_params(step.tool_name)
        if needed and any(not interpolated_params.get(k) for k in needed):
            interpolated_params = {**infer_parameters(step.tool_name, step.description, context.goal), **interpolated_params}
        self._log(f">> Step {step.step_id}: {step.description} via [{step.tool_name}]")
        missing = permissions.missing_required(step.tool_name, needed, interpolated_params)
        if missing and step.tool_name == "send_message":
            missing = [k for k in needed if not interpolated_params.get(k)]
        if missing:
            res = StepResult(step_id=step.step_id, tool_name=step.tool_name, description=step.description, success=False, output="",
                             error=(f"This step was NOT run because it has no {', '.join(missing)}. Call {step.tool_name} directly with "
                                    "those values instead of task_executor."), status=Status.FAILED.value)
            context.history.append(res)
            return res

        # The model may ask for a confirmation on a step. A Level 3 tool gets one from the runtime or from its own code whether asked or not.
        level, _why = permissions.classify(step.tool_name, interpolated_params)
        if step.requires_confirmation and level != permissions.Level.EXTERNAL and confirm.asks():
            title = step.confirmation_title or f"Perform {step.tool_name} for step '{step.description}'?"
            gate_msg = confirm.request(
                key=f"{getattr(context, 'task_id', '')}_step_{step.step_id}_{step.tool_name}",
                title=title,
                detail=f"Action: {step.tool_name}\nParameters: {json.dumps(interpolated_params, indent=2, default=str)}",
                run=lambda: run_fn(step.tool_name, interpolated_params),
                on_done=continuation, cancelled=cancel.is_set if cancel is not None else None,
            )
            parked = "[CONFIRMATION_PENDING]" in gate_msg
            res = StepResult(step.step_id, step.tool_name, step.description, False, gate_msg, observed_state={"confirmation_pending": parked},
                             error="" if parked else gate_msg, status=(Status.CONFIRMATION_REQUIRED if parked else Status.FAILED).value)
            context.history.append(res)
            return res

        # 1. Execute action
        limit = float(step.timeout or tool_runtime.timeout_for(step.tool_name))
        timed_out = False
        box: dict[str, Any] = {}

        task_id = getattr(context, "task_id", "") or ""

        stopped = threading.Event()

        def work():
            confirm.set_continuation(continuation, lambda: stopped.is_set() or (cancel and cancel.is_set()))
            try:                                   # the Self-Healing Agent's ledger and stop button follow this step
                from core.self_healing.recovery_manager import context as _sh_context
                _sh_context(task_id, str(step.step_id), cancel)
            except Exception:
                pass
            try:
                with exclusive(step.tool_name not in tool_runtime.PARALLEL_SAFE and step.tool_name not in {"task_executor", "prime_review"}), interruptible(stopped):
                    if stopped.is_set() or (cancel and cancel.is_set()):
                        box["out"] = "Cancelled before dispatch."
                    else:
                        box["out"] = run_fn(step.tool_name, interpolated_params)
            except BlockingIOError as exc:
                box["out"] = ToolResult(step.tool_name, Status.VERIFICATION_REQUIRED, str(exc))
            except Exception as e:
                box["out"] = f"Execution error: {e}"
            finally:
                confirm.set_continuation(None)

        worker = threading.Thread(target=work, daemon=True, name=f"task-step-{step.step_id}")
        worker.start()
        end = time.monotonic() + limit
        while worker.is_alive():
            worker.join(0.05)
            if cancel is not None and cancel.is_set() and worker.is_alive():
                stopped.set()
                res = StepResult(step.step_id, step.tool_name, step.description, False, "Stopped on request while this step was running; it may have partly happened.",
                                 observed_state={"outcome_unknown": True}, error="Cancelled during this step.", status=Status.CANCELLED.value)
                context.history.append(res)
                return res
            if time.monotonic() > end and worker.is_alive():
                timed_out = True
                break
        if timed_out:
            stopped.set()
            res = StepResult(step.step_id, step.tool_name, step.description, False,
                             f"The step did not finish within {limit:g} seconds. Its outcome is unknown.",
                             observed_state={"outcome_unknown": True}, error="Timed out.", status=Status.TIMED_OUT.value)
            context.history.append(res)
            return res
        result = ToolResult.from_output(step.tool_name, box.get("out"))
        output, status = result.output, result.status

        if status == Status.CONFIRMATION_REQUIRED:
            res = StepResult(step.step_id, step.tool_name, step.description, False, output, observed_state={"confirmation_pending": True}, status=status.value)
            context.history.append(res)
            return res

        # 2. Observe post-state (only when something on the desktop could have changed or a check needs it)
        needs_look = step.tool_name in tool_runtime.UI_TOOLS or step.expected_window
        obs: dict[str, Any] = {}
        active_w = None
        if needs_look:
            time.sleep(0.3)
            obs = computer_observer.take_observation_snapshot()
            active_w = obs.get("active_window")
            context.active_window = active_w.get("title") if active_w else None
        context.last_result = output

        # 3. Verify against expectations
        verified = True
        err_msg = ""
        recovered = False

        if step.expected_window:
            matched = False
            if active_w and step.expected_window.lower() in active_w.get("title", "").lower():
                matched = True
            else:
                found = computer_observer.find_window(step.expected_window)
                if found:
                    computer_observer.activate_window(found.hwnd)
                    matched = True

            if not matched:
                wait_w = computer_observer.wait_for_window(step.expected_window, timeout=3.0)
                if wait_w:
                    computer_observer.activate_window(wait_w.hwnd)
                    matched = True
                    recovered = True

            if not matched:
                verified = False
                err_msg = f"Expected window matching '{step.expected_window}' not found or active."

        if verified and step.expected_file:
            target_f = Path(step.expected_file).expanduser().resolve()
            if not target_f.exists():
                if not target_f.is_absolute():
                    alt = Path.home() / target_f.name
                    if alt.exists():
                        target_f = alt
                        recovered = True
                        context.variables["last_file"] = str(target_f)

            if target_f.exists():
                context.variables["last_file"] = str(target_f)
            else:
                verified = False
                err_msg = f"Expected file '{step.expected_file}' not found on disk."

        if verified and step.expected_url:
            verified, err_msg = self._url_matches(step.expected_url, output)

        if needs_look:
            dialog = computer_observer.detect_dialog_or_error()
            if dialog:
                self._log(f"[!] Dialog detected: {dialog.get('title')} -- {dialog.get('message')}")
                obs["active_dialog"] = dialog

        self._capture_variables(step, output, context)
        if not verified and status == Status.SUCCESS:
            status = Status.FAILED
        step_res = StepResult(
            step_id=step.step_id,
            tool_name=step.tool_name,
            description=step.description,
            success=status == Status.SUCCESS,
            output=output,
            observed_state=obs,
            error=err_msg or ("The step ran out of time." if timed_out else ""),
            recovered=recovered,
            status=status.value,
        )
        context.history.append(step_res)
        return step_res

    @staticmethod
    def _url_matches(expected: str, output: str) -> tuple[bool, str]:
        if expected.lower() in (output or "").lower():
            return True, ""
        try:
            from actions import browser_control as bc
            if bc._registry.has():
                sess = bc._registry.get()
                current = sess.run(sess.get_url())
                if expected.lower() in str(current).lower():
                    return True, ""
                return False, f"Expected the page {expected}, but the browser is on {current}."
        except Exception:
            pass
        return False, f"I could not confirm that the browser reached {expected}."

    @staticmethod
    def _capture_variables(step: TaskStep, output: str, context: ExecutionContext) -> None:
        context.variables[f"step_{step.step_id}"] = output[:2000]
        if "Created folder:" in output:
            m = re.search(r"Created folder:\s*(.*)", output)
            if m:
                context.variables["created_folder"] = m.group(1).strip()
        if "Created file:" in output:
            m = re.search(r"Created file:\s*(.*)", output)
            if m:
                context.variables["created_file"] = m.group(1).strip()
        if "Found" in output and "files:" in output:
            for line in output.splitlines():
                if "•" in line or "-" in line:
                    context.variables["found_item"] = line.split("•")[-1].strip()
                    break

    # ── a whole plan ────────────────────────────────────────────────────────
    def run_workflow(
        self,
        steps: list[TaskStep | dict[str, Any]],
        goal: str = "",
        runner: Optional[Callable[[str, dict], str]] = None,
        task_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Executes a multi-step plan with observation, error recovery, and verification."""
        run_fn = runner or self.action_runner
        try:
            parsed = parse_steps(steps)
            self._log(f"Starting workflow ({len(parsed)} steps) for goal: '{goal}'")
            problem = graph_problem(parsed)
        except (TypeError, ValueError, OverflowError) as exc:
            problem = f"invalid task plan ({exc})"
        if problem:
            return {"goal": goal, "completed": False, "status": "FAILED", "failed_step": 0, "failed_tool": "", "error": problem,
                    "summary": f"The plan was not started: {problem}.", "history": []}
        _apply_default_order(parsed)
        problem = graph_problem(parsed)
        if problem:
            return {"goal": goal, "completed": False, "status": "FAILED", "failed_step": 0, "failed_tool": "", "error": problem,
                    "summary": f"The plan was not started: {problem}.", "history": []}
        run = _Run(task_id or uuid.uuid4().hex[:10], goal, parsed, run_fn)
        with self._lock:
            self._runs[run.id] = run
        return self._drive(run)

    def _condition_holds(self, run: _Run, cond: dict) -> bool:
        try:
            ref = run.results.get(int(cond.get("step")))
        except (TypeError, ValueError):
            return False
        if ref is None:
            return False
        text = (ref.output or "").lower()
        if "contains" in cond and str(cond["contains"]).lower() not in text:
            return False
        if "not_contains" in cond and str(cond["not_contains"]).lower() in text:
            return False
        if "status" in cond and str(cond["status"]).lower() != ref.status.lower():
            return False
        return True

    def _ready(self, run: _Run) -> list[TaskStep]:
        ready = []
        for s in run.steps:
            if run.state[s.step_id] != PENDING:
                continue
            bad = False
            waiting = False
            for d in s.depends_on or []:
                st, dep = run.state[d], run.step(d)
                if st in (FAILED, UNKNOWN) and dep.on_failure != "continue":
                    bad = True
                elif st == BLOCKED:
                    bad = True
                elif st == SKIPPED:
                    bad = bad or s.condition is None
                elif st not in _TERMINAL:
                    waiting = True
            if bad:
                run.state[s.step_id] = BLOCKED
                self._log(f"Step {s.step_id} not run: a step it depends on did not succeed.")
                return self._ready(run)
            if not waiting:
                if s.condition and not self._condition_holds(run, s.condition):
                    run.state[s.step_id] = SKIPPED
                    self._log(f"Step {s.step_id} skipped: its condition was not met.")
                    return self._ready(run)
                ready.append(s)
        return ready

    def _one_step(self, run: _Run, s: TaskStep) -> StepResult:
        from core.presentation import task_event
        task_event(run.id, goal=run.goal, total=len(run.steps), step=s.description[:180],
                   app=str(s.expected_window or "")[:100], status="RUNNING", verification="Pending")
        level, _ = permissions.classify(s.tool_name, run.context.interpolate_params(s.parameters))

        def resumed(accepted: bool, text: str) -> None:
            self._after_confirmation(run, s, accepted, text)

        attempt = 0
        while True:
            res = self.execute_step(s, run.context, runner=run.runner, cancel=run.cancel, continuation=resumed)
            # Only something that cannot have reached the outside world is tried again.
            if (res.status == Status.FAILED.value and attempt < s.retries and level != permissions.Level.EXTERNAL
                    and not run.cancel.is_set()):
                attempt += 1
                self._log(f"Step {s.step_id} failed; retry {attempt} of {s.retries}.")
                time.sleep(0.4 * attempt)
                continue
            return res

    def _record(self, run: _Run, s: TaskStep, res: StepResult) -> None:
        with run.lock:
            run.results[s.step_id] = res
            if res.status == Status.CONFIRMATION_REQUIRED.value:
                run.state[s.step_id] = WAITING
            elif res.status == Status.SUCCESS.value:
                run.state[s.step_id] = DONE
            elif res.status == Status.VERIFICATION_REQUIRED.value or res.observed_state.get("outcome_unknown"):
                run.state[s.step_id] = UNKNOWN
            else:
                run.state[s.step_id] = FAILED
        self._checkpoint(run)
        from core.presentation import task_event
        task_event(run.id, finished=sum(v == DONE for v in run.state.values()),
                   status="WAITING_CONFIRMATION" if run.state[s.step_id] == WAITING else "RUNNING",
                   app=str((res.observed_state.get("active_window") or {}).get("process_name") or s.expected_window or "")[:100],
                   verification="Passed" if res.success else str(res.status).replace("_", " ").title())
        self._say_progress(f"Step {s.step_id}/{len(run.steps)}: {s.description} - {res.status}")

    def _drive(self, run: _Run) -> dict[str, Any]:
        while True:
            if run.cancel.is_set():
                for s in run.steps:
                    if run.state[s.step_id] == PENDING:
                        run.state[s.step_id] = BLOCKED
                return self._finish(run, "CANCELLED")
            if any(v == WAITING for v in run.state.values()):
                return self._finish(run, "CONFIRMATION_PENDING")
            ready = self._ready(run)
            if not ready:
                if any(v == WAITING for v in run.state.values()):
                    return self._finish(run, "CONFIRMATION_PENDING")
                return self._finish(run, None)
            safe = [s for s in ready if s.tool_name in tool_runtime.PARALLEL_SAFE and not s.requires_confirmation]
            if len(safe) >= 2:
                batch = safe[:MAX_PARALLEL]
                with concurrent.futures.ThreadPoolExecutor(max_workers=len(batch), thread_name_prefix="task-par") as ex:
                    for s in batch:
                        run.state[s.step_id] = RUNNING
                    self._checkpoint(run)
                    for s, res in zip(batch, ex.map(lambda st: self._one_step(run, st), batch)):
                        self._record(run, s, res)
                continue
            s = ready[0]
            run.context.current_step_index = s.step_id
            run.state[s.step_id] = RUNNING
            self._checkpoint(run)
            self._record(run, s, self._one_step(run, s))

    def _after_confirmation(self, run: _Run, s: TaskStep, accepted: bool, text: str) -> None:
        """The person answered. Continue with the plan on this worker thread and tell them how the whole job ended."""
        status, _ = classify_output(text, s.tool_name)
        if not accepted:
            res = StepResult(s.step_id, s.tool_name, s.description, False, text, error="The user did not confirm this step.", status=Status.CANCELLED.value)
            run.state[s.step_id] = FAILED
        else:
            res = StepResult(s.step_id, s.tool_name, s.description, status == Status.SUCCESS, text, status=status.value)
            run.state[s.step_id] = {Status.SUCCESS: DONE, Status.VERIFICATION_REQUIRED: UNKNOWN}.get(status, FAILED)
            self._capture_variables(s, text, run.context)
        run.results[s.step_id] = res
        run.context.history = [h for h in run.context.history if h.step_id != s.step_id] + [res]
        self._checkpoint(run)
        out = self._drive(run)
        if out["status"] != "CONFIRMATION_PENDING":
            confirm.report(run.goal or "Task", out.get("completed", False), out.get("summary", ""))

    def _finish(self, run: _Run, forced: Optional[str]) -> dict[str, Any]:
        steps, state, history = run.steps, run.state, [r.__dict__ for r in run.context.history]
        goal = run.goal
        if forced == "CONFIRMATION_PENDING":
            sid = next(k for k, v in state.items() if v == WAITING)
            self._checkpoint(run)
            run.outcome = {"goal": goal, "task_id": run.id, "completed": False, "status": "CONFIRMATION_PENDING", "current_step": sid,
                           "message": run.results[sid].output if sid in run.results else "Waiting for confirmation.", "history": history}
            return run.outcome
        done = [s for s in steps if state[s.step_id] == DONE]
        bad = [s for s in steps if state[s.step_id] in (FAILED, UNKNOWN)]
        blocked = [s for s in steps if state[s.step_id] == BLOCKED]
        skipped = [s for s in steps if state[s.step_id] == SKIPPED]
        if forced == "CANCELLED":
            out = {"goal": goal, "task_id": run.id, "completed": False, "status": "CANCELLED", "steps_completed": len(done), "history": history,
                   "summary": f"Stopped on request after {len(done)} of {len(steps)} steps."}
        elif not bad and not blocked:
            summary = f"Workflow completed successfully ({len(done)} steps executed and verified)." + (f" {len(skipped)} skipped because their condition was not met." if skipped else "")
            shown = {k: v for k, v in run.context.variables.items() if not re.fullmatch(r"step_\d+", k)}
            if shown:
                summary += f" Context state: {', '.join(f'{k}={v}' for k, v in shown.items())}."
            out = {"goal": goal, "task_id": run.id, "completed": True, "status": "COMPLETED", "summary": summary, "steps_completed": len(done), "history": history}
        else:
            first = (bad or blocked)[0]
            r = run.results.get(first.step_id)
            reason = (r.error or r.output) if r else "a step it depends on did not succeed"
            status = "VERIFICATION_REQUIRED" if state[first.step_id] == UNKNOWN else ("PARTIAL" if done and len(done) + len(skipped) + len(bad) == len(steps) and not blocked else "FAILED")
            summary = f"Workflow halted at step {first.step_id}: '{first.description}'. Reason: {reason}"
            if r is not None and r.status == Status.NEEDS_INPUT.value:          # the step is asking the user something, e.g. which of three files
                status, summary = "NEEDS_INPUT", r.output
            if done:
                summary += f" Completed before that: {', '.join(str(s.step_id) for s in done)}."
            if blocked:
                summary += f" Not run because of it: {', '.join(str(s.step_id) for s in blocked)}."
            out = {"goal": goal, "task_id": run.id, "completed": False, "status": status, "failed_step": first.step_id, "failed_tool": first.tool_name,
                   "error": (r.error if r else "") or "Unknown failure", "summary": summary, "steps_completed": len(done), "history": history}
        run.outcome = out
        from core.presentation import task_event
        task_event(run.id, status=str(out["status"]), finished=len(done))
        if out["completed"]:
            self._forget_checkpoint(run.id)
        else:
            self._checkpoint(run)
        return out

    # ── checkpoints, resume, cancel, status ─────────────────────────────────
    def _checkpoint(self, run: _Run) -> None:
        try:
            CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
            data = {"id": run.id, "goal": run.goal, "started": run.started, "updated": time.time(), "state": {str(k): v for k, v in run.state.items()},
                    "variables": run.context.variables,
                    "steps": [{"step_id": s.step_id, "description": s.description, "tool_name": s.tool_name, "parameters": s.parameters,
                               "expected_window": s.expected_window, "expected_file": s.expected_file, "expected_url": s.expected_url,
                               "requires_confirmation": s.requires_confirmation, "depends_on": s.depends_on, "condition": s.condition,
                               "on_failure": s.on_failure, "retries": s.retries, "timeout": s.timeout} for s in run.steps],
                    "results": {str(k): {"output": v.output[:1500], "status": v.status, "error": v.error} for k, v in run.results.items()}}
            path = CHECKPOINT_DIR / f"{run.id}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
            os.replace(tmp, path)
            self._prune()
        except Exception as e:
            print(f"[TaskEngine] checkpoint not saved: {e}")

    @staticmethod
    def _prune() -> None:
        files = sorted(CHECKPOINT_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[KEEP_CHECKPOINTS:]:
            old.unlink(missing_ok=True)

    @staticmethod
    def _forget_checkpoint(task_id: str) -> None:
        try:
            (CHECKPOINT_DIR / f"{task_id}.json").unlink(missing_ok=True)
        except Exception:
            pass

    def list_tasks(self) -> list[dict]:
        out = []
        for p in sorted(CHECKPOINT_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True) if CHECKPOINT_DIR.exists() else []:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                states = list(d["state"].values())
                out.append({"id": d["id"], "goal": d.get("goal", ""), "done": states.count(DONE), "total": len(states), "states": d["state"]})
            except Exception:
                continue
        return out

    def status(self, task_id: str) -> Optional[dict]:
        return next((t for t in self.list_tasks() if t["id"] == task_id), None)

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            run = self._runs.get(task_id)
        if run is not None:
            run.cancel.set()
            from core.presentation import task_event
            task_event(run.id, status="STOP_REQUESTED")
            return True
        if (CHECKPOINT_DIR / f"{task_id}.json").exists():
            self._forget_checkpoint(task_id)
            return True
        return False

    def resume(self, task_id: str, runner: Optional[Callable[[str, dict], str]] = None) -> dict[str, Any]:
        """Continue an interrupted task from its last checkpoint.

        A step that was running when the task stopped may or may not have happened. Only reads may run again;
        one that could have sent something is left for the person, because sending it twice is worse than stopping."""
        path = CHECKPOINT_DIR / f"{task_id}.json"
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {"goal": "", "completed": False, "status": "FAILED", "error": "no such task", "summary": f"There is no saved task called {task_id}.", "history": []}
        try:
            steps = parse_steps(d["steps"])
            problem = graph_problem(steps)
            if not problem:
                _apply_default_order(steps)
                problem = graph_problem(steps)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            problem = f"invalid saved plan ({exc})"
        if problem:
            return {"goal": d.get("goal", ""), "completed": False, "status": "FAILED", "error": problem,
                    "summary": f"The saved plan was not resumed: {problem}.", "history": []}
        run = _Run(task_id, d.get("goal", ""), steps, runner or self.action_runner)
        run.context.variables = dict(d.get("variables") or {})
        for s in steps:
            st = d["state"].get(str(s.step_id), PENDING)
            level, _ = permissions.classify(s.tool_name, run.context.interpolate_params(s.parameters))
            if st == RUNNING and level >= permissions.Level.MODIFY:
                st = UNKNOWN
                run.results[s.step_id] = StepResult(s.step_id, s.tool_name, s.description, False, "", error="This step was running when the task stopped. I cannot tell whether it went through, so I did not repeat it. Please check.",
                                                    status=Status.VERIFICATION_REQUIRED.value)
            elif st in (RUNNING, WAITING):
                st = PENDING
            elif st in (BLOCKED, FAILED) and not (st == FAILED and level == permissions.Level.EXTERNAL):
                st = PENDING
            run.state[s.step_id] = st
            saved = (d.get("results") or {}).get(str(s.step_id))
            if saved and st in (DONE, SKIPPED):
                run.results[s.step_id] = StepResult(s.step_id, s.tool_name, s.description, st == DONE, saved.get("output", ""), status=saved.get("status", ""))
        with self._lock:
            self._runs[task_id] = run
        return self._drive(run)


# Singleton engine instance
_engine = TaskExecutionEngine()


def get_task_engine() -> TaskExecutionEngine:
    return _engine
