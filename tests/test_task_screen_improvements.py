"""Regression checks for task dependencies and screen requests; no desktop actions or API calls."""
from types import SimpleNamespace

import pytest

from core import command_router, orchestrator, task_engine, tool_runtime
from core.task_engine import ExecutionContext, TaskExecutionEngine


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(task_engine, "CHECKPOINT_DIR", tmp_path / "tasks")
    monkeypatch.setattr(task_engine.computer_observer, "take_observation_snapshot", lambda: {"active_window": None})
    monkeypatch.setattr(task_engine.computer_observer, "detect_dialog_or_error", lambda *a: None)
    monkeypatch.setattr(command_router, "_files_waiting", lambda: False)
    tool_runtime.reset()


def step(sid, **kwargs):
    return {"id": sid, "tool": "lookup", "description": "lookup", "parameters": {"value": sid}, **kwargs}


DECLS = [{"name": "lookup", "parameters": {"properties": {"value": {}}, "required": ["value"]}}]


def test_condition_waits_even_without_an_explicit_dependency():
    calls = []
    result = TaskExecutionEngine().run_workflow([
        step(2, depends_on=[], condition={"step": 1, "contains": "invoice"}),
        step(1, depends_on=[]),
    ], runner=lambda t, p: calls.append(p["value"]) or "found invoice")
    assert result["completed"] and calls == [1, 2]


def test_nested_result_references_wait_and_expand_in_lists():
    seen = []
    result = TaskExecutionEngine().run_workflow([
        step(2, depends_on=[], parameters={"value": [{"text": "use {step_1}"}]}),
        step(1, depends_on=[]),
    ], runner=lambda t, p: seen.append(p) or "invoice.pdf")
    assert result["completed"]
    assert seen == [{"value": 1}, {"value": [{"text": "use invoice.pdf"}]}]


def test_tool_output_cannot_inject_another_placeholder():
    context = ExecutionContext()
    context.variables = {"step_1": "literal {step_2}", "step_2": "do not insert"}
    params = {"items": ["{step_1}", {"a": "{step_2}", "b": 7}], "unknown": "{future}"}
    assert context.interpolate_params(params) == {
        "items": ["literal {step_2}", {"a": "do not insert", "b": 7}], "unknown": "{future}"}
    assert params["items"][0] == "{step_1}"


@pytest.mark.parametrize("condition", [
    {}, "if found", {"step": 1}, {"step": True, "contains": "x"},
    {"step": 1, "equals": "x"}, {"step": 1, "contains": ""},
    {"step": 1, "contains": None}, {"step": 1, "contains": "x", "typo": "y"},
])
def test_bad_conditions_never_execute(condition):
    calls = []
    result = TaskExecutionEngine().run_workflow([
        step(1), step(2, condition=condition)
    ], runner=lambda *a: calls.append(a) or "ok")
    assert result["status"] == "FAILED" and not calls
    assert not orchestrator.check_plan({"steps": [step(1), step(2, condition=condition)]}, DECLS).valid


@pytest.mark.parametrize("steps", [
    [step(1, depends_on=[2]), step(2, depends_on=[1])],
    [step(1, parameters={"value": "{step_9}"})],
    [step(1, condition={"step": 9, "contains": "x"})],
    [step(1, parameters={"value": "{step_1}"})],
    [step(1, depends_on=[], parameters={"value": "{step_2}"}),
     step(2, depends_on=[], parameters={"value": "{step_1}"})],
])
def test_invalid_graph_is_rejected_before_any_action(steps):
    calls = []
    assert not orchestrator.check_plan({"steps": steps}, DECLS).valid
    result = TaskExecutionEngine().run_workflow(steps, runner=lambda *a: calls.append(a) or "ok")
    assert result["status"] == "FAILED" and not calls


@pytest.mark.parametrize("change", [
    {"id": True}, {"id": 0}, {"id": -1}, {"tool": []},
    {"parameters": []}, {"depends_on": "1"}, {"depends_on": [{}]},
])
def test_malformed_model_plans_return_a_problem(change):
    assert orchestrator.check_plan({"steps": [step(1, **change)]}, DECLS).problem


def test_unspecified_dependencies_keep_sequential_order():
    plan = orchestrator.check_plan({"steps": [step(1), step(2)]}, DECLS)
    assert plan.valid and plan.steps[1]["depends_on"] == [1]


@pytest.mark.parametrize("steps", [None, [], ["bad"], [step(True)], [step(0)],
                                   [step(1, depends_on=[{}])], [step(1, parameters=[])]])
def test_invalid_direct_tasks_do_not_run(steps):
    calls = []
    result = TaskExecutionEngine().run_workflow(steps, runner=lambda *a: calls.append(a) or "ok")
    assert result["status"] == "FAILED" and not calls


def test_resume_revalidates_a_saved_condition(tmp_path):
    import json
    task_engine.CHECKPOINT_DIR.mkdir()
    (task_engine.CHECKPOINT_DIR / "broken.json").write_text(json.dumps({
        "goal": "test", "steps": [step(1, condition={"step": 9, "contains": "ok"})], "state": {"1": "pending"}
    }))
    calls = []
    result = TaskExecutionEngine().resume("broken", runner=lambda *a: calls.append(a) or "ok")
    assert result["status"] == "FAILED" and not calls


def test_explicit_independent_steps_remain_independent():
    plan = orchestrator.check_plan({"steps": [step(1, depends_on=[]), step(2, depends_on=[])]}, DECLS)
    assert plan.valid and all(s["depends_on"] == [] for s in plan.steps)


def test_status_comparison_ignores_case():
    engine = TaskExecutionEngine()
    run = SimpleNamespace(results={1: SimpleNamespace(output="ok", status="SUCCESS")})
    assert engine._condition_holds(run, {"step": 1, "status": "success"})


@pytest.mark.parametrize("text", [
    "answer question 5 on my screen in Kannada, step by step",
    "solve this question in Hindi in 100 words",
    "is sawal ka jawab do", "इस प्रश्न का उत्तर दो", "ಈ ಪ್ರಶ್ನೆಗೆ ಉತ್ತರ ಹೇಳು",
])
def test_screen_requests_preserve_the_original_instructions(text):
    assert command_router.route(text) == ("answer_question", {"source": "screen", "question": text})


@pytest.mark.parametrize("text", ["screen padho", "मेरी स्क्रीन पढ़ो", "ನನ್ನ ಸ್ಕ್ರೀನ್ ಓದು"])
def test_local_language_screen_reading(text):
    assert command_router.route(text) == ("screen_process", {"angle": "screen", "text": text})


@pytest.mark.parametrize("text", ["don't read my screen", "स्क्रीन पढ़ो और भेजो", "ಈ ಪ್ರಶ್ನೆಗೆ ಉತ್ತರ ಹೇಳು ಮತ್ತು ಕಳುಹಿಸು"])
def test_extra_actions_and_negations_are_not_swallowed(text):
    result = command_router.route(text)
    assert result is None or result[0] not in {"answer_question", "screen_process"}


def test_live_fallback_receives_screen_evidence_and_instructions(monkeypatch):
    from core.brain import Brain
    from core.tool_bus import ToolBus
    brain = Brain(bus=ToolBus(), ui=None)
    monkeypatch.setattr(brain.bus, "has", lambda name: name == "answer_question")
    monkeypatch.setattr(brain, "_speak_enabled", lambda: False)
    evidence = "[SCREEN_READ] Answer in Kannada.\nQ5: What is 12 times 8?"
    monkeypatch.setattr(brain, "_run_tool", lambda *a: evidence)
    received = []
    monkeypatch.setattr(brain, "_ask_live", lambda text, sink: received.append(text) or "96")
    assert brain.handle("answer question 5 on my screen in Kannada") == "96"
    assert received == [evidence]


def test_screen_solver_receives_language_and_question_number(monkeypatch):
    from actions import screen_agent
    from unittest.mock import Mock
    brain = Mock()
    brain.solve.return_value = {"provider": "fake", "spoken": "answer"}
    monkeypatch.setattr(screen_agent, "_brain", lambda player: brain)
    captured = []
    def read(focus):
        captured.append(focus)
        return "prompt: " + focus, ["fake image"], "Q5: 12 * 8", ""
    monkeypatch.setattr(screen_agent, "_read_question", read)
    text = "answer question 5 on my screen in Kannada, step by step"
    tool, params = command_router.route(text)
    assert tool == "answer_question"
    screen_agent.answer_question(params)
    assert captured == [text]
    assert text in brain.solve.call_args.args[0]
