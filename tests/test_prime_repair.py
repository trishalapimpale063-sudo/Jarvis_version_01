"""Task isolation, recovery, real build outputs and common specialist contract checks."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import threading
import time

import pytest

from core.prime.artifacts import checked, PreviewCheck
from core.prime.projects import Projects
from core.prime.registry import Registry, VERSIONS
from core.prime.router import Route, classify
from core.prime.runtime import Coordinator, Limits, snapshots
from core.prime.sdk import AgentRequest, AgentResult
from tools.prime_acceptance import CASES


@pytest.fixture
def service(tmp_path, monkeypatch):
    import os
    from core import task_engine

    monkeypatch.setattr(task_engine, "CHECKPOINT_DIR", tmp_path / "engine")
    reg = Registry(Path(os.environ["JARVIS_TEST_AGENT_ROOT"]), tmp_path / "policy.json")
    jobs = Projects(tmp_path / "projects", Coordinator(reg))
    yield jobs
    for event in list(jobs.tokens.values()):
        event.set()
    jobs.pool.shutdown(wait=True)


def wait(jobs, ident):
    end = time.monotonic() + 100
    while ident in jobs.tokens and time.monotonic() < end:
        time.sleep(0.04)
    assert ident not in jobs.tokens
    return jobs.rows[ident]


@pytest.mark.parametrize("agent", VERSIONS)
def test_each_agent_validates_identity_limits_cancellation_and_dispatch(service, agent):
    question, file = CASES[agent]
    route = Route("C", (agent,), question)
    req = AgentRequest("test-" + agent, agent, question, question)
    assert AgentRequest(**json.loads(json.dumps(req.wire()))).wire() == req.wire()
    with pytest.raises(ValueError):
        replace(req, query=" ").wire()
    stop = threading.Event()
    stop.set()
    result = asyncio.run(service.host.run(route, cancel=stop))
    assert result["status"] == "cancelled" and result["usage"]["activations"] == 0
    result = asyncio.run(service.host.run(route, limits=Limits(activations=0)))
    assert result["status"] == "partial" and result["errors"][0]["code"] == "budget"
    scopes = [snapshots(agent, [file])] if file else []
    result = asyncio.run(service.host.run(route, scopes=scopes))
    assert result["results"] and not result["errors"]
    raw = result["results"][0]
    assert raw["task_id"] == result["task_id"] + "-" + agent
    with pytest.raises(ValueError):
        AgentResult.parse(raw, req)


def test_real_projects_have_independent_results_cancel_and_approval(service, tmp_path):
    build = "build the UI for my Jarvis Ai system"
    a = service.submit(classify(build))
    b = service.submit(Route("heavy", ("athena",), CASES["athena"][0]))
    c = service.submit(Route("heavy", ("atlas",), "Explain compound interest."))
    assert service.cancel(c)
    rows = [wait(service, i) for i in (a, b, c)]
    assert rows[2]["status"] == "CANCELLED"
    assert rows[1]["status"] == "COMPLETED" and rows[0]["status"] in {
        "COMPLETED",
        "PARTIAL",
    }, rows
    assert rows[0]["events"][0]["at"] < rows[1]["events"][-1]["at"]
    assert rows[1]["events"][0]["at"] < rows[0]["events"][-1]["at"]
    path = service.root / a
    assert checked(path, rows[0]["artifacts"]["interface.html"])
    html = (path / "interface.html").read_text(encoding="utf-8")
    assert "JARVIS" in html and "Projects" in html
    assert not (service.root / b / "interface.html").exists()
    request = service.request_copy(a, "interface.html", tmp_path / "saved.html")
    with pytest.raises(ValueError):
        service.resolve_copy(b, request["nonce"], True)
    service.resolve_copy(a, request["nonce"], True)
    assert (tmp_path / "saved.html").read_bytes() == (
        path / "interface.html"
    ).read_bytes()
    with pytest.raises(ValueError):
        service.resolve_copy(a, request["nonce"], True)
    before = (path / "muse.json").stat().st_mtime_ns
    # Model an abrupt exit after the verified stage receipt, before terminal state persistence.
    service.save(rows[0], status="RUNNING", pid=2147483000, pid_time=0)
    restored = Projects(service.root, service.host)
    try:
        assert restored.rows[a]["status"] == "RECOVERY_REQUIRED"
        restored.resume(a)
        recovered = wait(restored, a)
        assert recovered["stages"] == rows[0]["stages"]
        assert (path / "muse.json").stat().st_mtime_ns == before
    finally:
        restored.pool.shutdown()


def test_unauthorized_preview_or_misaddressed_files_are_rejected():
    with pytest.raises(ValueError):
        PreviewCheck().verify("<html><script>bad</script></html>")
    with pytest.raises(ValueError):
        snapshots("oracle", [("readme.md", b"A"), ("README.MD", b"B")])
    with pytest.raises(ValueError):
        snapshots("quantum", [("a.csv", b"x"), ("b.csv", b"y")])
    assert classify("Open Calculator.").category == "B"
    assert classify("build the UI for my Jarvis Ai system").agents == (
        "chronos",
        "muse",
        "forge",
        "sentinel",
    )


def test_build_from_composer_appears_in_project_controls(service, monkeypatch):
    import os
    import subprocess
    import sys

    if not os.environ.get("PRIME_QT_CHILD"):
        child = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                str(Path(__file__).resolve())
                + "::test_build_from_composer_appears_in_project_controls",
            ],
            env={**os.environ, "PRIME_QT_CHILD": "1", "QT_QPA_PLATFORM": "offscreen"},
            capture_output=True,
            timeout=90,
        )
        assert child.returncode == 0, (child.stdout + child.stderr)[-2200:]
        return
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    import ui
    from core.brain import Brain
    from core.prime import projects as project_module

    monkeypatch.setattr(project_module, "_default", service)
    app = QApplication.instance() or QApplication([])
    window = ui.MainWindow("")
    brain = Brain()
    window.on_text_command = lambda text: brain.handle(text, speak=False)
    try:
        window._on_composer_send("build the UI for my Jarvis Ai system")
        end = time.monotonic() + 10
        while not service.list() and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.02)
        key = service.list()[0]["id"]
        row = wait(service, key)
        window._ultimate.agents()
        app.processEvents()
        panel = window._ultimate._dialogs["agents"]
        panel.refresh_projects()
        assert panel.projects_box.currentData() == key
        panel.project_details()
        assert (
            key in panel.log.toPlainText()
            and "interface.html" in panel.log.toPlainText()
        )
        assert checked(service.root / key, row["artifacts"]["interface.html"])
    finally:
        window.close()
