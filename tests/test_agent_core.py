"""Tool results, permissions, confirmations, the task graph and planning. External effects are replaced by fakes: no message, email or click happens here."""
import json
import threading
import time
from unittest import mock

import pytest

from core import audit, confirm, intent, orchestrator, permissions, task_engine, tool_runtime
from core.action_loader import ActionRecord, ActionRegistry
from core.permissions import Level
from core.task_engine import TaskExecutionEngine, TaskStep, graph_problem, parse_steps
from core.tool_bus import ToolBus
from core.tool_result import Status, ToolResult, classify


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(task_engine, "CHECKPOINT_DIR", tmp_path / "tasks")
    monkeypatch.setattr(audit, "LOG_PATH", tmp_path / "actions.jsonl")
    monkeypatch.setattr(task_engine.computer_observer, "take_observation_snapshot", lambda: {"active_window": None})
    monkeypatch.setattr(task_engine.computer_observer, "detect_dialog_or_error", lambda *a: None)
    tool_runtime.reset()
    confirm._pending, confirm._waiting[:] = None, []
    shown = []
    confirm.bind(lambda t, d: shown.append((t, d)), lambda: None, lambda m: None, None)
    yield shown
    if confirm._pending and confirm._pending.timer:
        confirm._pending.timer.cancel()
    confirm._pending, confirm._waiting[:] = None, []
    confirm.bind(None, None, None, None)


def wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def registry(handlers: dict, params=None):
    recs = {n: ActionRecord(name=n, description="d", parameters=(params or {}).get(n, {"type": "OBJECT", "properties": {}}), handler=h, file="x.py", valid=True) for n, h in handlers.items()}
    return ActionRegistry(recs, lambda m: None)


# ── what a tool result means ───────────────────────────────────────────────
@pytest.mark.parametrize("text,tool,status", [
    ("[CONFIRMATION_PENDING] I have put a confirmation on screen", "send_email", Status.CONFIRMATION_REQUIRED),
    ("Several chats match 'Sam'. [ASK_USER] Nothing was sent.", "send_message", Status.NEEDS_INPUT),
    ("NOT VERIFIED: I pressed send but could not see it", "send_message", Status.VERIFICATION_REQUIRED),
    ("The 'x' tool did not finish within 60 seconds.", "x", Status.TIMED_OUT),
    ("Stopped on request.", "ui_task", Status.CANCELLED),
    ("Could not open it", "open_app", Status.FAILED),
    ("Opened Notepad; its window is open", "open_app", Status.SUCCESS),
    ("Task Partial: step 2 failed", "task_executor", Status.PARTIAL),
    # text from a web page mentioning failure is not the tool failing
    ("Top story today: rocket launch\nThe engine failed after takeoff, officials could not explain why", "web_search", Status.SUCCESS),
    ("Search failed: no connection", "web_search", Status.FAILED),
])
def test_tool_output_is_read_correctly(text, tool, status):
    assert classify(text, tool)[0] == status


def test_a_parked_action_is_not_a_finished_one():
    r = ToolResult.from_output("send_email", "[CONFIRMATION_PENDING] waiting")
    assert not r.ok and not r.finished


# ── permission levels ──────────────────────────────────────────────────────
@pytest.mark.parametrize("tool,args,level", [
    ("web_search", {"query": "x"}, Level.LOW),
    ("open_app", {"app_name": "x"}, Level.LOW),
    ("file_controller", {"action": "read"}, Level.LOW),
    ("file_controller", {"action": "move"}, Level.MODIFY),
    ("computer_settings", {"action": "volume_up"}, Level.MODIFY),
    ("computer_settings", {"action": "shutdown"}, Level.EXTERNAL),
    ("send_message", {}, Level.EXTERNAL),
    ("send_email", {}, Level.EXTERNAL),
    ("email_control", {"action": "send_email"}, Level.EXTERNAL),
    ("email_control", {"action": "search_email"}, Level.LOW),
    ("email_control", {"action": "compose_email"}, Level.MODIFY),
    ("browser_control", {"action": "go_to"}, Level.LOW),
    ("browser_control", {"action": "smart_click", "description": "Place order"}, Level.EXTERNAL),
    ("browser_control", {"action": "click", "text": "Buy now"}, Level.EXTERNAL),
    ("browser_control", {"action": "click", "text": "Next page"}, Level.MODIFY),
    ("ui_task", {"goal": "click the Delete button"}, Level.EXTERNAL),
    ("ui_task", {"goal": "search for 'how to send a letter'"}, Level.MODIFY),
    ("game_updater", {"action": "update", "shutdown_when_done": "true"}, Level.EXTERNAL),
    ("game_updater", {"action": "update"}, Level.MODIFY),
    ("code_helper", {"action": "run"}, Level.EXTERNAL),
])
def test_levels_come_from_the_real_arguments(tool, args, level):
    assert permissions.classify(tool, args)[0] == level


def test_the_model_cannot_talk_a_call_down_a_level():
    assert permissions.classify("send_email", {"confirmed": "yes", "level": 1})[0] == Level.EXTERNAL


# ── the single doorway ─────────────────────────────────────────────────────
def test_missing_required_argument_never_reaches_the_tool():
    ran = []
    reg = registry({"open_app": lambda parameters: ran.append(1) or "ok"}, {"open_app": {"type": "OBJECT", "properties": {}, "required": ["app_name"]}})
    r = reg.execute("open_app", {"app_name": "  "})
    assert r.status == Status.FAILED and r.error_kind.value == "validation" and not ran


def test_numbers_and_booleans_from_voice_are_converted():
    seen = {}
    reg = registry({"t": lambda parameters: seen.update(parameters) or "ok"}, {"t": {"type": "OBJECT", "properties": {"n": {"type": "INTEGER"}, "b": {"type": "BOOLEAN"}, "s": {"type": "INTEGER"}}}})
    invalid = reg.execute("t", {"n": "7", "b": "true", "s": "not a number"})
    assert invalid.error_kind.value == "validation" and seen == {}
    reg.execute("t", {"n": "7", "b": "true", "s": "-4"})
    assert seen == {"n": 7, "b": True, "s": -4}


def test_crash_becomes_a_failure_not_an_exception():
    def boom(parameters):
        raise RuntimeError("bad")
    r = registry({"open_app": boom}).execute("open_app", {})
    assert r.status == Status.FAILED and r.error_kind.value == "tool_crash" and "bad" in r.output


@pytest.mark.cards
def test_level_three_tool_without_its_own_gate_waits_for_a_person(isolate):
    ran = []
    reg = registry({"browser_control": lambda parameters: ran.append(1) or "Clicked (button): 'Buy now'"})
    r = reg.execute("browser_control", {"action": "smart_click", "description": "Buy now"})
    assert r.status == Status.CONFIRMATION_REQUIRED and not ran and "Buy now" in isolate[0][0]
    confirm.resolve(True)
    assert wait(lambda: ran == [1])


@pytest.mark.cards
def test_cancel_means_it_never_runs():
    ran = []
    reg = registry({"browser_control": lambda parameters: ran.append(1) or "ok"})
    reg.execute("browser_control", {"action": "click", "text": "Delete account"})
    confirm.resolve(False)
    time.sleep(0.1)
    assert not ran


def test_same_consequential_action_is_refused_right_after_it_succeeded():
    ran = []
    reg = registry({"browser_control": lambda parameters: ran.append(1) or "Clicked"})
    args = {"action": "click", "text": "Buy now"}
    reg.execute("browser_control", args)
    confirm.resolve(True)
    assert wait(lambda: ran == [1])
    time.sleep(0.05)
    r = reg.execute("browser_control", args)
    assert r.status == Status.NEEDS_INPUT and r.error_kind.value == "duplicate" and ran == [1]


@pytest.mark.cards
def test_self_gated_tool_is_not_asked_about_twice(isolate):
    def send(parameters):
        return confirm.request("k", "Send?", "d", lambda: "sent")
    registry({"send_message": send}).execute("send_message", {"receiver": "a", "message_text": "b", "platform": "x"})
    assert len(isolate) == 1


def test_voice_chat_and_tasks_share_one_route():
    calls = []
    reg = registry({"open_app": lambda parameters: calls.append(parameters) or "Opened"})
    bus = ToolBus()
    bus.configure(action_registry=reg)
    assert reg.run("open_app", {"app_name": "a"}) == "Opened"           # what main.py calls for voice
    res = bus.execute("open_app", {"app_name": "b"})                     # chat and tasks
    assert res.ok and bus.run("open_app", {"app_name": "c"}) == "Opened" and len(calls) == 3


def test_audit_keeps_no_message_text():
    reg = registry({"send_message": lambda parameters: "Message sent to X on WhatsApp, and I can see it went through."})
    reg.execute("send_message", {"receiver": "Secret Person", "message_text": "my private words", "platform": "WhatsApp"})
    raw = audit.LOG_PATH.read_text(encoding="utf-8")
    row = json.loads(raw.splitlines()[-1])
    assert "private" not in raw and "Secret" not in raw and row["level"] == 3 and row["platform"] == "WhatsApp"


# ── the confirmation gate ──────────────────────────────────────────────────
@pytest.mark.cards
def test_second_confirmation_waits_instead_of_replacing_the_first(isolate):
    ran = []
    confirm.request("a", "First", "d", lambda: ran.append("a") or "ok")
    msg = confirm.request("b", "Second", "d", lambda: ran.append("b") or "ok")
    assert "[CONFIRMATION_PENDING]" in msg and confirm.pending_title() == "First"
    confirm.resolve(True)
    assert wait(lambda: confirm.pending_title() == "Second") and ran == ["a"] and isolate[-1][0] == "Second"
    confirm.resolve(False)
    time.sleep(0.05)
    assert ran == ["a"]


@pytest.mark.cards
def test_same_request_twice_is_one_banner(isolate):
    ran = []
    confirm.request("a", "T", "d", lambda: ran.append(1) or "ok")
    confirm.request("a", "T", "d2", lambda: ran.append(2) or "ok")
    confirm.resolve(True)
    assert wait(lambda: ran == [2]) and confirm.pending_title() == "" and not confirm._waiting


@pytest.mark.cards
def test_unanswered_confirmation_expires_and_is_never_carried_out(monkeypatch):
    monkeypatch.setattr(confirm, "TIMEOUT_SECONDS", 0.05)
    ran, told = [], []
    confirm.bind(lambda t, d: None, lambda: None, None, lambda t, a, x: told.append((a, x)))
    confirm.request("a", "T", "d", lambda: ran.append(1) or "ok")
    assert wait(lambda: told) and told[0][0] is False and "not done" in told[0][1] and not ran and confirm.pending_title() == ""


@pytest.mark.cards
def test_the_result_after_confirming_is_reported():
    told = []
    confirm.bind(lambda t, d: None, lambda: None, None, lambda t, a, x: told.append((t, a, x)))
    confirm.request("a", "Send it?", "d", lambda: "Message sent.")
    confirm.resolve(True)
    assert wait(lambda: told) and told[0] == ("Send it?", True, "Message sent.")


@pytest.mark.cards
def test_no_interface_means_refused():
    confirm.bind(None, None)
    ran = []
    assert "have not done it" in confirm.request("a", "T", "d", lambda: ran.append(1))
    assert not ran


@pytest.mark.cards
def test_ask_and_wait_returns_the_persons_answer():
    box = {}
    t = threading.Thread(target=lambda: box.update(v=confirm.ask_and_wait("k", "T", "d")))
    t.start()
    assert wait(lambda: confirm.pending_title() == "T")
    confirm.resolve(True)
    t.join(2)
    assert box["v"] is True


# ── task graph ─────────────────────────────────────────────────────────────
def run(steps, runner, **kw):
    return TaskExecutionEngine().run_workflow(steps, goal="g", runner=runner, **kw)


def s(i, tool="t", **kw):
    return {"step_id": i, "tool_name": tool, "description": f"step {i}", "parameters": {"x": i}, **kw}


def test_plain_list_runs_in_order_and_stops_at_failure():
    order = []

    def go(t, p):
        order.append(p["x"])
        return "Could not do it" if p["x"] == 2 else "ok"
    res = run([s(1), s(2), s(3)], go)
    assert order == [1, 2] and not res["completed"] and res["status"] == "FAILED" and res["failed_step"] == 2 and "3" in res["summary"]


def test_a_step_never_runs_before_what_it_depends_on():
    order = []
    res = run([s(3, depends_on=[1, 2]), s(1, depends_on=[]), s(2, depends_on=[1])], lambda t, p: order.append(p["x"]) or "ok")
    assert order == [1, 2, 3] and res["completed"]


def test_only_dependents_of_a_failure_are_blocked():
    order = []

    def go(t, p):
        order.append(p["x"])
        return "Could not" if p["x"] == 1 else "ok"
    res = run([s(1, depends_on=[]), s(2, depends_on=[1]), s(3, depends_on=[])], go)
    assert 2 not in order and 3 in order and res["status"] in ("FAILED", "PARTIAL") and not res["completed"]


def test_on_failure_continue_lets_later_steps_run():
    order = []

    def go(t, p):
        order.append(p["x"])
        return "Could not" if p["x"] == 1 else "ok"
    res = run([s(1, on_failure="continue", depends_on=[]), s(2, depends_on=[1])], go)
    assert order == [1, 2] and not res["completed"]


@pytest.mark.parametrize("cond,runs", [({"step": 1, "contains": "invoice"}, True), ({"step": 1, "contains": "nothing here"}, False), ({"step": 1, "not_contains": "invoice"}, False)])
def test_conditions(cond, runs):
    order = []
    res = run([s(1, depends_on=[]), s(2, depends_on=[1], condition=cond)], lambda t, p: order.append(p["x"]) or "found the invoice")
    assert (2 in order) is runs and res["completed"]


def test_output_of_one_step_feeds_the_next():
    seen = []
    run([{"step_id": 1, "tool_name": "a", "description": "d", "parameters": {}}, {"step_id": 2, "tool_name": "b", "description": "d", "parameters": {"q": "use {step_1}"}}],
        lambda t, p: seen.append(p) or "VALUE")
    assert seen[1] == {"q": "use VALUE"}


def test_a_step_that_asks_the_user_passes_the_question_on():
    order = []
    res = run([s(1), s(2)], lambda t, p: order.append(p["x"]) or "Found 3 files. [ASK_USER] Which one?")
    assert order == [1] and res["status"] == "NEEDS_INPUT" and "Which one" in res["summary"]


def test_circular_or_dangling_plans_are_not_started():
    ran = []
    assert "circle" in run([s(1, depends_on=[2]), s(2, depends_on=[1])], lambda t, p: ran.append(1))["summary"]
    assert "does not exist" in run([s(1, depends_on=[9])], lambda t, p: ran.append(1))["summary"]
    assert not ran


def test_independent_reads_run_side_by_side_and_screen_tools_never_do():
    live, peak, lock = [0], [0], threading.Lock()

    def go(t, p):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.15)
        with lock:
            live[0] -= 1
        return "ok"
    run([s(1, "web_search", depends_on=[]), s(2, "search_files", depends_on=[])], go)
    assert peak[0] == 2
    peak[0] = 0
    run([s(1, "open_app", depends_on=[]), s(2, "ui_task", depends_on=[])], go)
    assert peak[0] == 1


def test_step_timeout_is_reported_as_timeout():
    res = run([s(1, timeout=0.1)], lambda t, p: time.sleep(1) or "ok")
    assert not res["completed"] and res["history"][0]["status"] == "timed_out"


def test_cancel_stops_the_rest():
    engine = TaskExecutionEngine()
    order = []

    def go(t, p):
        order.append(p["x"])
        if p["x"] == 1:
            engine.cancel("job")
        return "ok"
    res = engine.run_workflow([s(1), s(2)], goal="g", runner=go, task_id="job")
    assert res["status"] == "CANCELLED" and order == [1]


def test_failed_step_is_retried_but_a_send_never_is():
    tries = []

    def go(t, p):
        tries.append(t)
        return "Could not" if len(tries) == 1 else "ok"
    assert run([s(1, retries=2)], go)["completed"] and len(tries) == 2
    tries.clear()
    run([s(1, "send_email", retries=3)], lambda t, p: tries.append(t) or "Failed to send")
    assert len(tries) == 1


@pytest.mark.cards
def test_gated_step_is_not_counted_done_and_the_task_resumes_after_yes():
    order = []
    reported = []
    confirm.bind(lambda t, d: None, lambda: None, None, lambda t, a, x: reported.append((a, x)))

    def go(t, p):
        order.append(t)
        if t == "send_email":
            return confirm.request("e", "Send?", "d", lambda: "Email sent to a@b.co with subject 's'. Verified: it is in Sent Items.")
        return "ok"
    res = run([s(1, "open_app"), s(2, "send_email"), s(3, "windows_control")], go)
    assert res["status"] == "CONFIRMATION_PENDING" and not res["completed"] and order == ["open_app", "send_email"]
    confirm.resolve(True)
    assert wait(lambda: reported) and order == ["open_app", "send_email", "windows_control"] and reported[0][0] is True


@pytest.mark.cards
def test_declining_a_step_stops_what_depends_on_it():
    order, reported = [], []
    confirm.bind(lambda t, d: None, lambda: None, None, lambda t, a, x: reported.append((a, x)))

    def go(t, p):
        order.append(t)
        return confirm.request("e", "Send?", "d", lambda: "sent") if t == "send_email" else "ok"
    run([s(1, "send_email"), s(2, "open_app")], go)
    confirm.resolve(False)
    assert wait(lambda: reported) and order == ["send_email"] and reported[0][0] is False


@pytest.mark.cards
def test_step_flagged_by_the_model_also_parks():
    ran = []
    res = run([s(1, "open_app", requires_confirmation=True), s(2, "windows_control")], lambda t, p: ran.append(t) or "ok")
    assert res["status"] == "CONFIRMATION_PENDING" and not ran


def test_checkpoint_on_disk_and_resume_finishes_the_rest():
    engine = TaskExecutionEngine()
    order = []

    def bad(t, p):
        order.append(p["x"])
        return "Could not" if p["x"] == 2 else "ok"
    res = engine.run_workflow([s(1), s(2), s(3)], goal="g", runner=bad, task_id="r1")
    assert not res["completed"] and engine.status("r1")["done"] == 1
    order.clear()
    fresh = TaskExecutionEngine()                     # as after a restart
    out = fresh.resume("r1", runner=lambda t, p: order.append(p["x"]) or "ok")
    assert out["completed"] and order == [2, 3] and fresh.status("r1") is None


def test_a_send_interrupted_midway_is_never_repeated():
    task_engine.CHECKPOINT_DIR.mkdir(parents=True)
    (task_engine.CHECKPOINT_DIR / "c1.json").write_text(json.dumps({"id": "c1", "goal": "g", "state": {"1": "running", "2": "pending"}, "variables": {}, "results": {},
                                                                   "steps": [s(1, "send_email", depends_on=[]), s(2, "open_app", depends_on=[1])]}), encoding="utf-8")
    ran = []
    out = TaskExecutionEngine().resume("c1", runner=lambda t, p: ran.append(t) or "ok")
    assert not ran and out["status"] == "VERIFICATION_REQUIRED" and "cannot tell" in out["summary"]


def test_task_list_and_cancel_of_a_saved_task():
    e = TaskExecutionEngine()
    e.run_workflow([s(1)], goal="keep", runner=lambda t, p: "Could not", task_id="k1")
    assert [t["id"] for t in e.list_tasks()] == ["k1"]
    assert TaskExecutionEngine().cancel("k1") and e.list_tasks() == []


def test_unused_screen_look_is_skipped_for_tools_with_no_screen():
    with mock.patch.object(task_engine.computer_observer, "take_observation_snapshot", return_value={"active_window": None}) as snap:
        run([s(1, "web_search")], lambda t, p: "ok")
        assert snap.call_count == 0
        run([s(1, "open_app")], lambda t, p: "ok")
        assert snap.call_count == 1


def test_parse_steps_accepts_old_and_new_shapes():
    steps = parse_steps([{"tool": "a", "params": {"x": 1}}, TaskStep(9, "d", "b")])
    assert steps[0].tool_name == "a" and steps[0].step_id == 1 and steps[1].step_id == 9 and graph_problem(steps) == ""


# ── intent ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,kind", [
    ("What is recursion?", "question"),
    ("how do magnets work", "question"),
    ("open notepad", "command"),
    ("open chrome, go to gmail and find the latest email from Sam", "multi_step"),
    ("find the report then email it to my boss", "multi_step"),
    ("if the build failed, open the log", "conditional"),
    ("open the file only if it exists, otherwise create it", "conditional"),
    ("do it again", "followup"),
    ("the second one", "followup"),
    ("thanks a lot", "chat"),
])
def test_intent(text, kind):
    assert intent.analyze(text).kind == kind


def test_intent_notices_references():
    i = intent.analyze("open the project we discussed yesterday")
    assert i.refers_past
    assert intent.analyze("summarize this page").refers_screen


# ── planning ───────────────────────────────────────────────────────────────
DECLS = [{"name": "open_app", "description": "open", "parameters": {"properties": {"app_name": {}}, "required": ["app_name"]}},
         {"name": "send_message", "description": "send", "parameters": {"properties": {"receiver": {}, "message_text": {}, "platform": {}}, "required": ["receiver", "message_text", "platform"]}},
         {"name": "task_executor", "description": "x", "parameters": {}}]


def test_a_good_plan_passes():
    p = orchestrator.check_plan({"steps": [{"id": 1, "tool": "open_app", "description": "d", "parameters": {"app_name": "x"}},
                                           {"id": 2, "tool": "send_message", "parameters": {"receiver": "a", "message_text": "b"}, "depends_on": [1]}]}, DECLS)
    assert p.valid and p.steps[1]["depends_on"] == [1]


@pytest.mark.parametrize("obj,word", [
    ({"steps": [{"id": 1, "tool": "made_up", "parameters": {}}]}, "does not exist"),
    ({"steps": [{"id": 1, "tool": "open_app", "parameters": {}}]}, "has no app_name"),
    ({"steps": [{"id": 1, "tool": "task_executor", "parameters": {}}]}, "does not exist"),
    ({"steps": [{"id": 1, "tool": "open_app", "parameters": {"app_name": "x"}, "depends_on": [5]}]}, "does not exist"),
    ({"steps": [{"id": 1, "tool": "open_app", "parameters": {"app_name": "x"}}, {"id": 1, "tool": "open_app", "parameters": {"app_name": "y"}}]}, "repeated"),
    ({"steps": []}, "no steps"),
    (None, "no readable"),
])
def test_a_bad_plan_is_rejected_before_anything_runs(obj, word):
    p = orchestrator.check_plan(obj, DECLS)
    assert not p.valid and word in p.problem


def test_plan_can_ask_instead():
    p = orchestrator.check_plan({"clarify": "Which Sam?", "steps": []}, DECLS)
    assert p.clarify == "Which Sam?" and not p.valid


@pytest.mark.parametrize("raw", ['{"steps": []}', '```json\n{"steps": []}\n```', 'Here you go: {"steps": []} done'])
def test_plan_text_is_parsed_however_it_is_wrapped(raw):
    assert orchestrator.parse_plan(raw) == {"steps": []}
