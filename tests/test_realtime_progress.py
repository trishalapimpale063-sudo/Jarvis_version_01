"""Progress is read-only and comes from the same live workflow records as the HUD."""
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from actions import task_executor as action
from core import presentation, task_engine


@pytest.fixture(autouse=True)
def fresh_history(monkeypatch):
    monkeypatch.setattr(presentation, "_tasks", OrderedDict())


@pytest.mark.parametrize("text", [
    "How is my task going?", "What’s my task status?", "Task status",
    "Jarvis, what are you working on right now?", "  Hey  JARVIS ,   what's my TASK   status ? ",
])
def test_progress_question_matches_complete_desktop_queries(text):
    assert presentation.is_task_progress_question(text)


@pytest.mark.parametrize("text", [
    "", "status", "customer task status", "what's my task status in Jira?",
    "Show me how to ask 'what are you working on right now?'",
    "Task status and then open Notepad", "How is my task going? Cancel it.", "JarvisTask status",
])
def test_progress_question_leaves_other_requests_for_normal_chat(text):
    assert not presentation.is_task_progress_question(text)


def test_status_tool_reads_live_then_completed_workflow(tmp_path, monkeypatch):
    monkeypatch.setattr(task_engine, "CHECKPOINT_DIR", tmp_path)
    engine = task_engine.TaskExecutionEngine()
    monkeypatch.setattr(action, "get_task_engine", lambda: pytest.fail("Progress must not start or mutate an engine"))
    status = lambda: action.TOOL["handler"]({"manage": "status"})
    assert status() == "No workflow has reported progress in this session."
    during = []

    def runner(name, parameters):
        during.append(status())
        return "Done."

    result = engine.run_workflow([{"tool_name": "system_status", "description": "Check CPU"}], "Check laptop", runner=runner)
    assert result["completed"]
    assert during == ["Working on “Check laptop”. 0 of 1 steps succeeded. Latest step was “Check CPU”."]
    assert status() == "Last workflow completed “Check laptop”. 1 of 1 steps succeeded."


@pytest.mark.parametrize(("state", "expected"), [
    ("WAITING_CONFIRMATION", "Waiting for your approval"),
    ("STOP_REQUESTED", "Stop requested"), ("CANCELLED", "Last workflow stopped"),
    ("FAILED", "Last workflow failed"), ("PARTIAL", "Last workflow partially completed"),
    ("VERIFICATION_REQUIRED", "Last workflow needs verification"),
])
def test_status_reports_exact_observed_state(state, expected):
    presentation.task_event("one", goal="Prepare a file", total=3, finished=1, step="Save file", status=state)
    assert expected in action.current_task_progress()
    assert "1 of 3 steps succeeded" in action.current_task_progress()


def test_explicit_id_still_uses_saved_task_lookup(monkeypatch):
    saved = {"id": "task-7", "goal": "Earlier work", "done": 1, "total": 3}
    lookup = Mock(side_effect=[saved, None])
    monkeypatch.setattr(action, "get_task_engine", lambda: SimpleNamespace(status=lookup))
    assert json.loads(action.task_executor({"manage": "status", "task_id": "task-7"})) == saved
    assert action.task_executor({"manage": "status", "task_id": "absent"}) == "There is no saved task with that id."
