"""Run isolated native specialist suites or local-only, public-input model probes."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.prime.gateway import LocalGateway
from core.prime.registry import Registry, VERSIONS
from core.prime.runtime import Coordinator, Route, child_env
from core.prime.sdk import AgentContext, Limits

QUESTIONS = {
    "atlas": [
        "Explain compound interest.",
        "Compare simple interest to compound interest.",
        "Explain why inflation changes purchasing power.",
    ],
    "titan": [
        "Assess a homework planning app for tutoring centers.",
        "Evaluate customer discovery for an offline writing app.",
        "Compare pricing approaches for a team note-taking service.",
    ],
    "forge": [
        "Explain a module dependency cycle in an example project.",
        "Explain how to organize a testable package.",
        "Describe review steps for a Python data pipeline.",
    ],
    "oracle": [
        "Assess evidence about spaced retrieval in education.",
        "How should we verify a claim about student retention?",
        "Compare evidence quality for two learning interventions.",
    ],
    "nexus": [
        "Compare building and buying note-taking software.",
        "Identify assumptions in a paid tutoring product.",
        "Compare two development strategies for a desktop assistant.",
    ],
    "athena": [
        "Explain Carnot efficiency to a student.",
        "Explain the Doppler effect for a moving source.",
        "Teach conservation of angular momentum in a rotating chair.",
    ],
    "quantum": [
        "Design an experiment to evaluate two study schedules.",
        "Plan an evaluation of a small classification model.",
        "Explain how to measure drift in a tabular experiment.",
    ],
    "muse": [
        "Design a web interface for a library.",
        "Design a study planner application interface.",
        "Design an accessible desktop reading application.",
    ],
    "sentinel": [
        "Review the privacy of a local notes app.",
        "Review permissions for a school planner.",
        "Assess data retention in an offline calendar.",
    ],
    "chronos": [
        "Plan the development of an educational desktop app.",
        "Plan a study project with three milestones.",
        "Plan a library catalog migration.",
    ],
}
OUT = ROOT / "reports" / "repair-evidence"


async def live(only=None):
    host = Coordinator()
    model = "qwen2.5:1.5b"
    if model not in LocalGateway.installed():
        raise SystemExit("Required local test deployment is unavailable")
    for agent, questions in QUESTIONS.items():
        if only and agent != only:
            continue
        rows = []
        for q in questions:
            scopes = ()
            if agent in {"forge", "sentinel"}:
                scopes = (
                    AgentContext(
                        agent,
                        {"example.py": b"def minutes(hours):\n    return 60 * hours\n"},
                        local_inference=True,
                    ),
                )
            result = await host.run(
                Route("C", (agent,), q),
                scopes=scopes,
                limits=Limits(seconds=65, model_calls=2, output_tokens=768),
                gateway=LocalGateway(model),
            )
            rows.append({"question": q, "result": result})
            print(
                agent, result["status"], result["usage"]["reported_calls"], flush=True
            )
        (OUT / f"live-{agent}.json").write_text(
            json.dumps(rows, indent=2), encoding="utf-8"
        )


def suites():
    reg = Registry()
    rows = {}
    for agent in VERSIONS:
        pkg = reg.package(agent)
        with tempfile.TemporaryDirectory(prefix="jarvis-agent-suite-") as tmp:
            dest = Path(tmp) / pkg.directory.name
            if agent == "quantum":
                dest = pkg.directory
            else:
                shutil.copytree(
                    pkg.directory,
                    dest,
                    ignore=shutil.ignore_patterns(
                        ".git",
                        ".venv",
                        "__pycache__",
                        "build",
                        "dist",
                        ".pytest_cache",
                        "tmp*",
                        "*.egg-info",
                    ),
                )
            env = child_env()
            env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
            discovery = ["-s", "tests", "-v"]
            if (dest / "tests/__init__.py").is_file():
                discovery.extend(["-t", "."])
            result = subprocess.run(
                [str(pkg.python), "-m", "unittest", "discover", *discovery],
                cwd=dest,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            (OUT / f"suite-{agent}.txt").write_text(result.stdout, encoding="utf-8")
            counts = re.search(r"Ran (\d+) tests? in ([.\d]+)s", result.stdout)
            rows[agent] = {
                "code": result.returncode,
                "cases": int(counts[1]) if counts else 0,
                "seconds": float(counts[2]) if counts else None,
            }
            print(agent, rows[agent], flush=True)
            (OUT / "suites.json").write_text(json.dumps(rows, indent=2))
    return int(any(r["code"] for r in rows.values()))


def cases():
    selected = {}
    for agent in VERSIONS:
        log = (OUT / f"suite-{agent}.txt").read_text(encoding="utf-8")
        ids = list(
            dict.fromkeys(
                re.findall(r"^test_\w+ \(([\w.]+)\) \.\.\. ok\s*$", log, re.M)
            )
        )
        if len(ids) < 20:
            raise ValueError(f"{agent} has fewer than 20 verified native cases")
        selected[agent] = [ids[round(i * (len(ids) - 1) / 19)] for i in range(20)]
    (OUT / "cases.json").write_text(json.dumps(selected, indent=2), encoding="utf-8")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["local-models", "standalone", "cases"])
    p.add_argument("--agent", choices=tuple(VERSIONS))
    args = p.parse_args()
    mode = args.mode
    OUT.mkdir(parents=True, exist_ok=True)
    if mode == "local-models":
        asyncio.run(live(args.agent))
    elif mode == "cases":
        cases()
    else:
        raise SystemExit(suites())
