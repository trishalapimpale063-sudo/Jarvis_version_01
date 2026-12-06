"""Background desktop projects. The existing task engine schedules all project stages."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid
import psutil

from core.diag_log import redact
from core.task_engine import TaskStep, get_task_engine
from .artifacts import atomic, checked, publish
from .router import wants_ui, PREFIX, PROJECT_LIST, Route, project_route
from .registry import VERSIONS
from .runtime import coordinator, snapshot, snapshots
from .sdk import Limits
from .synthesis import answer

ACTIVE = {"QUEUED", "PLANNING", "RUNNING", "VERIFYING"}
ID = r"[0-9a-f]{12}"


class Projects:
    def __init__(self, root=None, host=None, concurrency=3):
        self.root = Path(
            root or Path(__file__).resolve().parents[2] / "memory" / "prime-projects"
        ).absolute()
        if self.root.resolve() != self.root:
            raise ValueError("Redirected project folder")
        self.root.mkdir(parents=True, exist_ok=True)
        self.host = host or coordinator()
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(
            max_workers=max(1, min(concurrency, 3)), thread_name_prefix="prime-project"
        )
        self.tokens = {}
        self.rows = {}
        for p in self.root.glob("*/state.json"):
            if p.resolve() != p or not re.fullmatch(ID, p.parent.name):
                continue
            try:
                row = json.loads(p.read_text(encoding="utf-8"))
                if row["id"] != p.parent.name:
                    continue
                self.rows[row["id"]] = row
                try:
                    owner = psutil.Process(row.get("pid", 0))
                    alive = owner.create_time() == row.get("pid_time")
                except (psutil.Error, ValueError):
                    alive = False
                if row["status"] in ACTIVE and not alive:
                    self.save(row, status="RECOVERY_REQUIRED")
            except (OSError, ValueError, KeyError):
                continue

    def save(self, row, **updates):
        with self.lock:
            row.update(updates, updated=time.time())
            atomic(
                self.root / row["id"] / "state.json",
                json.dumps(row, ensure_ascii=True).encode(),
            )

    def submit(self, route, scope=None, notify=None, *, duration_seconds=None):
        with self.lock:
            if duration_seconds is not None and (
                type(duration_seconds) is not int or not 1 <= duration_seconds <= 1800
            ):
                raise ValueError("Choose a project time allowance of up to 30 minutes")
            if len(self.tokens) >= 12:
                raise ValueError("The project queue is full")
            if scope and scope.agent_id not in route.agents:
                raise ValueError("The selected file belongs to another specialist")
            if (
                not route.agents
                or len(set(route.agents)) != len(route.agents)
                or any(a not in VERSIONS for a in route.agents)
            ):
                raise ValueError("Select a recognized specialist")
            if scope and scope.online:
                from core import egress
                if egress.blocks_cloud():
                    raise ValueError("Local-only mode is on, so online research is switched off.")
            if scope and scope.online and (scope.agent_id != "oracle" or scope.files):
                raise ValueError(
                    "Public research requires a separate ORACLE text objective"
                )
            ident = uuid.uuid4().hex[:12]
            folder = self.root / ident
            folder.mkdir()
            row = {
                "id": ident,
                "objective": redact(route.query),
                "agents": list(route.agents),
                "status": "QUEUED",
                "created": time.time(),
                "stages": {},
                "artifacts": {},
                "scope_agent": scope.agent_id if scope else None,
                "private": bool(scope and scope.files),
                "external": bool(scope and scope.online),
                "model_spent": 0,
                "input_spent": 0,
                "output_spent": 0,
                "model_limit": min(6, len(route.agents) * 2),
                "input_limit": 32000,
                "output_limit": 4096,
                "spent": 0,
                "tool_spent": 0,
                "deadline_seconds": duration_seconds
                or min(300, 100 + 45 * len(route.agents)),
                "tool_limit": 120,
                "activation_limit": len(route.agents) + 2,
                "elapsed": 0.0,
                "events": [],
            }
            self.rows[ident] = row
            self.save(row)
            self.launch(row, scope, notify)
            return ident

    def launch(self, row, scope, notify):
        token = threading.Event()
        self.save(row, pid=os.getpid(), pid_time=psutil.Process().create_time())
        self.tokens[row["id"]] = token
        self.pool.submit(self.work, row, scope, token, notify)

    def resume(self, ident, notify=None):
        with self.lock:
            row = self.rows[ident]
            if row["status"] != "RECOVERY_REQUIRED" or ident in self.tokens:
                raise ValueError("Only interrupted projects can resume")
            if len(self.tokens) >= 12:
                raise ValueError("The project queue is full")
            if row["private"]:
                raise ValueError("Start a new task and reselect the private file")
            if row.get("external") or row.get("uncertain_model"):
                raise ValueError(
                    "This task needs fresh authorization before repeating an external or interrupted model operation"
                )
            if not all(
                checked(self.root / ident, a) for a in row["artifacts"].values()
            ):
                raise ValueError("A saved artifact changed. Start a new project.")
            self.save(row, status="QUEUED")
            self.launch(row, None, notify)

    def cancel(self, ident):
        with self.lock:
            token = self.tokens.get(ident)
            if not token:
                return False
            token.set()
            get_task_engine().cancel(ident)
            return True

    def list(self):
        with self.lock:
            return sorted(
                (
                    dict(
                        id=r["id"],
                        objective=r["objective"],
                        status=r["status"],
                        updated=r["updated"],
                    )
                    for r in self.rows.values()
                ),
                key=lambda r: r["updated"],
                reverse=True,
            )

    def describe(self, ident):
        with self.lock:
            row = self.rows[ident]
            folder = self.root / ident
            lines = [f"Task {ident} · {row['status']}", row["objective"]]
            elapsed = row["elapsed"]
            if ident in self.tokens and row["events"]:
                elapsed += max(0, time.time() - row["events"][-1]["at"])
            lines.append(
                f"Run time {elapsed:.1f} s of {row['deadline_seconds']} s · Tools {row['tool_spent']}/{row['tool_limit']}"
            )
            lines.append("Assigned: " + ", ".join(a.upper() for a in row["agents"]))
            if row.get("approval") and row["approval"]["expires"] >= time.time():
                lines.append("Copy approval pending for " + row["approval"]["file"])
            if row.get("reason"):
                lines.append(row["reason"])
            lines.append(
                "Stages completed: "
                + str(len(row["stages"]))
                + "/"
                + str(len(row["agents"]))
            )
            for name, state in row["stages"].items():
                lines.append(name.upper() + " · " + state)
            if row["events"]:
                lines.append("Latest event: " + row["events"][-1]["stage"])
            for name in ("interface.html", "report.md", "chart.json"):
                receipt = row["artifacts"].get(name)
                if receipt and checked(folder, receipt):
                    lines.append(str(folder / name))
            return "\n".join(lines)

    def request_copy(self, ident, name, destination):
        with self.lock:
            row = self.rows[ident]
            folder = self.root / ident
            record = row["artifacts"].get(name)
            target = Path(destination).absolute()
            if (
                not record
                or not checked(folder, record)
                or name not in {"interface.html", "report.md"}
                or target.suffix.lower() != Path(name).suffix
                or target.resolve() != target
                or target.exists()
            ):
                raise ValueError(
                    "Select an unused destination with the matching extension"
                )
            request = {
                "task": ident,
                "file": name,
                "path": str(target),
                "digest": record["sha256"],
                "expires": time.time() + 120,
                "nonce": uuid.uuid4().hex,
            }
            self.save(row, approval=request)
            return request.copy()

    def resolve_copy(self, ident, nonce, approved):
        import shutil

        with self.lock:
            row = self.rows[ident]
            request = row.get("approval")
            if not request or request["nonce"] != nonce or request["task"] != ident:
                raise ValueError("Approval does not match this task")
            self.save(row, approval=None)
            if not approved:
                return
            name = request["file"]
            source = self.root / ident / name
            target = Path(request["path"])
            receipt = row["artifacts"][name]
            if (
                time.time() > request["expires"]
                or receipt["sha256"] != request["digest"]
                or not checked(source.parent, receipt)
                or target.resolve() != target
            ):
                raise ValueError("The approval expired or the selected file changed")
            # An independently created destination wins the race. Never overwrite it.
            with target.open("xb") as dest, source.open("rb") as data:
                try:
                    shutil.copyfileobj(data, dest)
                    dest.flush()
                    os.fsync(dest.fileno())
                except OSError:
                    dest.close()
                    target.unlink(missing_ok=True)
                    raise

    def work(self, row, scope, token, notify):
        ident = row["id"]
        folder = self.root / ident
        started = time.monotonic()
        prior = row["elapsed"]
        end = started + max(0, row["deadline_seconds"] - prior)
        results = {}
        ui_build = wants_ui(row["objective"])

        def event(stage):
            row["events"].append({"stage": stage, "at": time.time()})
            self.save(row, elapsed=round(prior + time.monotonic() - started, 3))

        def verify_active():
            if token.is_set() or time.monotonic() >= end:
                raise ValueError(
                    "Task cancelled"
                    if token.is_set()
                    else "Project time budget exhausted"
                )

        def put(name, raw, producer):
            verify_active()
            receipt = publish(folder, name, raw, producer)
            row["artifacts"][name] = receipt
            self.save(row)
            return receipt

        def run_stage(tool, args):
            verify_active()
            sid = args.get("stage")
            if (
                tool != "prime_review"
                or type(sid) is not int
                or not 1 <= sid <= len(row["agents"]) + 1
            ):
                raise ValueError("Unapproved project stage")
            if sid == len(row["agents"]) + 1:
                self.save(row, status="VERIFYING")
                event("verify")
                lines = ["# " + row["objective"], "Task " + ident]
                for name in row["agents"]:
                    packet = results[name]
                    lines.extend(["## " + name.upper(), answer(packet)])
                    for result in packet["results"]:
                        figures = []
                        for calc in result.get("calculations", [])[:64]:
                            value = calc.get("value")
                            if (
                                isinstance(value, (str, int, float))
                                and len(str(value)) <= 100
                            ):
                                figures.append(
                                    f"- {str(calc.get('name', 'Calculation'))[:90]} = {value} {str(calc.get('unit') or '')[:40]}".rstrip()
                                )
                        if figures:
                            lines.append("### Calculations\n\n" + "\n".join(figures))
                        checks = [
                            f"- {item.get('check', 'Check')} · {item.get('status', 'unknown')}"
                            for item in result["verification"][:32]
                        ]
                        if checks:
                            lines.append(
                                "### Verification\n\n"
                                + "\n".join(dict.fromkeys(checks))
                            )
                    lines.append(f"[Full {name.upper()} result]({name}.json)")
                saved_report = row["artifacts"].get("report.md")
                if not saved_report or not checked(folder, saved_report):
                    put("report.md", "\n\n".join(lines), "jarvis")
                if ui_build and "interface.html" not in row["artifacts"]:
                    return "Failed to generate the requested interface."
                if not all(checked(folder, a) for a in row["artifacts"].values()):
                    return "Failed to verify project artifacts."
                return "Verified project files."
            agent = row["agents"][sid - 1]
            saved = row["artifacts"].get(agent + ".json")
            if saved and checked(folder, saved):
                results[agent] = json.loads(
                    (folder / saved["ref"]).read_text(encoding="utf-8")
                )
                return "Verified saved specialist result."
            if (
                row["spent"] >= row["activation_limit"]
                or row["tool_spent"] >= row["tool_limit"]
            ):
                return "Failed: project budget exhausted."
            # Reserve ahead of the operation. Interrupted stages retain their reservation.
            grant = min(32, row["tool_limit"] - row["tool_spent"])
            row["spent"] += 1
            row["tool_spent"] += grant
            self.save(row, status="RUNNING")
            event("start " + agent)
            inputs = [scope] if scope and scope.agent_id == agent else []
            options = {}
            query = row["objective"]
            if ui_build and agent == "muse":
                brief = {
                    "purpose": query[:240],
                    "platform": "Responsive desktop interface",
                }
                if "jarvis" in query.casefold():
                    brief.update(
                        brand="JARVIS",
                        pages=["Conversation", "Specialists", "Projects"],
                        content=[
                            {
                                "page": "Conversation",
                                "body": "Compose a request and review the assistant’s response.",
                            },
                            {
                                "page": "Specialists",
                                "body": "Select a specialist for a focused question.",
                            },
                            {
                                "page": "Projects",
                                "body": "Inspect active tasks, completed reports and verified files.",
                            },
                        ],
                        primary_action="Explore workspace",
                    )
                options.update(
                    design_brief=brief,
                    artifact_sink=lambda raw: put("interface.html", raw, "muse"),
                )
            if (
                ui_build
                and agent in {"forge", "sentinel"}
                and (folder / "interface.html").is_file()
            ):
                inputs = [
                    snapshot(
                        agent, "interface.txt", (folder / "interface.html").read_bytes()
                    )
                ]
                query = (
                    (
                        "Review the supplied interface markup and its implementation structure."
                        if agent == "forge"
                        else "Review the supplied interface markup for privacy and permissions."
                    )
                    + " Original objective: "
                    + query
                )
                if agent == "sentinel":
                    # Inspect this run's actual granted tools. PreviewCheck validates the HTML independently.
                    muse_results = results.get("muse", {}).get("results", [])
                    if muse_results and "granted_tools" in muse_results[0]:
                        grants = {
                            "agent_id": "muse",
                            "available_tools": muse_results[0]["granted_tools"],
                        }
                        inputs = [
                            snapshots(
                                agent,
                                [
                                    (
                                        "effective-grants.json",
                                        json.dumps(grants).encode(),
                                    ),
                                    (
                                        "interface.txt",
                                        (folder / "interface.html").read_bytes(),
                                    ),
                                ],
                            )
                        ]
                        query = (
                            "Review this task's effective exporter permissions. Original objective: "
                            + row["objective"]
                        )
            if agent == "nexus" and not row["private"]:
                options["peer_reports"] = [
                    s for packet in results.values() for s in packet["results"]
                ]
            model = self.host.registry.local_models.get(agent)
            model_grant = min(2, row.get("model_limit", 0) - row.get("model_spent", 0))
            input_grant = min(
                12000, row.get("input_limit", 0) - row.get("input_spent", 0)
            )
            output_grant = min(
                1024, row.get("output_limit", 0) - row.get("output_spent", 0)
            )
            if (
                model
                and not row["private"]
                and not inputs
                and min(model_grant, input_grant, output_grant) > 0
            ):
                from .gateway import AutoLocalGateway, LocalGateway

                options["gateway"] = (
                    AutoLocalGateway(query, agent)
                    if model == AutoLocalGateway.assignment
                    else LocalGateway(model)
                )
                self.save(
                    row,
                    uncertain_model=agent,
                    model_spent=row["model_spent"] + model_grant,
                    input_spent=row["input_spent"] + input_grant,
                    output_spent=row["output_spent"] + output_grant,
                )
            else:
                model_grant = input_grant = output_grant = 0
            limits = Limits(
                activations=1,
                tool_calls=grant,
                model_calls=model_grant,
                input_tokens=input_grant,
                output_tokens=output_grant,
                seconds=max(0.1, min(75, end - time.monotonic())),
            )
            packet = asyncio.run(
                self.host.run(
                    Route("C", (agent,), query),
                    scopes=inputs,
                    limits=limits,
                    cancel=token,
                    project_id=ident,
                    **options,
                )
            )
            row["tool_spent"] -= grant - packet["usage"]["tool_calls"]
            if model_grant:
                usage = packet["usage"]
                row["model_spent"] += usage["model_calls"] - model_grant
                row["input_spent"] += usage["reserved_input_tokens"] - input_grant
                row["output_spent"] += usage["reserved_output_tokens"] - output_grant
            results[agent] = packet
            row["stages"][agent] = packet["status"]
            put(
                agent + ".json", json.dumps(packet, ensure_ascii=False, indent=2), agent
            )
            if agent == "quantum" and packet["results"]:
                from .synthesis import visual_spec

                chart = visual_spec(packet["results"][0])
                if chart:
                    put(
                        "chart.json",
                        json.dumps(chart, ensure_ascii=False, indent=2),
                        agent,
                    )
            self.save(row, uncertain_model=None)
            event("finish " + agent)
            return "Recorded specialist outcome " + packet["status"] + "."

        try:
            self.save(row, status="PLANNING")
            event("plan")
            steps = [
                TaskStep(
                    i + 1,
                    name.upper() + " review",
                    "prime_review",
                    {"stage": i + 1},
                    timeout=85,
                    retries=0,
                )
                for i, name in enumerate([*row["agents"], "verify outputs"])
            ]
            receipt = get_task_engine().run_workflow(
                steps, "Local analytical project " + ident, run_stage, ident
            )
            status = (
                "COMPLETED"
                if receipt["status"] == "COMPLETED"
                and all(v == "completed" for v in row["stages"].values())
                else "PARTIAL"
            )
            self.save(
                row,
                status="CANCELLED" if token.is_set() else status,
                reason="Cancelled by the caller"
                if token.is_set()
                else redact(receipt.get("error") or "")[:300],
            )
        except Exception as exc:
            self.save(
                row,
                status="CANCELLED" if token.is_set() else "FAILED",
                reason=redact(str(exc))[:300],
            )
        finally:
            with self.lock:
                row["elapsed"] = round(prior + time.monotonic() - started, 3)
                self.tokens.pop(ident, None)
                event(row["status"])
            if notify:
                notify(self.describe(ident))


_default = None
_guard = threading.Lock()


def projects():
    global _default
    with _guard:
        if _default is None:
            _default = Projects()
        return _default


def command(text, *, agent=None, scope=None, notify=None):
    q = PREFIX.sub("", text.strip()).rstrip(".!?")
    duration = None
    timed = re.match(r"^heavy(?: mode)? for (\d{1,4}) minutes?\s*[:,]\s*", q, re.I)
    if timed:
        duration = int(timed[1]) * 60
        q = "heavy: " + q[timed.end() :]
    control = re.fullmatch(
        r"(?:jarvis[, ]+)?(cancel|resume|continue|show) (?:task |project |report )?("
        + ID
        + r")",
        q,
        re.I,
    )
    listing = q.casefold() in PROJECT_LIST
    route = project_route(q)
    if not (control or listing or route):
        return None
    service = projects()
    try:
        if listing:
            return (
                "\n".join(
                    r["id"] + " · " + r["status"] + " · " + r["objective"][:80]
                    for r in service.list()[:15]
                )
                or "No specialist projects yet."
            )
        if control:
            action, ident = control[1].lower(), control[2].lower()
            if action == "cancel":
                return (
                    "Cancellation requested for " + ident
                    if service.cancel(ident)
                    else "No active task " + ident
                )
            if action in {"resume", "continue"}:
                service.resume(ident, notify)
            return service.describe(ident)
        if agent and not wants_ui(q):
            route = Route("heavy", (agent,), route.query)
        if not route.agents:
            return "Which specialist and deliverable should this project use?"
        ident = service.submit(route, scope, notify, duration_seconds=duration)
        return f"Started project {ident}. Track it in Ultimate → Agents, or type ‘show task {ident}’."
    except (ValueError, KeyError, OSError) as exc:
        return "Project request could not proceed: " + redact(str(exc))[:300]
