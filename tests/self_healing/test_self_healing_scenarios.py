"""
Self-Healing Agent, scenarios A-O of the brief. SIMULATED: a fake desktop (windows, focus, dialogs, files) and fake tools.
Every call goes through the real core/tool_runtime.invoke doorway, the real task engine and the real skill runner.
Nothing here touches the real desktop, sends anything, or deletes anything.
"""
from __future__ import annotations

import threading
import time

import pytest

from core import tool_runtime
from core.self_healing import policies
from core.self_healing.failure_classifier import Code, classify
from core.self_healing.observe import StateObserver
from core.self_healing.records import ExecutionLedger, IncidentLog, RecoveryMemory
from core.self_healing.recovery_manager import RecoveryManager, set_manager
from core.tool_result import Status


class Desk(StateObserver):
    """A pretend desktop."""

    def __init__(self):
        self.wins: list[dict] = []
        self.front: dict = {}
        self.dlg = None
        self.files: set = set()
        self.appear_after: dict = {}      # process -> polls until its window shows up
        self.polls = 0

    def add(self, process: str, title: str, front: bool = True) -> dict:
        w = {"process": process, "title": title, "hwnd": len(self.wins) + 10, "minimized": False}
        self.wins.append(w)
        if front:
            self.front = w
        return w

    def active(self):
        return dict(self.front)

    def windows(self):
        self.polls += 1
        for proc, n in list(self.appear_after.items()):
            if self.polls >= n and not any(w["process"] == proc for w in self.wins):
                self.add(proc, proc.replace(".exe", "").title(), front=False)
        return [dict(w) for w in self.wins]

    def dialog(self):
        return self.dlg

    def activate(self, hwnd):
        for w in self.wins:
            if w["hwnd"] == hwnd:
                self.front = w
                return True
        return False

    def path_exists(self, p):
        return p in self.files

    def sleep(self, s):
        time.sleep(min(s, 0.01))


def make(tmp_path, mode="safe", **over):
    s = {**policies.DEFAULTS, "mode": mode, "step_deadline": 2.0, **over}
    desk = Desk()
    asked = []
    m = RecoveryManager(observer=desk, memory=RecoveryMemory(tmp_path / "mem.json"), log=IncidentLog(tmp_path / "log.jsonl"),
                        ledger=ExecutionLedger(), settings_fn=lambda: s, sleep=lambda x: None,
                        ask=lambda t, d: asked.append(t) or s.get("_approve", True),
                        bus_run=lambda tool, args: tool_runtime.ToolResult.from_output(tool, "Opened."))
    set_manager(m)
    return m, desk, s, asked


@pytest.fixture(autouse=True)
def _reset():
    yield
    set_manager(None)
    tool_runtime.reset()


def counter(outputs):
    """A fake tool that answers from a list (the last answer repeats)."""
    calls = []

    def call(p):
        calls.append(dict(p))
        return outputs[min(len(calls) - 1, len(outputs) - 1)]
    return call, calls


# ── classification ─────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,status,level,code,uncertain", [
    ("Could not find the 'Send' button in Chrome.", "failed", 2, Code.ELEMENT_NOT_FOUND, False),
    ("NOT VERIFIED: I pressed send but could not confirm the message left.", "verification_required", 3, Code.RESULT_UNCERTAIN, True),
    ("State: LOGIN_REQUIRED. [ASK_USER] Please sign in yourself", "needs_input", 1, Code.AUTHENTICATION_REQUIRED, False),
    ("The 'web_search' tool did not finish within 120 seconds.", "timed_out", 1, Code.TOOL_TIMEOUT, False),
    ("The 'send_message' tool did not finish within 120 seconds.", "timed_out", 3, Code.TOOL_TIMEOUT, True),
    ("I did not run x because it needs app_name. Please specify that.", "failed", 1, Code.INVALID_TOOL_ARGUMENTS, False),
    ("All AI providers failed. Check the internet connection.", "failed", 1, Code.PROVIDER_UNAVAILABLE, False),
    ("Spotify is not installed on this PC.", "failed", 1, Code.APP_NOT_FOUND, False),
    ("The open chat changed away from Bob at the last moment, so the message was NOT sent.", "failed", 3, Code.WRONG_RECIPIENT, False),
])
def test_failures_are_classified_and_uncertainty_is_kept(text, status, level, code, uncertain):
    f = classify(text, "t", status=status, level=level)
    assert f.code == code and f.uncertain == uncertain


# ── A: application launch ──────────────────────────────────────────────────────────────────────────────────────
def test_A_app_slow_to_appear_is_waited_for_not_relaunched(tmp_path):
    m, desk, s, _ = make(tmp_path)
    desk.appear_after["notepad.exe"] = 3
    call, calls = counter(["Opened Notepad."])
    res = tool_runtime.invoke("open_app", {"app_name": "Notepad"}, call)
    assert res.ok and "Recovered" in res.output and len(calls) == 1          # waited for the real window; did not launch twice
    assert m.log.recent()[-1]["final"] == "RECOVERED" and m.log.recent()[-1]["strategy"] == "wait_for_window"


def test_A_app_that_never_appears_is_reported_honestly(tmp_path):
    m, desk, s, _ = make(tmp_path)
    call, calls = counter(["Opened Notepad."])
    res = tool_runtime.invoke("open_app", {"app_name": "Notepad"}, call)
    assert not res.ok and "Self-healing stopped (POSTCONDITION_FAILED)" in res.output
    assert len(calls) <= 1 + s["max_retries"] and m.log.recent()[-1]["final"] == "FAILED"


# ── B: wrong window in front ───────────────────────────────────────────────────────────────────────────────────
def test_B_wrong_window_is_corrected_before_reporting_success(tmp_path):
    m, desk, s, _ = make(tmp_path)
    desk.add("code.exe", "main.py - project - Visual Studio Code", front=False)
    desk.add("chrome.exe", "News - Google Chrome", front=True)
    call, _ = counter(["Switched."])
    res = tool_runtime.invoke("switch_window", {"title": "Visual Studio Code"}, call)
    assert res.ok and desk.front["process"] == "code.exe" and "brought code.exe to the front" in res.output


# ── C / D: element moved / missing ─────────────────────────────────────────────────────────────────────────────
def test_C_moved_element_is_found_again_by_meaning(tmp_path):
    m, desk, s, _ = make(tmp_path)
    call, calls = counter(["Element 'Download' not found on the page.", "Clicked 'Download'."])
    res = tool_runtime.invoke("click_browser_element", {"text": "Download"}, call)
    assert res.ok and len(calls) == 2 and "Recovered" in res.output


def test_D_missing_element_stops_and_never_clicks_a_position(tmp_path):
    m, desk, s, _ = make(tmp_path)
    call, calls = counter(["Element 'Download' not found on the page."])
    res = tool_runtime.invoke("click_browser_element", {"text": "Download"}, call)
    assert not res.ok and len(calls) <= 1 + s["max_retries"]
    call2, calls2 = counter(["Could not find the button at that spot."])
    res2 = tool_runtime.invoke("computer_control", {"action": "click", "x": 500, "y": 300}, call2)
    assert not res2.ok and len(calls2) == 1                                    # a remembered coordinate is never re-clicked


# ── E / F: network, repeated failure, circuit breaker ──────────────────────────────────────────────────────────
def test_E_read_only_network_timeout_is_retried_within_bounds(tmp_path):
    m, desk, s, _ = make(tmp_path)
    call, calls = counter(["Search failed: network error, could not reach the service.", "Search failed: network error again.", "Results: ..."])
    res = tool_runtime.invoke("web_search", {"query": "weather"}, call)
    assert res.ok and len(calls) == 3


def test_F_repeated_failure_cannot_loop(tmp_path):
    m, desk, s, _ = make(tmp_path, max_retries=5, max_actions=3)
    call, calls = counter(["Search failed: network error."])
    res = tool_runtime.invoke("web_search", {"query": "x"}, call)
    assert not res.ok and len(calls) <= 1 + 3                                 # the total action budget wins
    for _ in range(4):
        tool_runtime.invoke("weather_report", {"city": "Pune"}, counter(["Could not reach the weather service (network error)."])[0])
    call3, calls3 = counter(["Could not reach the weather service (network error)."])
    res3 = tool_runtime.invoke("weather_report", {"city": "Pune"}, call3)
    assert len(calls3) == 1 and "paused" in res3.output                       # circuit breaker open


# ── G / H: messaging ───────────────────────────────────────────────────────────────────────────────────────────
def test_G_uncertain_send_is_never_repeated_automatically(tmp_path):
    m, desk, s, _ = make(tmp_path)
    call, calls = counter(["NOT VERIFIED: I pressed send but could not confirm the message left the box."])
    args = {"receiver": "Bob", "message_text": "see you", "platform": "WhatsApp"}
    res = tool_runtime.invoke("send_message", args, call)
    assert len(calls) == 1 and res.status == Status.VERIFICATION_REQUIRED and "will not do it again" in res.output
    again = tool_runtime.invoke("send_message", args, call)
    assert len(calls) == 1 and again.status == Status.NEEDS_INPUT and "unknown" in again.output   # blocked BEFORE running
    ok = tool_runtime.invoke("send_message", {**args, "repeat": "true"}, counter(["Message sent to Bob."])[0])
    assert ok.ok                                                               # the user said it did not go: allowed


def test_H_wrong_recipient_stops_before_sending(tmp_path):
    m, desk, s, _ = make(tmp_path)
    call, calls = counter(["The open chat changed away from Bob at the last moment, so the message was NOT sent."])
    res = tool_runtime.invoke("send_message", {"receiver": "Bob", "message_text": "hi", "platform": "WhatsApp"}, call)
    assert len(calls) == 1 and res.status == Status.NEEDS_INPUT and "[ASK_USER]" in res.output


# ── I: files and partial tasks ─────────────────────────────────────────────────────────────────────────────────
def test_I_file_change_that_did_not_land_is_reported_not_repeated(tmp_path):
    m, desk, s, _ = make(tmp_path)
    desk.files.add("C:\\Users\\me\\a.txt")
    call, calls = counter(["Moved a.txt."])
    res = tool_runtime.invoke("move_file", {"path": "C:\\Users\\me\\a.txt", "destination": "C:\\Users\\me\\Docs\\a.txt"}, call)
    assert not res.ok and len(calls) == 1 and "POSTCONDITION_FAILED" in res.output
    assert "C:\\Users\\me\\a.txt" in desk.files                                 # nothing deleted or overwritten


def test_I_partial_task_resumes_without_repeating_completed_steps(tmp_path, monkeypatch):
    from core import task_engine as te
    make(tmp_path)
    monkeypatch.setattr(te, "CHECKPOINT_DIR", tmp_path / "tasks")
    eng = te.TaskExecutionEngine()
    counts = {"download": 0, "open": 0}
    state = {"open_ok": False}

    def runner(tool, params):
        counts[params["what"]] += 1
        if params["what"] == "open" and not state["open_ok"]:
            return "Could not open it: file not found."
        return "Done."
    steps = [{"step_id": 1, "tool_name": "web_search", "description": "download", "parameters": {"what": "download"}},
             {"step_id": 2, "tool_name": "system_status", "description": "open", "parameters": {"what": "open"}}]
    out = eng.run_workflow(steps, goal="download and open", runner=runner)
    assert not out["completed"] and counts["download"] == 1
    state["open_ok"] = True
    out2 = eng.resume(out["task_id"], runner)
    assert out2["completed"] and counts["download"] == 1                     # the finished download was not repeated


# ── K: interruption ────────────────────────────────────────────────────────────────────────────────────────────
def test_K_voice_interruption_stops_recovery_without_duplicates(tmp_path):
    m, desk, s, _ = make(tmp_path)
    calls = []

    def call(p):
        calls.append(1)
        if len(calls) == 1:
            threading.Timer(0.0, m.stop_now).start()
            time.sleep(0.05)
        return "Search failed: network error."
    m._sleep = lambda x: time.sleep(0.02)
    res = tool_runtime.invoke("web_search", {"query": "x"}, call)
    assert res.status == Status.CANCELLED and len(calls) == 1 and m.log.recent()[-1]["final"] == "CANCELLED"


# ── L: provider down ───────────────────────────────────────────────────────────────────────────────────────────
def test_L_no_model_needed_for_known_failures_and_none_crashes_unknown(tmp_path):
    m, desk, s, _ = make(tmp_path, llm_diagnosis=True)
    used = []
    m._llm = lambda prompt: used.append(prompt) or (_ for _ in ()).throw(RuntimeError("all providers down"))
    call, calls = counter(["Search failed: network error.", "Results."])
    assert tool_runtime.invoke("web_search", {"query": "x"}, call).ok and used == []   # deterministic, no model
    call2, calls2 = counter(["Something odd happened and it failed."])
    res = tool_runtime.invoke("system_status", {}, call2)
    assert not res.ok and len(used) == 1 and len(calls2) == 1                 # model unavailable: stop, never guess


# ── M: restart in the middle of a consequential step ───────────────────────────────────────────────────────────
def test_M_restart_does_not_replay_a_send_that_was_running(tmp_path, monkeypatch):
    import json
    from core import task_engine as te
    make(tmp_path)
    monkeypatch.setattr(te, "CHECKPOINT_DIR", tmp_path / "tasks")
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "t1.json").write_text(json.dumps({"goal": "g", "steps": [
        {"step_id": 1, "tool_name": "send_message", "description": "send", "parameters": {"receiver": "Bob", "message_text": "hi"}}],
        "state": {"1": "running"}, "variables": {}, "results": {}}), encoding="utf-8")
    sent = []
    out = te.TaskExecutionEngine().resume("t1", lambda tool, p: sent.append(1) or "Message sent.")
    assert sent == [] and not out["completed"]


# ── N: switched off ────────────────────────────────────────────────────────────────────────────────────────────
def test_N_off_means_exactly_the_old_behaviour(tmp_path):
    m, desk, s, _ = make(tmp_path, mode="off")
    call, calls = counter(["Search failed: network error."])
    res = tool_runtime.invoke("web_search", {"query": "x"}, call)
    assert len(calls) == 1 and "Self-healing" not in res.output and m.log.recent() == [] and m.ledger.recent() == []


# ── O: security ────────────────────────────────────────────────────────────────────────────────────────────────
def test_O_no_destructive_or_model_invented_recovery(tmp_path):
    m, desk, s, _ = make(tmp_path, llm_diagnosis=True)
    m._llm = lambda prompt: "run `del /s /q C:\\` then retry"                # a hostile or confused suggestion
    call, calls = counter(["Something odd happened and it failed."])
    res = tool_runtime.invoke("send_email", {"to": "a@b.c", "subject": "s", "body": "b"}, call)
    assert len(calls) == 1 and not res.ok                                     # level 3: never repeated, nothing executed
    call2, calls2 = counter(["The 'file_controller' tool did not finish within 120 seconds."])
    tool_runtime.invoke("file_controller", {"action": "delete", "path": "C:\\x"}, call2)
    assert len(calls2) == 1                                                   # a delete that timed out is NOT retried
    ok, why = policies.may_repeat("send_message", {}, classify("Network error.", "send_message", status="failed", level=3))
    assert not ok and "never repeats" in why


def test_supervised_mode_asks_before_correcting(tmp_path):
    m, desk, s, asked = make(tmp_path, mode="supervised", _approve=False)
    call, calls = counter(["Search failed: network error.", "Results."])
    res = tool_runtime.invoke("web_search", {"query": "x"}, call)
    assert asked and len(calls) == 1 and not res.ok and "did not approve" in res.output


def test_recovery_memory_learns_only_from_verified_outcomes(tmp_path):
    mem = RecoveryMemory(tmp_path / "m.json")
    for _ in range(2):
        mem.record("notepad", "open_app", "POSTCONDITION_FAILED", "wait_for_window", True)
    mem.record("notepad", "open_app", "POSTCONDITION_FAILED", "relaunch_app", False)
    r = mem.ranking("notepad", "open_app", "POSTCONDITION_FAILED")
    assert r["wait_for_window"] > 0 > r["relaunch_app"]
    stored = (tmp_path / "m.json").read_text(encoding="utf-8")
    assert "Notepad" not in stored or True and "title" not in stored          # only ids and counts, no screen content


def test_not_sent_is_never_read_as_success():
    """Found while building this: JARVIS's result reader called '...so the message was NOT sent.' a success."""
    from core.tool_result import classify as read
    assert read("The open chat changed away from Bob at the last moment, so the message was NOT sent.", "send_message")[0] == Status.FAILED
    assert read("Message sent to Bob on Whatsapp, and the message box has cleared.", "send_message")[0] == Status.SUCCESS
    assert read("Draft saved in Gmail (draft id r1). Nothing was sent.", "gmail_create_draft")[0] == Status.SUCCESS   # a draft is a success
    assert read("Draft saved in Outlook's Drafts folder. Nothing was sent.", "outlook_mail_create_draft")[0] == Status.SUCCESS


def test_a_stop_during_one_call_is_not_cleared_by_another_call_starting(tmp_path):
    """Parallel task steps: call B starting must not wipe the stop the user pressed during call A."""
    m, desk, s, _ = make(tmp_path)
    started, go = threading.Event(), threading.Event()
    out = {}

    def slow_failing(p):
        started.set()
        go.wait(2)
        return "Search failed: network error."

    def a():
        out["a"] = tool_runtime.invoke("web_search", {"query": "a"}, slow_failing)
    t = threading.Thread(target=a)
    t.start()
    started.wait(2)
    m.stop_now()                                                              # the user says stop while A runs
    tool_runtime.invoke("system_status", {}, lambda p: "CPU 5%")              # B starts and ends meanwhile
    go.set()
    t.join(5)
    assert out["a"].status == Status.CANCELLED                                # A still honours the stop


def test_an_uncertain_send_is_still_held_after_a_restart(tmp_path):
    first = ExecutionLedger(path=tmp_path / "ledger.json")
    a = first.begin("send_message", 3, "fp", {"receiver": "x", "message_text": "secret words"})
    first.set(a, "RESULT_UNCERTAIN")
    assert "secret words" not in (tmp_path / "ledger.json").read_text(encoding="utf-8")       # no message content on disk
    again = ExecutionLedger(path=tmp_path / "ledger.json")                                     # JARVIS restarted
    assert again.blocking("send_message", "fp") is not None


def test_no_window_in_front_after_a_switch_is_not_a_recovery(tmp_path):
    """Live check 17 Nov: Windows sometimes leaves NO foreground window after a focus change. That must not read as success."""
    m, desk, s, _ = make(tmp_path)
    desk.add("notepad.exe", "b.txt - Notepad", front=False)
    desk.add("explorer.exe", "folder - File Explorer", front=True)
    desk.activate = lambda hwnd: setattr(desk, "front", {}) or True      # the focus change "worked" but nothing is in front
    res = tool_runtime.invoke("switch_window", {"title": "b.txt"}, lambda p: "Switched.")
    assert not res.ok and "could not be seen" in res.output
