"""Independent, offline acceptance probes. All file and execution fixtures are synthetic."""
import asyncio
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
import threading
from unittest.mock import patch

import pytest

from core.prime.router import project_route
from core.prime.sdk import AgentRequest, AgentResult, Limits, LIST_FIELDS, TaskStop
from core.prime.runtime import Budget
from core.tool_result import ToolResult, Status, ErrorKind


@pytest.mark.parametrize("query", ["How do I build a website?", "Do not build a dashboard; explain the term.",
    "What is a detailed report?", "If I build a web app, what would it cost?"])
def test_no_unrequested_project(query):
    assert project_route(query) is None


@pytest.mark.parametrize("tool", ["code_helper", "dev_agent"])
@pytest.mark.parametrize("code,stdout,status,kind", [
    (9, "", Status.FAILED, ErrorKind.CRASH),
    (0, "failed requests: 0", Status.SUCCESS, ErrorKind.NONE),
    (0, "", Status.SUCCESS, ErrorKind.NONE),
    (None, "", Status.FAILED, ErrorKind.NOT_FOUND),
    ("timeout", "", Status.TIMED_OUT, ErrorKind.TIMEOUT)])
def test_subprocess_evidence(tool, code, stdout, status, kind, tmp_path):
    from actions import code_helper, dev_agent
    with patch.object(code_helper, "_may_run", return_value=True), patch("subprocess.run") as run:
        if code is None:
            run.side_effect = FileNotFoundError("fixture")
        elif code == "timeout":
            run.side_effect = TimeoutExpired("fixture", 1)
        else:
            run.return_value = CompletedProcess(["fixture"], code, stdout, "")
        raw = (code_helper._run_file(tmp_path / "fixture.py", [], 1) if tool == "code_helper"
               else dev_agent._run_project("python fixture.py", tmp_path, 1))
        result = ToolResult.from_output(tool, raw)
    assert (result.status, result.error_kind) == (status, kind)
    assert result.exit_code == (code if isinstance(code, int) else None)
    assert result.verification_status != "verified"


def test_empty_legacy_result():
    assert ToolResult.from_output("fixture", None).status == Status.VERIFICATION_REQUIRED


def test_transaction_chain(tmp_path):
    from actions.code_workspace import apply_edit
    f = tmp_path / "fixture.txt"
    f.write_bytes(b"a b\r\n")
    apply_edit(tmp_path, [{"path": f.name, "old": "a", "new": "aa"},
                          {"path": f.name, "old": "b", "new": "bb"}], verify=False)
    assert f.read_bytes() == b"aa bb\r\n"


def test_rollback_created(tmp_path):
    from actions.code_workspace import apply_edit, rollback
    apply_edit(tmp_path, [{"path": "sub/new.txt", "new": "added"}], verify=False)
    rollback(tmp_path)
    assert not (tmp_path / "sub").exists()


def test_incomplete_test_cannot_commit(tmp_path):
    from actions import code_workspace as cw
    f = tmp_path / "f.txt"
    f.write_bytes(b"abc")
    incomplete = {"ran": True, "ok": False, "text": "timeout"}
    with patch.object(cw, "run_tests", return_value=incomplete):
        cw.apply_edit(tmp_path, [{"path": f.name, "old": "abc", "new": "xyz"}])
    assert f.read_bytes() == b"abc"


@pytest.mark.parametrize("bad", [{"n": "hello"}, {"n": True}, {"n": 5}, {"n": 1, "extra": 0}])
def test_reject_before_dispatch(bad):
    from core.tool_runtime import invoke
    calls = []
    schema = {"name": "fixture", "parameters": {"type": "OBJECT", "properties":
              {"n": {"type": "INTEGER", "enum": [1, 2]}}, "required": ["n"]}}
    result = invoke("fixture", bad, lambda p: calls.append(p) or "done", schema)
    assert not calls and result.error_kind == ErrorKind.VALIDATION


@pytest.mark.parametrize("bad", [{"sources": [{"id":"a"},{"id":"a"}]}, {"sources":[{}]},
                                {"summary": " "}, {"usage":{"input_tokens": -1}}])
def test_reject_invalid_evidence(bad):
    req = AgentRequest("fixture", "atlas", "query", "objective")
    packet = {k: [] for k in LIST_FIELDS}
    packet.update(task_id="fixture", agent_id="atlas", protocol_version="1.0", status="completed",
                  summary="Synthetic answer", requires_confirmation=False, usage={})
    with pytest.raises(ValueError):
        AgentResult.parse({**packet, **bad}, req)


def test_actual_usage_overrun_stops_current_call():
    class Gateway:
        def estimate(self, inputs, outputs):
            return 0
        async def complete(self, payload, timeout):
            return {"input_tokens": 3, "output_tokens": 12, "text": "fixture"}
    budget = Budget(Limits(model_calls=2, output_tokens=10), threading.Event())
    with pytest.raises(TaskStop, match="allowance|budget"):
        asyncio.run(budget.model(Gateway(), {"max_tokens": 8}))


def test_active_mutation_cannot_overlap(tmp_path):
    from core.task_engine import TaskStep, ExecutionContext, TaskExecutionEngine
    release = threading.Event()
    calls = []
    def runner(name, params):
        calls.append(name)
        release.wait(3)
        return "finished"
    step = TaskStep(1, "edit a fixture", "fixture_edit", timeout=.06)
    try:
        engine = TaskExecutionEngine(action_runner=runner)
        first = engine.execute_step(step, ExecutionContext())
        second = engine.execute_step(step, ExecutionContext())
        assert first.status == "timed_out" and not second.success and len(calls) == 1
    finally:
        release.set()


@pytest.mark.parametrize("text,answer", [("Solve 2x + 5 = 17.", "x = 6"),
    ("Calculate a 15% discount on ₹240.", "Final price ₹204"),
    ("Find the mean of 2, 4, 6 and 8.", "mean is 5"),
    ("Explain Python recursion.", "base case"),
    ("Plan my exam revision for Monday.", "Monday")])
def test_direct_study_routes(text, answer):
    from core.quick_answers import answer as quick
    from core.prime.desktop import consult
    assert answer in quick(text)
    assert answer in asyncio.run(consult(text, threading.Event()))


def test_project_question_has_no_desktop_tools():
    from core.brain import needs_tools
    from core.prime.router import wants_ui
    assert not needs_tools("Do not build a dashboard; explain the term.")
    assert not needs_tools("How do I build a website on my laptop?")
    assert wants_ui("Could you please make a website for my class?")
    assert not wants_ui("Create a guide to building a website.")


def test_exact_recovery_of_partial_publish(tmp_path):
    from core import edit_transaction as tx
    from actions.code_workspace import apply_edit, rollback
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_bytes(b"start\r\n")
    b.write_bytes(b"middle\n")
    edits = [{"path": "sub/fresh.txt", "new": "new"}, {"path": a.name, "old":"start","new":"done"},
             {"path": b.name, "old":"middle","new":"end"}]
    real = tx.atomic
    def crash(path,data,*args):
        if path == b:
            raise KeyboardInterrupt("synthetic interruption")
        return real(path,data,*args)
    with patch.object(tx,"atomic",side_effect=crash), pytest.raises(KeyboardInterrupt):
        apply_edit(tmp_path,edits,verify=False)
    assert a.read_bytes() == b"done\r\n" and (tmp_path/"sub/fresh.txt").exists()
    rollback(tmp_path)
    assert a.read_bytes() == b"start\r\n" and b.read_bytes() == b"middle\n"
    assert not (tmp_path/"sub").exists()


def test_rollback_preserves_concurrent_writer(tmp_path):
    from actions.code_workspace import apply_edit, rollback
    a = tmp_path / "a.txt"
    a.write_bytes(b"original")
    apply_edit(tmp_path,[{"path":"a.txt","old":"original","new":"ours"}],verify=False)
    a.write_bytes(b"someone else's change")
    assert "Concurrent modification" in rollback(tmp_path)
    assert a.read_bytes() == b"someone else's change"


def test_transaction_refuses_overlapping_writer(tmp_path):
    from actions.code_workspace import apply_edit
    from core.edit_transaction import locked
    with locked(tmp_path):
        with pytest.raises(OSError):
            with locked(tmp_path):
                pytest.fail("second writer entered")
    assert "NOT VERIFIED" in apply_edit(tmp_path,[{"path":"fresh.txt","new":"ok"}],verify=False)


def test_mixed_language_intents():
    from core.prime.router import classify
    assert classify("गणित समझाइए").agents == ("athena",)
    assert classify("ಓದುವ ವೇಳಾಪಟ್ಟಿ ಬೇಕು").agents == ("chronos",)
    assert classify("Python recursion samjhao").agents == ("forge",)


def test_plan_rejects_bad_arguments_before_first_step():
    from core.orchestrator import check_plan
    schema = [{"name":"count","parameters":{"type":"OBJECT","properties":{"n":{"type":"INTEGER","minimum":1}}}}]
    assert check_plan({"steps":[{"tool":"count","parameters":{"n":-1}}]},schema).problem
    assert check_plan({"steps":[{"tool":"count","parameters":{"n":"{step_9}"}}]},schema).problem


def test_nested_dependencies():
    from core.tool_schema import validate
    schema = {"type":"object","properties":{"changes":{"type":"array","items":{"type":"object","properties":{
        "amount":{"type":"number","maximum":5},"unit":{"type":"string","enum":["kg"]}},
        "dependentRequired":{"amount":["unit"]}}}}}
    assert validate({"changes":[{"amount":2}]},schema)
    assert validate({"changes":[{"amount":True,"unit":"kg"}]},schema)
    assert validate({"changes":[{"amount":2,"unit":"kg"}]},schema) is None


def test_scoped_export_stays_with_muse():
    from core.prime.runtime import Coordinator, Route, Registry
    packets = []
    async def recorded(package, packet, frame):
        packets.append(packet)
        return "error", "UNAVAILABLE"
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as d, patch("core.prime.runtime.worker",recorded):
        host = Coordinator(Registry(root=Path(__import__("os").environ["JARVIS_TEST_AGENT_ROOT"]),settings=Path(d)/"policy"))
        with pytest.raises(ValueError, match="MUSE destination"):
            asyncio.run(host.run(Route("D",("forge","muse"),"Design a prototype"),design_brief={"name":"fixture"},artifact_sink=lambda x: None))
        assert not packets
        asyncio.run(host.run(Route("C",("forge",),"Review a prototype")))
        asyncio.run(host.run(Route("C",("muse",),"Design a prototype"),design_brief={"name":"fixture"},artifact_sink=lambda x: None))
    grants = {p["request"]["agent_id"]:p for p in packets}
    assert "prototype_exporter" not in grants["forge"]["request"]["allowed_tools"]
    assert not grants["forge"]["grants"]["design_export"] and "brief" not in grants["forge"]["request"]["context"]
    assert grants["muse"]["grants"]["design_export"]


@pytest.mark.parametrize("payload", ["garbled", "text {}", "[1]", "null", '{"a":1,"a":2}', '{"n":1e999}'])
def test_invalid_provider_call_never_becomes_empty_action(payload):
    from core.llm_router import _parse_args, LLMError
    with pytest.raises(LLMError):
        _parse_args(payload)


def test_fallback_only_gets_remaining_time(monkeypatch):
    from core import llm_router as llm
    clock = [100.]
    attempts = []
    monkeypatch.setattr(llm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(llm, "_task_override", lambda t: ("",""))
    monkeypatch.setattr(llm, "provider_order", lambda *a:["openai","deepseek"])
    monkeypatch.setattr(llm, "_is_cooling", lambda p:False)
    monkeypatch.setattr(llm, "pick_models",lambda *a,**k:["sample"])
    monkeypatch.setattr(llm.cfg,"get_brain_priority",lambda:["openai","deepseek"])
    def provider(p, model, *args):
        attempts.append(args[-1])
        if p=="openai":
            clock[0]+=6
            raise llm.LLMError("mock transport error","network")
        return llm.LLMResult(text="offline fallback")
    monkeypatch.setattr(llm, "_call", provider)
    assert llm.chat([], timeout=10).text == "offline fallback"
    assert attempts == [10,4]


def test_legacy_backup_preserves_replaced_bytes(tmp_path):
    from actions.code_workspace import rollback
    backup = tmp_path/".jarvis_backups"/"20260101-120000"
    backup.mkdir(parents=True)
    (backup/"a.txt").write_bytes(b"old\r\n")
    file = tmp_path / "a.txt"
    file.write_bytes(b"new\n")
    outcome = ToolResult.from_output("code_workspace",rollback(tmp_path))
    assert outcome.status == Status.PARTIAL and file.read_bytes() == b"old\r\n"
    assert "Restored" in rollback(tmp_path) and file.read_bytes() == b"new\n"


def test_chat_cancellation_reaches_dispatched_tool():
    from types import SimpleNamespace
    from core.brain import Brain
    from core.operation_guard import cancelled
    import time

    cancel = threading.Event()
    finished = threading.Event()

    def run(name, args):
        cancel.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if cancelled():
                finished.set()
                break
            time.sleep(.01)
        return "Stopped"

    host = SimpleNamespace(_cancel=cancel, bus=SimpleNamespace(run=run))
    outcome = Brain._run_tool(host, "code_workspace", {})
    assert ToolResult.from_output("code_workspace", outcome).status == Status.CANCELLED
    assert finished.wait(2)


def test_legacy_boolean_is_unverified():
    assert ToolResult.from_output("fixture", True).status == Status.VERIFICATION_REQUIRED
