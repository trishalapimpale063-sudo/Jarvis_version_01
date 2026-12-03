"""Memory, routing, messaging safety, the development workflow, scheduling, app state and the voice state record.
External effects are replaced by fakes. test_agent_browser.py exercises a real browser; nothing here touches the real screen."""
import json
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from core import confirm, llm_router as router, voice_state
from core.voice_state import VoiceState as V, VoiceStateMachine
from memory import config_manager as cfg, conversation_manager as conv, memory_manager as mm, retrieval


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(mm, "MEMORY_PATH", tmp_path / "long_term.json")
    monkeypatch.setattr(conv, "CONV_FILE", tmp_path / "conv.json")
    monkeypatch.setattr(conv, "CONV_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def gate():
    shown = []
    confirm._pending, confirm._waiting[:] = None, []
    confirm.bind(lambda t, d: shown.append((t, d)), lambda: None, lambda m: None, None)
    yield shown
    if confirm._pending and confirm._pending.timer:
        confirm._pending.timer.cancel()
    confirm._pending, confirm._waiting[:] = None, []
    confirm.bind(None, None, None, None)


def wait(cond, timeout=4.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


FACTS = {"relationships": {"ayse_sister": {"value": "Ayse lives in Pune", "updated": "2026-11-01"}, "rohan_friend": {"value": "plays cricket", "updated": "2020-01-01"}},
         "projects": {"jarvis": {"value": "desktop assistant in Python", "updated": "2026-11-09"}},
         "preferences": {"favorite_music": {"value": "Arijit Singh songs", "updated": "2026-10-01"}}}


# ── memory ─────────────────────────────────────────────────────────────────
def test_relevant_facts_come_first_and_nothing_is_padded():
    got = retrieval.retrieve("who is my sister", memory=FACTS)
    assert got[0]["key"] == "ayse_sister"
    assert retrieval.retrieve("volcanoes in iceland", memory=FACTS) == []


@pytest.mark.parametrize("query,key", [("what music do I like", "favorite_music"), ("favourite songs", "favorite_music"), ("tell me about jarvis", "jarvis"), ("rohan", "rohan_friend"), ("behen", "ayse_sister")])
def test_retrieval_forgives_word_forms_and_aliases(query, key):
    assert retrieval.retrieve(query, memory=FACTS)[0]["key"] == key


def test_recent_fact_outranks_equal_old_one():
    m = {"notes": {"meeting_a": {"value": "budget meeting", "updated": "2019-01-01"}, "meeting_b": {"value": "budget meeting room", "updated": "2026-11-01"}}}
    assert retrieval.retrieve("meeting", memory=m)[0]["key"] == "meeting_b"


def test_only_a_bounded_slice_goes_into_a_prompt(store):
    many = {"notes": {f"fact_{i}": {"value": "alpha " * 30, "updated": "2026-11-01"} for i in range(200)}}
    mm.save_memory(many)
    block = retrieval.relevant_block("alpha")
    assert 0 < len(block) <= 900


def test_correction_keeps_what_it_replaced(store):
    mm.update_memory({"identity": {"city": {"value": "Pune"}}})
    mm.update_memory({"identity": {"city": {"value": "Mumbai"}}})
    e = mm.load_memory()["identity"]["city"]
    assert e["value"] == "Mumbai" and e["earlier"] == ["Pune"]


def test_duplicates_and_conflicts_are_found():
    m = {"notes": {"wifi": {"value": "cafe net", "updated": "2026-01-01"}, "router": {"value": "cafe net", "updated": "2026-01-02"}},
         "identity": {"home_city": {"value": "Pune", "updated": "2026-01-01"}}, "preferences": {"home_city": {"value": "Delhi", "updated": "2026-02-01"}}}
    assert retrieval.find_duplicates(m)[0]["value"] == "cafe net"
    c = retrieval.find_conflicts(m)
    assert len(c) == 1 and c[0]["newer"] == "preferences/home_city"


def test_memory_tool_corrects_and_asks_when_ambiguous(store):
    from actions.manage_memory import manage_memory
    mm.save_memory({**mm._empty_memory(), "notes": {"car_blue": {"value": "blue car", "updated": "2026-01-01"}, "car_red": {"value": "red car", "updated": "2026-01-01"}}, "identity": {"city": {"value": "Pune", "updated": "2026-01-01"}}})
    assert "[ASK_USER]" in manage_memory({"action": "forget", "query": "car"})
    assert len(mm.load_memory()["notes"]) == 2
    assert "Corrected identity/city" in manage_memory({"action": "correct", "query": "city", "value": "Goa"})
    assert mm.load_memory()["identity"]["city"]["value"] == "Goa"
    assert "Forgotten" in manage_memory({"action": "forget", "query": "car_blue"})
    assert "car_blue" not in mm.load_memory()["notes"]
    assert "Nothing stored" in manage_memory({"action": "forget", "query": "zebra"})


def test_parallel_saves_all_survive(store):
    def save(i):
        mm.update_memory({"notes": {f"k{i}": {"value": f"v{i}"}}})
    ts = [threading.Thread(target=save, args=(i,)) for i in range(25)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(mm.load_memory()["notes"]) == 25


def test_session_summary_stays_searchable_after_the_briefing_uses_it(store):
    mm.save_session_summary("We fixed the billing dashboard export")
    assert mm.pop_last_session()["summary"].startswith("We fixed")
    assert retrieval.search_past_sessions("billing dashboard")[0]["summary"].startswith("We fixed")


def test_parallel_chat_appends_all_survive(store):
    ts = [threading.Thread(target=conv.append_message, args=("user", f"m{i}")) for i in range(25)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(conv.load_conversation()) == 25


def test_earlier_conversation_is_found_and_labelled(store):
    conv.save_conversation([{"role": "user", "content": "the kestrel migration project needs a deadline"}] + [{"role": "assistant", "content": f"x{i}"} for i in range(20)])
    assert "EARLIER MESSAGES" in retrieval.context_for("kestrel migration status", include_history=True)
    assert "EARLIER MESSAGES" not in retrieval.context_for("kestrel migration status")


def test_a_failed_write_leaves_the_old_file_whole(store):
    mm.save_memory({**mm._empty_memory(), "notes": {"a": {"value": "safe", "updated": ""}}})
    with mock.patch("memory.memory_manager.os.replace", side_effect=OSError("disk")):
        with pytest.raises(OSError):
            mm.save_memory({**mm._empty_memory(), "notes": {"a": {"value": "new", "updated": ""}}})
    assert mm.load_memory()["notes"]["a"]["value"] == "safe"


# ── model routing ──────────────────────────────────────────────────────────
@pytest.fixture
def routed(monkeypatch):
    router.reset_health()
    router._model_health_loaded = True
    monkeypatch.setattr(cfg, "get_api_key", lambda p: f"key-{p}")
    monkeypatch.setattr(cfg, "get_brain_priority", lambda: [])
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: d)
    monkeypatch.setattr(router, "pick_models", lambda p, t="fast": [f"{p}-m"])
    monkeypatch.setattr(router, "_save_model_health", lambda: None)
    yield
    router.reset_health()


def test_rejected_key_is_not_retried_after_a_restart(routed):
    calls = []

    def fake(p, m, *a):
        calls.append(p)
        if p == "openai":
            raise router.LLMError("401", "auth", 401, p)
        return router.LLMResult(text="hi", provider=p, model=m)
    with mock.patch.object(router, "_call", fake):
        router.chat([{"role": "user", "content": "x"}])
    assert calls == ["openai", "gemini"]            # OpenAI first by default, Gemini next
    router._bad_key.clear()                         # what a restart forgets
    router._down_until.clear()
    assert "openai" not in router.available()
    with mock.patch.object(cfg, "get_api_key", lambda p: "a-new-key"):
        assert "openai" in router.available()       # a new key is tried at once


def test_healthy_provider_is_kept(routed):
    calls = []

    def fake(p, m, *a):
        calls.append(p)
        if p == "openai" and len(calls) == 1:
            raise router.LLMError("x", "server", 500, p)
        return router.LLMResult(text="hi", provider=p, model=m)
    with mock.patch.object(router, "_call", fake):
        router.chat([{"role": "user", "content": "x"}])
        router._down_until.clear()
        router.chat([{"role": "user", "content": "y"}])
    assert calls == ["openai", "gemini", "gemini"]


def test_images_never_go_to_a_provider_without_vision(routed):
    calls = []
    with mock.patch.object(router, "_call", lambda p, m, *a: calls.append(p) or router.LLMResult(text="k", provider=p, model=m)):
        router.chat([{"role": "user", "content": "x"}], task="screen")
    assert calls == ["openai"] and "deepseek" not in router.provider_order(need_vision=True)


def test_model_without_tool_support_is_skipped(routed, monkeypatch):
    monkeypatch.setattr(cfg, "get_brain_priority", lambda: ["deepseek", "openai", "gemini"])
    monkeypatch.setattr(router, "pick_models",lambda p, t="fast": ["deepseek-reasoner", "deepseek-chat"] if p == "deepseek" else [f"{p}-m"])
    used = []
    with mock.patch.object(router, "_call", lambda p, m, *a: used.append(m) or router.LLMResult(text="k", provider=p, model=m)):
        router.chat([{"role": "user", "content": "x"}], tools=[{"name": "t", "parameters": {"type": "OBJECT"}}])
    assert used == ["deepseek-chat"]


def test_task_setting_pins_a_model(routed, monkeypatch):
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: {"code": {"provider": "gemini", "model": "gemini-x"}} if n == "task_models" else d)
    used = []
    with mock.patch.object(router, "_call", lambda p, m, *a: used.append((p, m)) or router.LLMResult(text="k", provider=p, model=m)):
        router.chat([{"role": "user", "content": "x"}], task="code")
    assert used == [("gemini", "gemini-x")]


OPENAI_FIRST = ["openai", "gemini", "deepseek"]


def test_chosen_order_is_tried_in_that_order(routed, monkeypatch):
    monkeypatch.setattr(cfg, "get_brain_priority", lambda: OPENAI_FIRST)
    tried = []

    def fake(p, m, *a):
        tried.append(p)
        if len(tried) < 3:
            raise router.LLMError("down", "server", 500, p)
        return router.LLMResult(text="hi", provider=p, model=m)
    with mock.patch.object(router, "_call", fake):
        res = router.chat([{"role": "user", "content": "x"}])
    assert tried == OPENAI_FIRST and res.provider == "deepseek"


@pytest.mark.parametrize("kw", [{}, {"hard": True}])
def test_openai_comes_first_again_once_it_has_recovered(routed, monkeypatch, kw):
    monkeypatch.setattr(cfg, "get_brain_priority", lambda: OPENAI_FIRST)
    tried = []

    def fake(p, m, *a):
        tried.append(p)
        if p == "openai" and tried.count("openai") == 1:
            raise router.LLMError("down", "server", 500, p)
        return router.LLMResult(text="hi", provider=p, model=m)
    with mock.patch.object(router, "_call", fake):
        assert router.chat([{"role": "user", "content": "x"}], **kw).provider == "gemini"
        router._down_until.clear()
        assert router.chat([{"role": "user", "content": "y"}], **kw).provider == "openai"


def test_pictures_follow_the_chosen_order_without_deepseek(routed, monkeypatch):
    monkeypatch.setattr(cfg, "get_brain_priority", lambda: OPENAI_FIRST)
    assert router.provider_order(need_vision=True) == ["openai", "gemini"]


@pytest.mark.parametrize("module,call", [
    ("actions.code_helper", lambda m: m._get_gemini().generate_content("p").text),
    ("actions.dev_agent", lambda m: m._get_model("x").generate_content("p").text),
    ("actions.file_processor", lambda m: m._gemini_client().generate_content("p").text),
])
def test_text_features_use_the_chosen_order(module, call):
    import importlib
    with mock.patch.object(router, "ask", return_value="from the router") as ask:
        assert call(importlib.import_module(module)) == "from the router" and ask.called


def test_all_providers_failing_is_an_error_not_silence(routed):
    with mock.patch.object(router, "_call", side_effect=router.LLMError("429", "quota", 429, "x")):
        with pytest.raises(router.LLMError):
            router.chat([{"role": "user", "content": "x"}])


# ── messaging ──────────────────────────────────────────────────────────────
def message_args():
    return {"receiver": "Sam", "message_text": "hello there", "platform": "WhatsApp"}


@pytest.fixture
def send(monkeypatch):
    from actions import send_message as sm
    monkeypatch.setattr(sm, "_PYAUTOGUI", True)
    sm._sending.clear()
    sm._recently_sent.clear()
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: d)
    return sm


@pytest.mark.cards
def test_a_message_waits_for_a_person_by_default(send, gate):
    with mock.patch("core.app_driver.send_chat_message", return_value={"ok": True, "summary": "Message sent to Sam."}) as drv, mock.patch.object(send, "_get_os", return_value="windows"):
        out = send.send_message(message_args())
        assert "[CONFIRMATION_PENDING]" in out and drv.call_count == 0
        assert "hello there" in gate[0][1] and "Sam" in gate[0][1]
        confirm.resolve(True)
        assert wait(lambda: drv.call_count == 1)


def test_setting_can_return_to_direct_send(send, monkeypatch):
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: False if n == "confirm_before_sending" else d)
    with mock.patch("core.app_driver.send_chat_message", return_value={"ok": True, "summary": "Message sent to Sam."}), mock.patch.object(send, "_get_os", return_value="windows"):
        assert send.send_message(message_args()) == "Message sent to Sam."


def test_ambiguous_recipient_sends_nothing(send, monkeypatch):
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: False if n == "confirm_before_sending" else d)
    with mock.patch("core.app_driver.send_chat_message", return_value={"ok": False, "summary": "two", "ask": ["Sam A", "Sam B"]}), mock.patch.object(send, "_get_os", return_value="windows"):
        out = send.send_message(message_args())
    assert "[ASK_USER]" in out and "Nothing was sent" in out


def test_same_message_is_not_sent_twice(send, monkeypatch):
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: False if n == "confirm_before_sending" else d)
    with mock.patch("core.app_driver.send_chat_message", return_value={"ok": True, "summary": "Message sent to Sam."}) as drv, mock.patch.object(send, "_get_os", return_value="windows"):
        send.send_message(message_args())
        assert "Not sent again" in send.send_message(message_args()) and drv.call_count == 1


@pytest.mark.parametrize("fn,site", [("_send_instagram", "Instagram"), ("_send_messenger", "Messenger")])
def test_web_chats_use_the_verified_driver_and_press_nothing_blindly(send, fn, site):
    fake_pg = mock.MagicMock()
    with mock.patch.object(send, "pyautogui", fake_pg, create=True), mock.patch.object(send, "sr_window", return_value=object()), mock.patch.object(send, "_get_os", return_value="windows"), \
            mock.patch("core.app_driver.send_chat_message", return_value={"ok": False, "summary": "the chat header does not show that name"}) as drv:
        out = getattr(send, fn)("Sam", "hi")
    assert drv.call_args[0][:2] == (site, "Sam") and not fake_pg.press.called and out.startswith("NOT VERIFIED")


def _fake_outlook(sent_subject="s", to="a@b.co"):
    app = mock.MagicMock()
    mail = app.CreateItem.return_value
    top = SimpleNamespace(Subject=sent_subject, To=to, Recipients=[])
    folder = app.GetNamespace.return_value.GetDefaultFolder.return_value
    folder.Items.__getitem__.side_effect = lambda i: top
    return app, mail


@pytest.mark.cards
def test_email_waits_for_a_person_and_reports_sent_items(gate):
    from actions import email_control as ec
    ec._sent_recently.clear()
    told = []
    confirm.bind(lambda t, d: None, lambda: None, None, lambda t, a, x: told.append(x))
    app, mail = _fake_outlook()
    with mock.patch.object(ec, "_get_outlook_app", return_value=app):
        assert "[CONFIRMATION_PENDING]" in ec.send_email("a@b.co", "s", "body") and not mail.Send.called
        confirm.resolve(True)
        assert wait(lambda: told) and mail.Send.call_count == 1 and "Verified" in told[0]


@pytest.mark.cards
def test_email_not_seen_in_sent_items_is_not_called_sent(gate):
    from actions import email_control as ec
    ec._sent_recently.clear()
    told = []
    confirm.bind(lambda t, d: None, lambda: None, None, lambda t, a, x: told.append(x))
    app, _mail = _fake_outlook(sent_subject="something else")
    clock = iter(range(0, 100000, 5))
    with mock.patch.object(ec, "_get_outlook_app", return_value=app), mock.patch.object(ec, "time", SimpleNamespace(sleep=lambda s: None, monotonic=lambda: next(clock))):
        ec.send_email("a@b.co", "s", "body")
        confirm.resolve(True)
        assert wait(lambda: told)
    assert told[0].startswith("NOT VERIFIED")


def test_a_bare_name_is_not_an_email_address(gate):
    from actions import email_control as ec
    out = ec.send_email("Sam", "s", "body")
    assert "[ASK_USER]" in out and not gate


def test_prepare_reply_never_sends():
    from actions import email_control as ec
    app = mock.MagicMock()
    msg = SimpleNamespace(SenderName="Sam", SenderEmailAddress="sam@x.co", Subject="Hi", Body="old", Reply=mock.MagicMock())
    reply = msg.Reply.return_value
    reply.Body, reply.To = "orig", "sam@x.co"
    app.GetNamespace.return_value.GetDefaultFolder.return_value.Items = mock.MagicMock(__iter__=lambda s: iter([msg]))
    with mock.patch.object(ec, "_get_outlook_app", return_value=app):
        out = ec.prepare_reply(sender="sam", body="Thanks")
    assert "NOT been sent" in out and reply.Display.called and not reply.Send.called and reply.Body.startswith("Thanks")


# ── development workflow ───────────────────────────────────────────────────
@pytest.fixture
def project(tmp_path, gate):
    from actions import code_workspace as cw
    cw._authorized.clear()
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n", encoding="utf-8")
    cw._authorized.add(str(tmp_path.resolve()).lower())
    return tmp_path, cw


def test_inspect_and_symbol_search(project):
    root, cw = project
    assert "test_calc.py" in cw.inspect_project(root.resolve())
    out = cw.search_symbol(root.resolve(), "add")
    assert "calc.py:1" in out and "test_calc.py:4" in out


def test_traceback_points_at_the_project_line(project):
    root, cw = project
    tb = f'Traceback (most recent call last):\n  File "{root / "calc.py"}", line 2, in add\n    return a + b\nTypeError: unsupported operand'
    out = cw.diagnose(root.resolve(), tb)
    assert "TypeError" in out and "calc.py:2" in out and "return a + b" in out


def test_good_edit_is_kept_with_a_backup(project):
    root, cw = project
    out = cw.apply_edit(root.resolve(), [{"path": "calc.py", "old": "return a + b", "new": "return b + a"}])
    assert "All tests pass" in out and "return b + a" in (root / "calc.py").read_text(encoding="utf-8") and list((root / ".jarvis_backups").rglob("calc.py"))


def test_edit_that_breaks_tests_is_taken_back(project):
    root, cw = project
    out = cw.apply_edit(root.resolve(), [{"path": "calc.py", "old": "return a + b", "new": "return a - b"}])
    assert "put back" in out and "return a + b" in (root / "calc.py").read_text(encoding="utf-8")


def test_verification_reads_equal_size_source_with_stale_bytecode(project):
    import os
    import py_compile

    root, cw = project
    source = root / "calc.py"
    stamp = source.stat().st_mtime_ns
    py_compile.compile(str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    source.write_text(source.read_text(encoding="utf-8").replace("a + b", "a - b"), encoding="utf-8")
    os.utime(source, ns=(stamp, stamp))

    result = cw.run_tests(root.resolve())
    assert result["ran"] and not result["ok"] and result["tally"]["failed"] == 1


@pytest.mark.parametrize("edit,word", [({"path": "..\\..\\evil.py", "old": "", "new": "x"}, "outside"), ({"path": "calc.py", "old": "not there", "new": "x"}, "0 times"), ({"path": "calc.py", "old": "", "new": "x"}, "already exists"), ({"path": "nope.py", "old": "x", "new": "y"}, "not found")])
def test_unsafe_edits_are_refused_untouched(project, edit, word):
    root, cw = project
    before = (root / "calc.py").read_text(encoding="utf-8")
    out = cw.apply_edit(root.resolve(), [edit])
    assert "Refused" in out and word in out and (root / "calc.py").read_text(encoding="utf-8") == before


def test_rollback(project):
    root, cw = project
    cw.apply_edit(root.resolve(), [{"path": "calc.py", "old": "return a + b", "new": "return b + a"}])
    assert "Restored calc.py" in cw.rollback(root.resolve()) and "return a + b" in (root / "calc.py").read_text(encoding="utf-8")


def test_only_test_runners_can_be_run(project):
    root, cw = project
    assert cw.run_tests(root.resolve(), "del /s C:\\")["ran"] is False


@pytest.mark.cards
def test_tests_need_a_click_the_first_time(project, gate):
    root, cw = project
    cw._authorized.clear()
    box = {}
    t = threading.Thread(target=lambda: box.update(r=cw.run_tests(root.resolve())))
    t.start()
    assert wait(lambda: confirm.pending_title())
    confirm.resolve(False)
    t.join(3)
    assert box["r"]["ran"] is False


def test_dev_agent_installs_nothing_without_permission(tmp_path, gate):
    from actions import dev_agent as da
    with mock.patch.object(da.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="")) as run, mock.patch.object(da, "_allowed", return_value=False):
        out = da._install_dependencies(["left-padd"], tmp_path)
    assert "Not installed" in out and not any("install" in c.args[0] for c in run.call_args_list)
    with mock.patch.object(da, "_allowed", return_value=False), mock.patch.object(da.subprocess, "run") as run:
        assert da._try_auto_install("No module named 'foo'", tmp_path) is False and not run.called


def test_generated_paths_cannot_leave_the_project(tmp_path):
    from actions import dev_agent as da
    with pytest.raises(ValueError):
        da._safe_target(tmp_path, "..\\..\\Windows\\evil.py")
    assert da._safe_target(tmp_path, "a/b.py") == (tmp_path / "a" / "b.py").resolve()


# ── schedule controls ──────────────────────────────────────────────────────
CSV = '"HostName","TaskName","Next Run Time","Status","Scheduled Task State"\r\n"PC","\\JARVISReminder_20261201_090000","12/1/2026 9:00:00 AM","Ready","Enabled"\r\n'


def test_schedule_lists_only_jarvis_tasks_and_cancels_the_named_one(monkeypatch, tmp_path):
    from actions import manage_schedule as ms
    from actions import background_monitor as bm
    calls = []
    (tmp_path / "JARVISReminder_20261201_090000.py").write_text("# reminder", encoding="utf-8")
    (tmp_path / "JARVISReminder_20200101_000000.py").write_text("# its task no longer exists", encoding="utf-8")
    (tmp_path / "Other.py").write_text("# not ours", encoding="utf-8")
    monkeypatch.setattr(ms, "_reminder_dir", lambda: tmp_path)

    def fake(cmd, **k):
        calls.append(cmd)
        if "/Query" in cmd:
            assert cmd[cmd.index("/TN") + 1].startswith("JARVISReminder_")            # never the whole scheduler
            gone = "20200101" in cmd[cmd.index("/TN") + 1]
            return SimpleNamespace(returncode=1 if gone else 0, stdout="" if gone else CSV, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(ms.subprocess, "run", fake)
    monkeypatch.setattr(bm, "monitor_rows", lambda: [])
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: d)
    out = ms.manage_schedule({"action": "list"})
    assert "12/1/2026" in out and "Other" not in out
    assert "Cancelled" in ms.manage_schedule({"action": "cancel", "which": "12/1"})
    assert calls[-1][1:3] == ["/Delete", "/TN"] and calls[-1][3] == "JARVISReminder_20261201_090000"


def test_checkins_can_be_paused(monkeypatch):
    from actions import manage_schedule as ms
    from actions.proactive import ProactiveEngine
    prefs = {}
    monkeypatch.setattr(cfg, "get_pref", lambda n, d=None: prefs.get(n, d))
    monkeypatch.setattr(cfg, "save_pref", lambda n, v: prefs.__setitem__(n, v))
    e = ProactiveEngine(min_silence_secs=0, check_cooldown=0)
    assert e.should_trigger(0.0)
    ms.manage_schedule({"action": "pause", "kind": "checkins", "minutes": 30})
    assert not e.should_trigger(0.0)
    ms.manage_schedule({"action": "resume", "kind": "checkins"})
    assert e.should_trigger(0.0)


def test_paused_monitor_is_not_checked(store):
    from actions import background_monitor as bm
    bm.add_monitor("cricket")
    assert "Paused" in bm.set_monitor_paused("cricket", True)
    with mock.patch("actions.web_search._ddg_news", side_effect=AssertionError("must not be called")):
        assert bm.check_all() == []


# ── app state and perception ───────────────────────────────────────────────
def view(lines, controls=0):
    from core import screen_reader as sr
    return sr.View(lines=[sr.Line(t, [], 0, i * 20, 100, i * 20 + 10) for i, t in enumerate(lines)], controls=[object()] * controls and [])


def test_app_state_from_what_is_on_screen():
    from core import app_state as st
    assert st.read_state(view(["x"]))[0] == st.LOADING
    assert st.read_state(view(["Spotify", "Loading", "please wait"]))[0] == st.LOADING
    assert st.read_state(view(["Sign in", "Email", "Password", "Forgot"]))[0] == st.LOGIN_REQUIRED
    assert st.read_state(view(["Home", "Search", "Library", "Playlists", "Recently played"]))[0] == st.READY


def test_identical_pixels_skip_ocr_and_any_change_reads_again():
    from PIL import Image
    from core import screen_reader as sr
    sr._OCR_CACHE.clear()
    a, b = Image.new("RGB", (40, 20), "white"), Image.new("RGB", (40, 20), "white")
    b.putpixel((3, 3), (0, 0, 0))
    key_a = sr._frame_key(a, 0, 0, 1)
    assert sr._ocr_cached(key_a) is None
    sr._ocr_remember(key_a, ["line"])
    assert sr._ocr_cached(sr._frame_key(a.copy(), 0, 0, 1)) == ["line"]
    assert sr._ocr_cached(sr._frame_key(b, 0, 0, 1)) is None                # one pixel changed
    assert sr._ocr_cached(sr._frame_key(a, 5, 0, 1)) is None                # same picture, moved
    assert sr._ocr_cached(sr._frame_key(a, 0, 0, 2)) is None                # another window


def test_vision_click_on_something_the_goal_did_not_ask_for_is_refused():
    from core import ui_agent
    shot = mock.MagicMock()
    shot.to_screen.return_value = (10, 10)
    act = {"action": "click", "point": [5, 5]}
    with mock.patch.object(ui_agent, "label_at", return_value="Delete account"):
        assert "Delete account" in ui_agent.click_is_blocked("open the settings page", act, shot)
        assert ui_agent.click_is_blocked("delete the old account", act, shot) == ""
    with mock.patch.object(ui_agent, "label_at", return_value="Settings"):
        assert ui_agent.click_is_blocked("open the settings page", act, shot) == ""


# ── voice state record ─────────────────────────────────────────────────────
def test_voice_states_follow_the_rules():
    m = VoiceStateMachine(log=lambda s: None)
    for s in (V.LISTENING, V.PROCESSING, V.PLANNING, V.EXECUTING, V.RESPONDING, V.INTERRUPTED, V.LISTENING):
        assert m.transition(s)
    assert m.refused == 0


def test_impossible_voice_transition_is_refused_and_logged():
    logs = []
    m = VoiceStateMachine(log=logs.append)
    assert not m.transition(V.PLANNING) and m.state == V.IDLE and m.refused == 1 and "refused" in logs[0]


def test_voice_state_follows_ui_and_connection():
    m = VoiceStateMachine(log=lambda s: None)
    m.from_ui("LISTENING")
    m.from_ui("THINKING")
    assert m.state == V.PROCESSING
    m.from_connection("RECONNECTING")
    assert m.state == V.RECONNECTING
    assert m.from_connection("CONNECTED") is False and m.state == V.RECONNECTING


def test_voice_recorder_does_not_touch_audio():
    src = open(voice_state.__file__, encoding="utf-8").read()
    assert not any(x in src for x in ("import sounddevice", "InputStream", "OutputStream", "out_queue"))


def test_floating_confirmation_shows_the_words_and_answers():
    from PyQt6.QtWidgets import QApplication, QPushButton, QTextBrowser
    app = QApplication.instance() or QApplication([])
    from ui_extras import ConfirmCard
    card = ConfirmCard("Send WhatsApp message to Sam?", "Recipient: Sam\n\nMessage:\nexact words")
    got = []
    card.answered.connect(got.append)
    card.present()
    app.processEvents()
    assert card.isVisible() and "exact words" in card.findChild(QTextBrowser).toPlainText()
    buttons = {b.text(): b for b in card.findChildren(QPushButton)}
    buttons["Cancel"].click()
    buttons["Confirm"].click()
    assert got == [False, True]
    card.hide()


# ── typed confirmation ─────────────────────────────────────────────────────
def _brain():
    from core.brain import Brain
    bus = mock.MagicMock()
    return Brain(bus=bus, ui=mock.MagicMock())


@pytest.mark.cards
@pytest.mark.parametrize("text,runs", [("yes", True), ("confirm", True), ("go ahead", True), ("no", False), ("cancel", False)])
def test_typed_answer_counts_for_a_waiting_confirmation(gate, text, runs):
    ran = []
    confirm.request("a", "Send?", "d", lambda: ran.append(1) or "ok")
    reply = _brain().handle(text, source="chat")
    time.sleep(0.05)
    assert bool(ran) is runs and ("Confirmed" in reply) is runs and confirm.pending_title() == ""


@pytest.mark.cards
def test_a_real_sentence_is_not_mistaken_for_yes(gate):
    from core import brain as b
    ran = []
    confirm.request("a", "Send?", "d", lambda: ran.append(1) or "ok")
    with mock.patch.object(b.Brain, "_run_llm", return_value=("answer", "")), mock.patch.object(b, "route_command", return_value=None):
        _brain().handle("yes but what is the capital of France and why", source="chat")
    assert not ran and confirm.pending_title() == "Send?"


# ── brain + plan + engine together (fake model, fake tools) ────────────────
def test_multi_step_request_is_planned_and_stops_at_the_dependency(tmp_path, monkeypatch):
    from core import brain as b, task_engine as te
    monkeypatch.setattr(te, "CHECKPOINT_DIR", tmp_path)
    monkeypatch.setattr(te.computer_observer, "take_observation_snapshot", lambda: {"active_window": None})
    monkeypatch.setattr(te.computer_observer, "detect_dialog_or_error", lambda *a: None)
    plan = {"steps": [{"id": 1, "tool": "find_file", "description": "find", "parameters": {"name": "report"}},
                      {"id": 2, "tool": "compose_email", "description": "draft", "parameters": {"to": "a@b.co", "subject": "s", "body": "b"}, "depends_on": [1]}]}
    calls = []
    decls = [{"name": "find_file", "description": "", "parameters": {"properties": {"name": {}}, "required": ["name"]}},
             {"name": "compose_email", "description": "", "parameters": {"properties": {"to": {}, "subject": {}, "body": {}}, "required": ["to", "subject", "body"]}}]
    brain = _brain()
    brain.bus.declarations.return_value = decls
    from actions import task_executor as tx
    monkeypatch.setattr(tx, "_dispatch_tool", lambda t, p: calls.append(t) or "File not found: report")
    with mock.patch.object(b.router, "chat", return_value=router.LLMResult(text=json.dumps(plan))), mock.patch.object(b, "route_command", return_value=None), mock.patch("memory.retrieval.context_for", return_value=""):
        reply = brain.handle("find the report then email it to a@b.co", source="chat", speak=False)
    assert calls == ["find_file"] and "halted at step 1" in reply


def test_bad_plan_falls_back_to_the_tool_loop(monkeypatch):
    from core import brain as b
    brain = _brain()
    brain.bus.declarations.return_value = []
    with mock.patch.object(b.router, "chat", return_value=router.LLMResult(text="sorry no json")), mock.patch.object(b, "route_command", return_value=None), \
            mock.patch.object(b.Brain, "_run_llm", return_value=("from the loop", "")) as loop, mock.patch("memory.retrieval.context_for", return_value=""):
        reply = brain.handle("find the report then email it to Sam", source="chat", speak=False)
    assert reply == "from the loop" and loop.called


def test_a_plain_question_never_starts_a_plan(monkeypatch):
    from core import brain as b
    with mock.patch("core.orchestrator.build_plan") as plan, mock.patch.object(b, "route_command", return_value=None), mock.patch.object(b.Brain, "_run_llm", return_value=("Paris", "")):
        _brain().handle("what is the capital of France", source="chat", speak=False)
    assert not plan.called
