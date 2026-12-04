"""Repeatable project checks on public data and disposable local policy and task stores."""

import asyncio
import csv
import importlib.util
import io
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import uuid

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import task_engine
from core.prime.artifacts import checked
from core.prime.projects import Projects
from core.prime.registry import Registry
from core.prime.router import Route, classify
from core.prime.runtime import Coordinator, snapshot, snapshots
from core.prime.sdk import AgentContext
from tools.prime_acceptance import CASES

OUT = ROOT / "reports" / "repair-evidence"
BUILD = "build the UI for my Jarvis Ai system"


def save(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=True), encoding="utf-8")


def wait(service, key):
    until = time.monotonic() + 310
    while key in service.tokens:
        if time.monotonic() > until:
            raise TimeoutError(key)
        time.sleep(0.05)
    return service.rows[key]


def main_chat():
    from core.brain import Brain
    from core.prime import runtime

    with tempfile.TemporaryDirectory() as tmp:
        host = Coordinator(Registry(settings=Path(tmp) / "test-policy.json"))
        runtime._default = host
        brain = Brain()
        records = []
        for name, (query, file) in CASES.items():
            start = time.perf_counter()
            events = []
            host.activity.listeners.add(events.append)
            try:
                response = brain.handle(
                    query,
                    specialist=name,
                    scope=snapshot(name, *file) if file else None,
                    speak=False,
                )
            finally:
                host.activity.listeners.discard(events.append)
            records.append(
                dict(
                    agent=name,
                    query=query,
                    reply=response,
                    elapsed_ms=1000 * (time.perf_counter() - start),
                    events=events,
                )
            )
        save(OUT / "main-chat.json", records)


def iris():
    source = (
        ROOT.parent
        / "Agents/QUANTUM/.venv/Lib/site-packages/sklearn/datasets/data/iris.csv"
    )
    with source.open(encoding="ascii", newline="") as f:
        data = list(csv.reader(f))
    species = data[0][2:]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(
        ["sepal_length", "sepal_width", "petal_length", "petal_width", "species"]
    )
    for row in data[1:]:
        writer.writerow([*row[:4], species[int(row[-1])]])
    return buffer.getvalue().encode(), statistics.mean(float(r[0]) for r in data[1:])


def gestures():
    from core.gesture_engine import GestureConfig, GestureEngine

    sys.path.append(str(ROOT / ".test-deps"))
    spec = importlib.util.spec_from_file_location(
        "poses", ROOT / "tests/test_air_cursor.py"
    )
    poses = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(poses)
    frames = [
        poses.hand(**pose)
        for pose in ([poses.POINT] * 12 + [poses.PINCH] * 10 + [poses.POINT] * 10)
    ]
    proc = psutil.Process()
    proc.cpu_percent()
    times, releases = [], []
    scrolls = 0
    rss = proc.memory_info().rss
    start = time.perf_counter()
    for i in range(150):
        eng = GestureEngine(GestureConfig(easy=True))
        for j, frame in enumerate(frames):
            t = time.perf_counter()
            events = eng.update([frame], j / 30)
            times.append((time.perf_counter() - t) * 1000)
            for event in events:
                if event.kind == "click":
                    releases.append(j)
                scrolls += event.kind == "scroll"
    seconds = time.perf_counter() - start
    return dict(
        frames=len(times),
        elapsed_s=seconds,
        processing_fps=len(times) / seconds,
        median_classify_ms=statistics.median(times),
        p95_classify_ms=sorted(times)[int(0.95 * len(times))],
        expected_clicks=150,
        clicks=len(releases),
        unexpected_scrolls=scrolls,
        click_frame_range=[min(releases), max(releases)] if releases else [],
        first_release_frame=22,
        process_cpu_percent=proc.cpu_percent(),
        process_rss_change_mib=(proc.memory_info().rss - rss) / 2**20,
    )


def workloads():
    run = OUT / ("workloads-" + uuid.uuid4().hex[:8])
    run.mkdir(parents=True)
    task_engine.CHECKPOINT_DIR = run / "engine"
    registry = Registry(settings=run / "policy.json")
    host = Coordinator(registry)
    events = []
    host.activity.listeners.add(events.append)
    service = Projects(run / "projects", host)
    ids, notes = {}, {}

    def submit(label, agents, query, scope=None):
        ids[label] = service.submit(Route("heavy", tuple(agents.split()), query), scope)
        return ids[label]

    def persist():
        save(
            OUT / "workloads.json",
            {"root": str(run), "projects": ids, "events": events, **notes},
        )

    try:
        files = [
            ROOT / "core/prime" / name
            for name in (
                "artifacts.py",
                "desktop.py",
                "gateway.py",
                "projects.py",
                "registry.py",
                "router.py",
                "runtime.py",
                "sdk.py",
                "synthesis.py",
                "worker.py",
            )
        ]
        submit(
            "A-forge",
            "forge",
            "Analyze this repository's software architecture and dependency graph.",
            snapshots("forge", [(p.name, p.read_bytes()) for p in files]),
        )
        submit(
            "A-sentinel",
            "sentinel",
            "Review the supplied Python source code for defensive security findings.",
            snapshots("sentinel", [(p.name, p.read_bytes()) for p in files]),
        )
        ids["C"] = service.submit(classify(BUILD))
        started = time.perf_counter()
        from core.brain import Brain

        quick = Brain().handle("list projects", speak=False)
        notes["quick"] = {
            "reply_chars": len(quick),
            "ms": 1000 * (time.perf_counter() - started),
        }
        notes["gesture_active_at_start"] = list(service.tokens)
        notes["gesture"] = gestures()
        notes["gesture_active_at_end"] = list(service.tokens)
        persist()
        cancel_id = submit(
            "G-cancel", "chronos", "Plan a study project with three milestones."
        )
        notes["cancel_requested"] = service.cancel(cancel_id)
        submit(
            "B",
            "oracle titan atlas nexus",
            "Assess the feasibility of a spaced-retrieval study app. Find published learning evidence, assess customer assumptions and pricing experiments, and identify evidence gaps.",
            AgentContext("oracle", online=True),
        )
        statements = [
            (
                "year1.json",
                {
                    "operation": "income_statement",
                    "revenue": 200,
                    "total_expenses": 150,
                    "reported_net_income": 50,
                    "currency": "INR",
                },
            ),
            (
                "year2.json",
                {
                    "operation": "income_statement",
                    "revenue": 240,
                    "total_expenses": 174,
                    "reported_net_income": 66,
                    "currency": "INR",
                },
            ),
        ]
        submit(
            "B-statements",
            "atlas",
            "Compare these two illustrative annual income statements, calculate profits and margins, and verify reported net income.",
            snapshots(
                "atlas", [(name, json.dumps(doc).encode()) for name, doc in statements]
            ),
        )
        doc = b"Rotational motion practice questions\nQ1. Angular momentum: a wheel has I=2 kg*m^2 and angular velocity -3 rad/s. Find L and state its direction.\nQ2. A rigid rotor has I=3 kg*m^2 and angular velocity 4 rad/s. Find angular momentum.\nQ3. A stationary body has angular velocity 0 rad/s. Find L.\n"
        submit(
            "D-bank",
            "athena",
            "Find angular momentum questions in the attached document.",
            snapshot("athena", "rotation.md", doc),
        )
        submit("D-solution", "athena", CASES["athena"][0])
        raw, mean = iris()
        notes["iris"] = {
            "origin": "scikit-learn bundled iris.csv, 150 original observations",
            "sepal_length_mean_cm": mean,
        }
        submit(
            "E",
            "quantum",
            "Analyze this dataset and train a baseline model to predict species.",
            snapshot("quantum", "iris.csv", raw),
        )
        for key in tuple(ids.values()):
            wait(service, key)
        native = host.run

        async def delayed(route, **kwargs):
            if route.agents == ("athena",):
                await asyncio.sleep(47)
            return await native(route, **kwargs)

        host.run = delayed
        wait(service, submit("F", "chronos athena", CASES["athena"][0]))
        host.run = native
        registry.assign_local("chronos", "jarvis-test-missing-local-model")
        wait(
            service,
            submit(
                "H", "athena chronos", "Plan a study project with three milestones."
            ),
        )
        registry.enable("muse", False)
        wait(service, submit("I", "muse athena", CASES["athena"][0]))
        notes["hashes_ok"] = {
            label: all(
                checked(service.root / key, r)
                for r in service.rows[key]["artifacts"].values()
            )
            for label, key in ids.items()
        }
    finally:
        service.pool.shutdown()
        persist()


def crash_child(root):
    task_engine.CHECKPOINT_DIR = root / "checkpoints"
    host = Coordinator(Registry(settings=root / "settings.json"))
    original = host.run

    async def delayed(route, **kwargs):
        if route.agents == ("atlas",):
            (root / "second-stage").touch()
            await asyncio.sleep(60)
        return await original(route, **kwargs)

    host.run = delayed
    service = Projects(root / "projects", host)
    key = service.submit(Route("heavy", ("athena", "atlas"), CASES["athena"][0]))
    (root / "task-id").write_text(key)
    wait(service, key)


def recovery():
    path = OUT / ("crash-" + uuid.uuid4().hex[:8])
    path.mkdir()
    child = subprocess.Popen(
        [sys.executable, __file__, "crash-child", str(path)], cwd=ROOT
    )
    try:
        until = time.monotonic() + 42
        while not (path / "second-stage").exists():
            if child.poll() is not None or time.monotonic() > until:
                raise RuntimeError("Child did not reach its second stage")
            time.sleep(0.05)
        key = (path / "task-id").read_text()
        stage = path / "projects" / key / "athena.json"
        before = stage.stat().st_mtime_ns
        child.terminate()
        child.wait(10)
        task_engine.CHECKPOINT_DIR = path / "checkpoints"
        service = Projects(
            path / "projects", Coordinator(Registry(settings=path / "settings.json"))
        )
        previous = service.rows[key]["status"]
        service.resume(key)
        row = wait(service, key)
        service.pool.shutdown()
        save(
            OUT / "crash.json",
            dict(
                root=str(path),
                task=key,
                previous=previous,
                status=row["status"],
                preserved=before == stage.stat().st_mtime_ns,
                stages=row["stages"],
                artifacts_valid=all(
                    checked(stage.parent, r) for r in row["artifacts"].values()
                ),
            ),
        )
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(10)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    mode = sys.argv[1]
    if mode == "crash-child":
        crash_child(Path(sys.argv[2]))
    else:
        {"main-chat": main_chat, "workloads": workloads, "recovery": recovery}[mode]()
