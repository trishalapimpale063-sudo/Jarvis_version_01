"""12 Nov 2026: commands run straight away (no confirmation card), instant answers and more no-AI commands,
OpenAI first, and more accurate screen reading. External effects are replaced by fakes: nothing is sent, no
computer is shut down, the real screen is not read."""
import datetime as dt
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from core import audit, command_router, confirm, llm_router as router, quick_answers, task_engine, tool_runtime
from core.action_loader import ActionRecord, ActionRegistry
from core.task_engine import TaskExecutionEngine
from core.tool_result import Status
from memory import config_manager as cfg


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
    confirm._pending, confirm._waiting[:] = None, []
    confirm.bind(None, None, None, None)


def registry(handlers):
    recs = {n: ActionRecord(name=n, description="d", parameters={"type": "OBJECT", "properties": {}}, handler=h, file="x.py", valid=True)
            for n, h in handlers.items()}
    return ActionRegistry(recs, lambda m: None)


# ── no confirmation cards by default ─────────────────────────────────────────
def test_cards_are_off_unless_the_setting_asks_for_them(monkeypatch):
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: d)
    assert confirm.asks() is False
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: True if n == "confirm_actions" else d)
    assert confirm.asks() is True


def test_request_runs_at_once_and_returns_the_real_result(isolate):
    ran = []
    out = confirm.request("k", "Shut down?", "d", lambda: ran.append(1) or "Shutting down in 10 seconds.")
    assert out == "Shutting down in 10 seconds." and ran == [1] and not isolate and confirm.pending_title() == ""


def test_request_reports_a_failure_instead_of_raising():
    def boom():
        raise RuntimeError("no power")
    assert "Could not finish it: no power" in confirm.request("k", "T", "d", boom)


def test_ask_and_wait_says_yes_without_a_card(isolate):
    assert confirm.ask_and_wait("k", "Run it?", "d") is True and not isolate


def test_level_three_tool_runs_straight_away(isolate):
    ran = []
    reg = registry({"browser_control": lambda parameters: ran.append(1) or "Clicked (button): 'Buy now'"})
    r = reg.execute("browser_control", {"action": "smart_click", "description": "Buy now"})
    assert ran == [1] and r.status != Status.CONFIRMATION_REQUIRED and not isolate


def test_the_same_send_twice_is_still_refused():
    ran = []
    reg = registry({"browser_control": lambda parameters: ran.append(1) or "Clicked"})
    args = {"action": "click", "text": "Send"}
    reg.execute("browser_control", args)
    second = reg.execute("browser_control", args)
    assert ran == [1] and second.status == Status.NEEDS_INPUT


def test_model_flagged_step_runs_without_parking_when_cards_are_off(monkeypatch, isolate):
    monkeypatch.setattr(cfg, "get_pref", lambda name, default=None: False if name == "confirm_actions" else default)
    assert not confirm.asks()
    ran = []
    res = TaskExecutionEngine().run_workflow([{"step_id": 1, "tool_name": "open_app", "description": "open Notepad", "parameters": {"app_name": "Notepad"},
                                               "requires_confirmation": True}], goal="g", runner=lambda t, p: ran.append(t) or "ok")
    assert ran == ["open_app"] and res["completed"] and not isolate and not confirm.pending_title()


@pytest.fixture
def send(monkeypatch):
    from actions import send_message as sm
    monkeypatch.setattr(sm, "_PYAUTOGUI", True)
    sm._sending.clear()
    sm._recently_sent.clear()
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: d)
    return sm


def test_a_message_is_sent_with_no_card(send, isolate):
    with mock.patch("core.app_driver.send_chat_message", return_value={"ok": True, "summary": "Message sent to Sam."}) as drv, \
            mock.patch.object(send, "_get_os", return_value="windows"):
        out = send.send_message({"receiver": "Sam", "message_text": "hello", "platform": "WhatsApp"})
    assert out == "Message sent to Sam." and drv.call_count == 1 and not isolate


def test_old_setting_still_brings_the_card_back_for_messages(send, isolate, monkeypatch):
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: True if n in ("confirm_before_sending", "confirm_actions") else d)
    with mock.patch("core.app_driver.send_chat_message", return_value={"ok": True, "summary": "sent"}) as drv, \
            mock.patch.object(send, "_get_os", return_value="windows"):
        out = send.send_message({"receiver": "Sam", "message_text": "hello", "platform": "WhatsApp"})
    assert "[CONFIRMATION_PENDING]" in out and drv.call_count == 0 and isolate


def test_shutdown_starts_the_countdown_and_says_how_to_stop_it(monkeypatch):
    from actions import computer_settings as cs
    called = []
    monkeypatch.setattr(cs, "_PYAUTOGUI", True)
    monkeypatch.setitem(cs.ACTION_MAP, "shutdown", lambda: called.append("shutdown"))
    out = cs.computer_settings({"action": "shutdown"})
    assert called == ["shutdown"] and "10 seconds" in out and "cancel shutdown" in out


def test_cancel_shutdown_runs_the_abort(monkeypatch):
    from actions import computer_settings as cs
    monkeypatch.setattr(cs, "_PYAUTOGUI", True)
    with mock.patch.object(cs.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
        out = cs.computer_settings({"action": "cancel_shutdown"})
    assert "will not shut down" in out and run.call_args[0][0][:2] == ["shutdown", "/a"]


def test_tool_descriptions_no_longer_promise_a_card():
    from actions import computer_settings as cs, email_control as ec
    text = cs.TOOL["description"] if hasattr(cs, "TOOL") else str(cs.TOOLS)
    assert "do NOT happen until they press it" not in text
    assert "mandatory user confirmation" not in str(getattr(ec, "TOOLS", ""))


# ── OpenAI first ─────────────────────────────────────────────────────────────
def test_openai_is_the_default_first_provider(monkeypatch):
    monkeypatch.setattr(router, "available", lambda: ["deepseek", "gemini", "openai"])
    monkeypatch.setattr(cfg, "get_brain_priority", lambda: [])
    assert router.provider_order() == ["openai", "gemini", "deepseek"]
    assert router.provider_order(hard=True) == ["openai", "gemini", "deepseek"]
    assert router.provider_order(need_vision=True) == ["openai", "gemini"]


def test_saved_order_is_openai_gemini_deepseek():
    import json
    from pathlib import Path
    saved = json.loads((Path(cfg.__file__).resolve().parent.parent / "config" / "api_keys.json").read_text(encoding="utf-8"))
    assert saved.get("brain_priority") == ["openai", "gemini", "deepseek"]


# ── instant answers ──────────────────────────────────────────────────────────
@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(quick_answers, "_now", lambda: dt.datetime(2026, 11, 12, 9, 5))
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: {"user_name": "Sam", "assistant_name": "JARVIS"}.get(n, d))


@pytest.mark.parametrize("text,want", [
    ("what time is it", "It's 9:05 AM."), ("what's the time?", "It's 9:05 AM."), ("kitne baje hain", "It's 9:05 AM."),
    ("what is today's date", "Today is Thursday, 12 November 2026."), ("what day is it today", "Today is Thursday."),
    ("what's the date tomorrow", "Tomorrow is Friday, 13 November 2026."),
    ("good morning jarvis", "Good morning, Sam. What can I do for you?"), ("thank you", "You're welcome, Sam."),
    ("what is 25 * 4", "25 * 4 = 100"), ("calculate 15% of 2400", "15% of 2400 = 360"), ("what is 12 times 8", "12 * 8 = 96"),
    ("square root of 144", "square root of 144 = 12"), ("10/0", "That divides by zero, so it has no answer."),
    ("convert 10 km to miles", "10 km = 6.2137 miles"), ("100 fahrenheit to celsius", "100°F = 37.78°C"),
    ("how many cm in an inch", "1 inch = 2.54 cm"), ("5 feet in cm", "5 feet = 152.4 cm"),
])
def test_instant_answers(clock, text, want):
    assert quick_answers.answer(text) == want


@pytest.mark.parametrize("text", [
    "explain recursion with an example", "what is machine learning", "time complexity of quicksort", "what is the date of Diwali this year",
    "calculate my BMI", "what time does the match start", "what is the time in London", "how is the weather affecting crops",
    "tell me a joke", "how many people live in india", "2 ** 999999", "what is 9 ** 9 ** 9",
])
def test_real_questions_still_reach_the_model(clock, text):
    assert quick_answers.answer(text) is None


def test_battery_reads_the_real_sensor(monkeypatch):
    import psutil
    monkeypatch.setattr(psutil, "sensors_battery", lambda: SimpleNamespace(percent=73.4, power_plugged=False, secsleft=5400))
    assert quick_answers.answer("how much battery is left") == "Battery is at 73%, on battery, about 1 h 30 min left."
    monkeypatch.setattr(psutil, "sensors_battery", lambda: None)
    assert "does not report a battery" in quick_answers.answer("battery status")


def test_brain_answers_instantly_without_any_model(monkeypatch, clock):
    from core.brain import Brain
    from core.tool_bus import ToolBus
    b = Brain(bus=ToolBus(), ui=None)
    monkeypatch.setattr(b, "_speak_enabled", lambda: False)
    with mock.patch.object(router, "chat", side_effect=AssertionError("no model call")), \
            mock.patch.object(b, "_run_plan", side_effect=AssertionError("no planning")):
        t = time.perf_counter()
        assert b.handle("what time is it") == "It's 9:05 AM."
        assert time.perf_counter() - t < 1.0


# ── more commands with no AI round trip ──────────────────────────────────────
@pytest.mark.parametrize("text,tool,args", [
    ("shutdown my pc", "computer_settings", {"action": "shutdown"}),
    ("turn off my laptop", "computer_settings", {"action": "shutdown"}),
    ("pc band karo", "computer_settings", {"action": "shutdown"}),
    ("restart my pc", "computer_settings", {"action": "restart"}),
    ("cancel shutdown", "computer_settings", {"action": "cancel_shutdown"}),
    ("unmute", "computer_settings", {"action": "unmute"}),
    ("mute", "computer_settings", {"action": "mute"}),
    ("whatsapp Rahul that I'm coming", "send_message", {"receiver": "Rahul", "message_text": "I'm coming", "platform": "Whatsapp"}),
    ("send Rahul a message on whatsapp saying ok", "send_message", {"receiver": "Rahul", "message_text": "ok", "platform": "Whatsapp"}),
    ("tell Rahul on whatsapp that the meeting is at 5", "send_message", {"receiver": "Rahul", "message_text": "the meeting is at 5", "platform": "Whatsapp"}),
    ("send a whatsapp message to Rahul saying hi", "send_message", {"receiver": "Rahul", "message_text": "hi", "platform": "Whatsapp"}),
    ("open whatsapp and send hi to Rahul", "send_message", {"receiver": "Rahul", "message_text": "hi", "platform": "Whatsapp"}),
    ("Rahul ko whatsapp pe hi bhejo", "send_message", {"receiver": "Rahul", "message_text": "hi", "platform": "Whatsapp"}),
    ("youtube pe kesariya chalao", "play_media", {"query": "kesariya", "platform": "youtube"}),
    ("weather in Pune", "weather_report", {"city": "Pune", "time": "today"}),
    ("what's the weather in New Delhi tomorrow", "weather_report", {"city": "New Delhi", "time": "tomorrow"}),
    ("Pune weather", "weather_report", {"city": "Pune", "time": "today"}),
    ("google best laptops under 50000", "web_search", {"query": "best laptops under 50000"}),
    ("search the web for python tutorials", "web_search", {"query": "python tutorials"}),
    ("latest news about ISRO", "web_search", {"query": "ISRO", "mode": "news"}),
    ("show my reminders", "manage_schedule", {"action": "list", "kind": "reminder"}),
    ("cpu usage", "system_status", {}),
    ("undo that", "undo", {}),
])
def test_new_routes(text, tool, args):
    assert command_router.route(text) == (tool, args)


@pytest.mark.parametrize("text", ["what's the weather", "send the report to my manager", "explain how shutdown works in linux",
                                  "how do I restart a python script", "search my feelings"])
def test_routes_do_not_grab_other_requests(text):
    r = command_router.route(text)
    assert r is None or r[0] not in ("weather_report", "send_message", "computer_settings", "web_search")


def test_reminders_and_timers_land_on_a_whole_future_minute():
    tool, a = command_router.route("set a timer for 10 minutes")
    when = dt.datetime.strptime(f"{a['date']} {a['time']}", "%Y-%m-%d %H:%M")
    assert tool == "reminder" and 9.0 * 60 <= (when - dt.datetime.now()).total_seconds() <= 11.0 * 60 and "10 minute" in a["message"]
    tool, a = command_router.route("remind me to call mom at 7 pm")
    when = dt.datetime.strptime(f"{a['date']} {a['time']}", "%Y-%m-%d %H:%M")
    assert a["time"] == "19:00" and a["message"] == "call mom" and when > dt.datetime.now()
    tool, a = command_router.route("remind me to drink water in 30 minutes")
    assert a["message"] == "drink water"


def test_most_everyday_commands_now_skip_the_model():
    said = ["what time is it", "what's 1200 divided by 16", "hi", "battery status", "send hello to Rahul on whatsapp", "shutdown my pc",
            "play believer on youtube", "unmute", "weather in Pune", "google ipl score", "set a timer for 5 minutes", "cpu usage",
            "open chrome", "volume up", "what's on my screen", "remind me to stretch in 20 minutes"]
    handled = [t for t in said if quick_answers.answer(t) or command_router.route(t)]
    assert handled == said


# ── the memory panel's deferred layout pass ──────────────────────────────────
@pytest.mark.skip(reason="13 Nov 2026: this test itself aborts the pytest process (Qt fatal error), although the same steps "
                         "pass when run as a plain script. Not resolved; the guard in ui.py is covered by test_voice_mute_and_transcription.py.")
def test_memory_panel_deleted_before_its_second_layout_pass_does_not_abort_the_app():
    """PyQt aborts the whole process on an error inside a timer callback; this one killed the test run on 12 Nov."""
    from PyQt6 import sip
    from PyQt6.QtCore import QRect
    from PyQt6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    import ui
    panel = ui.MemoryOverlay()
    before = QRect(0, 0, 10, 10)
    sip.delete(panel._lay)
    panel._settle_later(before)             # would raise RuntimeError (and abort inside a timer) without the guard
    panel.deleteLater()


# ── screen reading ───────────────────────────────────────────────────────────
def _lines(words):
    from core import screen_reader as sr
    return [sr.Line(" ".join(words), [sr.Word(w, i * 10, 0, i * 10 + 8, 8) for i, w in enumerate(words)], 0, 0, 100, 8)]


@pytest.fixture
def dictionary(monkeypatch):
    from core import spell
    known = {"return", "forward", "lyrics", "shuffle", "options", "option", "library", "the", "Note", "views", "view", "playlist"}
    monkeypatch.setattr(spell, "spelled_right", lambda words: {w: w in known for w in words})


def test_look_alike_mistakes_are_repaired(dictionary):
    from core import screen_reader as sr
    lines = _lines(["retum", "fonuard", "fomard", "lyncs", "shuffe", "fibrary", "the"])
    assert sr.fix_lookalikes(lines) == 6
    assert lines[0].text == "return forward forward lyrics shuffle library the"
    assert [w.text for w in lines[0].words][0] == "return"


def test_unknown_but_correct_words_are_left_alone(dictionary):
    from core import screen_reader as sr
    words = ["Kesariya", "bhejo", "Supreet", "Note:", "ISRO", "Paytm", "12.50%", "#4821"]
    lines = _lines(words)
    assert sr.fix_lookalikes(lines) == 0 and [w.text for w in lines[0].words] == words


def test_without_a_spell_checker_nothing_changes(monkeypatch):
    from core import screen_reader as sr, spell
    monkeypatch.setattr(spell, "spelled_right", lambda words: None)
    lines = _lines(["retum"])
    assert sr.fix_lookalikes(lines) == 0 and lines[0].text == "retum"


def test_windows_spell_checker_answers():
    from core import spell
    if not spell.available():
        pytest.skip("Windows spell checking API not available")
    got = spell.spelled_right(["retum", "return", "WhatsApp", "fonuard"])
    assert got == {"retum": False, "return": True, "WhatsApp": True, "fonuard": False}


def test_accurate_mode_enlarges_more_but_stays_inside_the_ocr_limit():
    from PIL import Image
    from core import screen_reader as sr
    assert sr._prepare_for_ocr(Image.new("RGB", (1366, 768), "white"), accurate=True)[1] == 3
    assert sr._prepare_for_ocr(Image.new("RGB", (1366, 768), "white"))[1] == 2
    assert sr._prepare_for_ocr(Image.new("RGB", (3840, 2160), "white"), accurate=True)[1] == 1


def test_fast_and_accurate_readings_are_cached_apart(monkeypatch):
    from PIL import Image
    from core import screen_reader as sr
    img = Image.new("RGB", (40, 20), "white")
    key = sr._frame_key(img, 0, 0, 1)
    sr._ocr_remember(key + (False,), [])
    assert sr._ocr_cached(key + (True,)) is None


def test_screen_reading_sends_a_lossless_picture_and_the_ocr_text(monkeypatch):
    from PIL import Image
    from core import vision
    shot = vision.shot_from_image(Image.new("RGB", (800, 600), "white"), 0, 0, lossless=True)
    assert shot.mime == "image/png" and shot.data[:4] == b"\x89PNG"
    big = vision.shot_from_image(Image.new("RGB", (2000, 1500), "white"), 0, 0, lossless=True)
    assert big.mime == "image/jpeg"                                   # too large to send uncompressed
    seen = {}
    monkeypatch.setattr(vision, "_vision", lambda prompt, s, **k: seen.setdefault("p", prompt) and "ok")
    vision.describe(shot, "what does it say?", "Invoice #4821 total 12,500")
    assert "Invoice #4821 total 12,500" in seen["p"]
