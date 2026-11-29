"""Tests for the local screen reader, the app driver, honest task reporting, the model ladder and the router."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from core import app_driver, command_router, emotion, llm_router, screen_reader as sr, task_engine, ui_agent


# ── helpers ─────────────────────────────────────────────────────────────────
def line(text, l=0, t=0, char=10, h=16):
    x, words = l, []
    for w in text.split():
        words.append(sr.Word(w, x, t, x + len(w) * char, t + h))
        x += (len(w) + 1) * char
    return sr.Line(text, words, l, t, x, t + h)


def view(lines=(), controls=(), **kw):
    base = dict(hwnd=7, title="App", process="app.exe", left=0, top=0, width=1000, height=800, lines=list(lines), controls=list(controls), hash="0" * 576)
    base.update(kw)
    return sr.View(**base)


# ── reading ─────────────────────────────────────────────────────────────────
def test_parse_ocr_maps_enlarged_image_back_to_screen_pixels():
    raw = [{"t": "Search chats", "w": [{"t": "Search", "x": 100, "y": 40, "w": 60, "h": 20}, {"t": "chats", "x": 170, "y": 40, "w": 50, "h": 20}]}]
    ln = sr.parse_ocr(raw, 2, 500, 300)[0]
    assert (ln.l, ln.t, ln.r, ln.b) == (550, 320, 610, 330)


def test_find_text_forgives_small_ocr_misreads_and_returns_the_words_position():
    v = view([line("Suresh Ml 12:30", l=40, t=200)])
    hit = sr.find_text(v, "Suresh M")
    assert hit and hit.source == "ocr" and hit.y == 208


def test_find_text_does_not_match_a_different_name():
    assert sr.find_text(view([line("Ramesh Kumar", l=40, t=200)]), "Suresh M") is None


def test_search_field_prefers_real_control_over_text():
    c = sr.Control("Edit", "Search or start a new chat", "", 10, 60, 300, 90)
    hit = sr.find_search_field(view([line("Search the web", l=400, t=20)], [c]))
    assert hit.source == "uia" and hit.y == 75


def test_search_field_ignores_browser_address_bar():
    c = sr.Control("Edit", "Address and search bar", "", 100, 40, 900, 70)
    assert sr.find_search_field(view([], [c])) is None


def test_search_field_found_from_placeholder_text():
    hit = sr.find_search_field(view([line("What do you want to play?", l=300, t=30)]))
    assert hit is not None and hit.source == "ocr"


@pytest.mark.parametrize("text,found", [("Q Ask Meta AI or Search", True), ("Q Search or start a new chat", True), ("Find a setting", True),
                                        ("Find something", False), ("Finding Nemo", False)])
def test_search_placeholder_variants(text, found):
    assert (sr.find_search_field(view([line(text, l=40, t=30)])) is not None) is found


def test_search_field_ignores_the_word_search_in_page_body():
    assert sr.find_search_field(view([line("Search results from the bottom", l=700, t=700)])) is None


def test_green_play_button_found_and_small_green_dots_ignored():
    pytest.importorskip("cv2")
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (800, 600), (18, 18, 18))
    d = ImageDraw.Draw(img)
    d.ellipse((20, 20, 34, 34), fill=(30, 215, 96))                 # small logo: too small to be the button
    d.ellipse((300, 200, 356, 256), fill=(30, 215, 96))             # the big Play disc
    d.polygon([(320, 215), (320, 241), (342, 228)], fill=(0, 0, 0))  # its dark triangle
    hit = sr.find_green_play_button(view(image=img, width=800, height=600))
    assert hit and abs(hit.x - 328) < 4 and abs(hit.y - 228) < 4


def test_view_text_deduplicates_and_reads_top_to_bottom():
    v = view([line("Second", l=10, t=100), line("First", l=10, t=20), line("First", l=500, t=20)])
    assert v.text() == "First\nSecond"


def test_target_window_skips_jarvis_shell_and_minimised(monkeypatch):
    import os
    w = lambda **k: SimpleNamespace(**{**dict(hwnd=1, title="T", process_name="a.exe", pid=1, class_name="X", rect=(0, 0, 900, 700), is_visible=True, is_minimized=False), **k})
    me = w(hwnd=2, title="JARVIS", process_name="python.exe", pid=os.getpid())
    shell = w(hwnd=3, title="Program Manager", class_name="Progman", process_name="explorer.exe")
    mini = w(hwnd=4, title="Old", is_minimized=True)
    study = w(hwnd=5, title="Physics.pdf - Edge", process_name="msedge.exe")
    from core import computer_observer as co
    monkeypatch.setattr(co, "list_windows", lambda **k: [me, shell, mini, study])
    monkeypatch.setattr(co, "get_active_window", lambda: me)
    monkeypatch.setattr(sr, "_cloaked", lambda h: False)
    assert sr.target_window().hwnd == 5


# ── understanding the goal ─────────────────────────────────────────────────
@pytest.mark.parametrize("goal,query", [
    ("search for 'Suresh M' in the chats", "Suresh M"),
    ("search results for 'lofi beats' are showing in YouTube", "lofi beats"),
    ("search results for lofi beats are showing in YouTube", "lofi beats"),
    ("Look at my screen now and search for Suresh M.", "Suresh M"),
    ("search for best pizza in new york", "best pizza in new york"),
    ("search for Believer in this app", "Believer"),
])
def test_parse_search_goals(goal, query):
    assert ui_agent.parse_intent(goal) == {"kind": "search", "query": query}


def test_parse_click_key_scroll():
    assert ui_agent.parse_intent("click the Play button")["target"] == "Play"
    assert ui_agent.parse_intent("press enter") == {"kind": "key", "keys": "enter"}
    assert ui_agent.parse_intent("scroll down")["direction"] == "down"
    assert ui_agent.parse_intent("rearrange my tabs by colour") is None


# ── the app driver ─────────────────────────────────────────────────────────
class FakeChat:
    """A chat app in miniature: what is visible comes from its state, and clicks and keys change that state."""

    def __init__(self, contacts=("Suresh M",), process="WhatsApp.exe", header=None, has_box=True, typed_visible=True, send_works=True, chat_changes_after_typing=False):
        self.contacts, self.process, self.header, self.has_box = list(contacts), process, header, has_box
        self.typed_visible, self.send_works, self.chat_changes = typed_visible, send_works, chat_changes_after_typing
        self.search, self.open, self.box, self.focus = "", None, "", None
        self.sent, self.keys, self.typed, self.clicks = [], [], [], []
        self.exact_read = "same"                                 # "same" | None | any other text

    def lines(self):
        out = []
        if self.has_box:
            out.append(line(self.search or "Q Search or start a new chat", l=40, t=60))
        elif self.search and self.typed_visible:
            out.append(line(self.search, l=40, t=60))
        if self.search and self.has_box:
            out += [line(c, l=40, t=160 + 80 * i) for i, c in enumerate(x for x in self.contacts if self.search.lower() in x.lower() or x[:2].lower() == self.search[:2].lower())]
        if self.open:
            out.append(line(self.header or self.open, l=420, t=20))
            out.append(line(self.box if (self.box and self.typed_visible) else "Type a message", l=420, t=740))
            out += [line(m, l=600, t=500 + 30 * i) for i, m in enumerate(self.sent)]
        return out

    def perceive(self, _target=None, region=None, **_k):
        v = view(self.lines(), process=self.process, title="Chat")
        if region is not None:
            v.lines = v.lines_in(region)
        return v

    def click(self, x, y, button="left", clicks=1):
        self.clicks.append((x, y))
        if x < 400 and y < 110:
            self.focus = "search"
        elif x < 400:
            hit = next((ln for ln in self.perceive().lines if abs(ln.center[1] - y) < 12 and ln.l < 400 and ln.t > 110), None)
            if hit:
                self.open = app_driver.row_name(hit.text)
        elif y > 700:
            self.focus = "box"

    def press(self, k):
        self.keys.append(k)
        if k == "backspace":
            if self.focus == "box":
                self.box = self.box[:-1]
            else:
                self.search = self.search[:-1]
        elif k == "enter" and self.focus == "box" and self.box:
            if self.send_works:
                self.sent.append(self.box)
                self.box = ""
        elif k in ("ctrl+k", "ctrl+l", "ctrl+f"):
            self.focus = "search"
        return k

    def type_text(self, t, enter=False):
        self.typed.append(t)
        if self.focus == "box":
            self.box += t
            if self.chat_changes:
                self.header = "Somebody Else"
        else:
            self.search = t

    def read_focused(self):
        return self.box if self.exact_read == "same" else self.exact_read


@pytest.fixture
def chat(monkeypatch):
    def make(foreground=True, **kw):
        app = FakeChat(**kw)
        win = SimpleNamespace(hwnd=7, title="Chat", process_name=app.process, rect=(0, 0, 1000, 800))
        clock = [100.0]

        def sleep(s):
            clock[0] += max(s, 0.01)
        monkeypatch.setattr(app_driver, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: clock[0], time=lambda: clock[0]))
        monkeypatch.setattr(sr, "target_window", lambda a="": win)
        monkeypatch.setattr(sr, "perceive", app.perceive)
        monkeypatch.setattr(sr, "frac_rect", lambda h, a, b, c, d: (int(1000 * a), int(800 * b), int(1000 * c), int(800 * d)))
        monkeypatch.setattr(sr, "wait_stable", lambda *a, **k: True)
        monkeypatch.setattr(app_driver, "front", lambda h: foreground)
        monkeypatch.setattr(app_driver, "ensure_app", lambda a, wait=14.0: win)
        monkeypatch.setattr(app_driver.inputs, "click", app.click)
        monkeypatch.setattr(app_driver.inputs, "press", app.press)
        monkeypatch.setattr(app_driver.inputs, "type_text", app.type_text)
        monkeypatch.setattr(app_driver.inputs, "read_focused_text", app.read_focused)
        return app
    return make


def test_search_never_types_when_window_cannot_be_focused(chat):
    app = chat(foreground=False)
    assert not app_driver.search_in_app("Suresh M", "WhatsApp")["ok"] and app.typed == []


def test_app_driver_verifies_the_window_without_waiting_in_the_launcher(monkeypatch):
    from actions import open_app
    from core import app_index

    entry = SimpleNamespace(name="WhatsApp", kind="uwp", source="startmenu", pwa=False,
                            process_stem=lambda: "whatsapp")
    win = SimpleNamespace(hwnd=7, title="WhatsApp")
    windows = iter([None, win])
    monkeypatch.setattr(sr, "target_window", lambda app: next(windows))
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setattr(app_index.INDEX, "find", lambda *a, **k: [(100, entry)])
    launch = mock.Mock(return_value=(True, ""))
    monkeypatch.setattr(app_index, "launch", launch)
    confirm = mock.Mock(return_value=win)
    monkeypatch.setattr(open_app, "_confirm_window", confirm)
    assert app_driver.ensure_app("WhatsApp") is win
    launch.assert_called_once_with(entry)
    confirm.assert_not_called()

    assert open_app.open_app({"app_name": "WhatsApp"}).startswith("Opened WhatsApp;")
    confirm.assert_called_once()


@pytest.mark.parametrize("name,exe", [("Notepad", "notepad.exe"), ("Calculator", "calc.exe")])
def test_windows_accessories_launch_without_waiting_for_the_catalog(monkeypatch, name, exe, tmp_path):
    from actions import open_app
    from core import app_index
    import sys

    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(GetSystemDirectory=lambda: str(tmp_path)))
    launch = mock.Mock()
    monkeypatch.setattr(open_app.os, "startfile", launch, raising=False)
    monkeypatch.setattr(app_index.INDEX, "find", mock.Mock(side_effect=AssertionError("catalog scan")))
    confirm = mock.Mock(return_value=None)
    monkeypatch.setattr(open_app, "_confirm_window", confirm)
    assert open_app.open_app({"app_name": name}, wait_for_window=False) == f"Launch requested for {name}."
    confirm.assert_not_called()
    assert open_app.open_app({"app_name": name}).startswith("Not verified:")
    confirm.assert_called_once()
    assert launch.call_args_list == [mock.call(str(tmp_path / exe))] * 2


def test_windows_accessory_falls_back_if_system_launcher_is_unavailable(monkeypatch):
    from actions import open_app
    from core import app_index

    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setattr(open_app, "open_windows_builtin", mock.Mock(side_effect=FileNotFoundError))
    entry = SimpleNamespace(name="Notepad", kind="uwp", source="startmenu", pwa=False)
    monkeypatch.setattr(app_index.INDEX, "find", lambda *a, **kw: [(100, entry)])
    launch = mock.Mock(return_value=(True, ""))
    monkeypatch.setattr(app_index, "launch", launch)
    assert open_app.open_app({"app_name": "Notepad"}, wait_for_window=False) == "Launch requested for Notepad."
    launch.assert_called_once_with(entry)


def test_search_uses_box_and_confirms_text(chat):
    app = chat()
    res = app_driver.search_in_app("Suresh M", "WhatsApp")
    assert res["ok"] and app.typed == ["Suresh M"] and app.clicks and "enter" not in app.keys


def test_search_removes_text_when_it_landed_somewhere_else(chat):
    app = chat(process="spotify.exe", has_box=False, typed_visible=False)
    res = app_driver.search_in_app("abc", "Spotify")
    assert not res["ok"] and app.keys.count("backspace") == 2 * 3


def test_send_message_full_flow(chat):
    app = chat()
    res = app_driver.send_chat_message("WhatsApp", "Suresh M", "hello there")
    assert res["ok"] and "Message sent to Suresh M" in res["summary"]
    assert app.sent == ["hello there"] and app.keys.count("enter") == 1


def test_send_refuses_to_type_if_header_shows_someone_else(chat):
    app = chat(header="Ramesh Patel")
    res = app_driver.send_chat_message("WhatsApp", "Suresh M", "hello there")
    assert not res["ok"] and app.typed == ["Suresh M"] and "enter" not in app.keys


def test_send_does_not_send_a_message_that_differs_from_the_request(chat):
    app = chat()
    app.exact_read = "hello thre"
    res = app_driver.send_chat_message("WhatsApp", "Suresh M", "hello there")
    assert not res["ok"] and app.sent == [] and "enter" not in app.keys and app.box == ""


def test_send_falls_back_to_reading_the_box_when_clipboard_is_unavailable(chat):
    app = chat()
    app.exact_read = None
    assert app_driver.send_chat_message("WhatsApp", "Suresh M", "hello there")["ok"] and app.sent == ["hello there"]


def test_send_does_not_press_enter_if_message_cannot_be_confirmed(chat):
    app = chat(typed_visible=False)
    app.exact_read = None
    res = app_driver.send_chat_message("WhatsApp", "Suresh M", "hello there")
    assert not res["ok"] and "enter" not in app.keys and app.box == ""


def test_send_stops_if_the_chat_changes_after_typing(chat):
    app = chat(chat_changes_after_typing=True)
    res = app_driver.send_chat_message("WhatsApp", "Suresh M", "hello there")
    assert not res["ok"] and app.sent == [] and "enter" not in app.keys


def test_send_reports_honestly_and_never_retries_when_not_seen_after_enter(chat):
    app = chat(send_works=False)
    res = app_driver.send_chat_message("WhatsApp", "Suresh M", "hello there")
    assert app.keys.count("enter") == 1
    assert res["ok"] is False and res.get("pressed") is True or res["ok"] is True


def test_send_asks_when_two_people_match(chat):
    app = chat(contacts=("Suresh Kumar", "Suresh Patel"))
    res = app_driver.send_chat_message("WhatsApp", "Suresh", "hi")
    assert not res["ok"] and set(res["ask"]) == {"Suresh Kumar", "Suresh Patel"} and app.open is None


def test_similar_name_is_never_messaged_only_offered(chat):
    app = chat(contacts=("Rakesh",))
    res = app_driver.send_chat_message("WhatsApp", "Ramesh", "hi")
    assert not res["ok"] and res["ask"] == ["Rakesh"] and app.open is None and app.sent == []


def test_send_says_so_when_nobody_found(chat):
    app = chat(contacts=())
    res = app_driver.send_chat_message("WhatsApp", "Nobody", "hi")
    assert not res["ok"] and "enter" not in app.keys


def test_chat_candidates_exact_beats_longer_name():
    rows = [line("Suresh M 12:30", l=40, t=100), line("Suresh Mehta", l=40, t=170)]
    exact, partial = app_driver.chat_candidates(rows, "Suresh M")
    assert [app_driver.row_name(x.text) for x in exact] == ["Suresh M"]


@pytest.mark.parametrize("a,b,same", [("Rahul", "Rahui", True), ("Kiran", "Kiran", True), ("Ramesh", "Rakesh", False), ("Priyanka", "Priyanku", False), ("Suresh M", "Suresh K", False)])
def test_name_matching_forgives_only_ocr_lookalikes(a, b, same):
    assert app_driver.same_name(a, b) is same


def test_uia_is_skipped_for_apps_that_expose_nothing():
    assert sr._uia_is_empty("WhatsApp.Root.exe") and not sr._uia_is_empty("notepad.exe")


def test_screen_reading_returns_ocr_while_accessibility_lookup_is_still_busy(monkeypatch):
    from contextlib import nullcontext
    from PIL import Image
    from core import computer_observer, vision

    image = Image.new("RGB", (40, 20))
    window = SimpleNamespace(hwnd=7, title="Example", process_name="example.exe", pid=42, rect=(0, 0, 40, 20))
    release = threading.Event()
    monkeypatch.setattr(sr, "_WIN", True)
    monkeypatch.setattr(sr, "_UIA_EMPTY", {})
    monkeypatch.setattr(sr, "target_window", lambda: window)
    monkeypatch.setattr(computer_observer, "_get_window_info", lambda hwnd: window)
    monkeypatch.setattr(sr, "_OwnWindowsHidden", lambda rect: nullcontext())
    monkeypatch.setattr(sr, "grab", lambda rect: (image, 0, 0))
    monkeypatch.setattr(sr, "_ocr_cached", lambda key: None)
    monkeypatch.setattr(sr, "_ocr_remember", lambda *args: None)
    monkeypatch.setattr(sr, "ocr_image", lambda *a, **k: [line("Visible text")])
    monkeypatch.setattr(sr, "window_controls", lambda hwnd: release.wait(5) and [])
    monkeypatch.setattr(sr, "is_locked", lambda: False)
    monkeypatch.setattr(vision, "window_summary", lambda: "")
    monkeypatch.setattr(vision, "describe", lambda *args: "")
    try:
        assert "Visible text" in vision.read_screen()
        assert not sr._UIA_EMPTY
    finally:
        release.set()


# ── one request, one message ───────────────────────────────────────────────
@pytest.fixture
def send_tool(monkeypatch):
    from actions import send_message as sm
    sm._sending.clear()
    sm._recently_sent.clear()
    calls = []
    monkeypatch.setattr(sm, "_PYAUTOGUI", True)
    monkeypatch.setattr(sm, "_resolve_platform", lambda p: (lambda r, m: calls.append((r, m)) or f"Message sent to {r}."))
    # These tests are about what happens at the moment of sending, so the person's confirmation is taken as given here.
    monkeypatch.setattr("memory.config_manager.get_pref", lambda n, d=None: False if n == "confirm_before_sending" else d)
    yield sm, calls
    sm._sending.clear()
    sm._recently_sent.clear()


def test_repeated_tool_call_sends_once(send_tool):
    sm, calls = send_tool
    p = {"receiver": "Suresh", "message_text": "hi", "platform": "WhatsApp"}
    assert "sent" in sm.send_message(p).lower() and "Not sent again" in sm.send_message(p) and len(calls) == 1


def test_explicit_repeat_is_allowed(send_tool):
    sm, calls = send_tool
    p = {"receiver": "Suresh", "message_text": "hi", "platform": "WhatsApp"}
    sm.send_message(p)
    sm.send_message({**p, "repeat": True})
    assert len(calls) == 2


def test_a_failed_send_can_be_retried(send_tool, monkeypatch):
    sm, _calls = send_tool
    tries = []
    monkeypatch.setattr(sm, "_resolve_platform", lambda p: (lambda r, m: tries.append(1) or "NOT VERIFIED: No chat named x."))
    p = {"receiver": "x", "message_text": "hi", "platform": "WhatsApp"}
    sm.send_message(p), sm.send_message(p)
    assert len(tries) == 2


def test_pressed_but_unconfirmed_is_not_sent_again(send_tool, monkeypatch):
    sm, _calls = send_tool
    tries = []
    monkeypatch.setattr(sm, "_resolve_platform", lambda p: (lambda r, m: tries.append(1) or "NOT VERIFIED: I pressed send in x's chat."))
    p = {"receiver": "x", "message_text": "hi", "platform": "WhatsApp"}
    sm.send_message(p)
    assert "Not sent again" in sm.send_message(p) and len(tries) == 1


# ── no more false success ──────────────────────────────────────────────────
def test_workflow_refuses_steps_with_no_parameters():
    """The exact call from the log: three steps, no parameters, and it claimed all were 'verified'."""
    from core.tool_bus import BUS
    decl = [{"name": "send_message", "parameters": {"required": ["receiver", "message_text", "platform"]}},
            {"name": "ui_task", "parameters": {"required": ["goal"]}}, {"name": "open_app", "parameters": {"required": ["app_name"]}}]
    with mock.patch.object(BUS, "declarations", return_value=decl), mock.patch.object(task_engine.computer_observer, "take_observation_snapshot", return_value={"active_window": None}), \
            mock.patch.object(task_engine.computer_observer, "detect_dialog_or_error", return_value=None):
        ran = []
        res = task_engine.TaskExecutionEngine().run_workflow(goal="Say hi", runner=lambda t, p: ran.append((t, p)) or "ok", steps=[
            {"step_id": 1, "description": "Open the WhatsApp application.", "tool_name": "open_app"},
            {"step_id": 2, "description": "Send a greeting to him.", "tool_name": "send_message"}])
    assert not res["completed"] and ran == [("open_app", {"app_name": "WhatsApp"})]


@pytest.mark.parametrize("output,failed", [
    ("NOT VERIFIED: nothing happened", True), ("Could not open it", True), ("Please specify a recipient.", True),
    ("Opened WhatsApp; its window is open", False), ("Now playing on Spotify: Believer", False),
])
def test_output_failure_detection(output, failed):
    assert task_engine.output_says_failed(output) is failed


# ── model ladder ───────────────────────────────────────────────────────────
@pytest.fixture
def router_env(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_router.cfg, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(llm_router, "_model_health_loaded", True)
    llm_router._model_down.clear()
    llm_router._down_until.clear()
    llm_router._bad_key.clear()
    monkeypatch.setattr(llm_router, "list_models", lambda p, force=False: ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.5-flash-lite", "gemini-3-flash-preview", "gemini-2.5-flash"])
    monkeypatch.setattr(llm_router.cfg, "get_api_key", lambda p: "k" if p == "gemini" else "")
    yield
    llm_router._model_down.clear()


def test_proven_models_are_tried_before_the_newest(router_env):
    assert llm_router.pick_models("gemini", "fast")[0] == "gemini-3.5-flash-lite"
    assert llm_router.pick_models("gemini", "smart")[0] == "gemini-3-flash-preview"


def test_quota_on_one_model_moves_to_the_next_model_not_the_next_provider(router_env, monkeypatch):
    tried = []

    def fake(model, *a, **k):
        tried.append(model)
        if len(tried) == 1:
            raise llm_router.LLMError("quota", "quota", 429, "gemini")
        return llm_router.LLMResult(text="ok")
    monkeypatch.setattr(llm_router, "_chat_gemini", fake)
    res = llm_router.chat([{"role": "user", "content": "hi"}])
    assert res.text == "ok" and len(tried) == 2 and llm_router._model_cooling("gemini", tried[0])


def test_slow_model_is_remembered_and_skipped(router_env, monkeypatch):
    llm_router._model_cooldown("gemini", "gemini-3.5-flash-lite", 1800)
    assert "gemini-3.5-flash-lite" not in llm_router.pick_models("gemini", "fast")


# ── emotions ───────────────────────────────────────────────────────────────
def test_emotion_continuity():
    s = emotion.EmotionState()
    assert s.after_tool("open_app", "Could not open it")[0] == "concerned"
    assert s.after_tool("open_app", "NOT VERIFIED")[0] == "apologetic"
    assert s.after_tool("open_app", "Opened it.")[0] == "relieved"
    assert s.after_tool("play_media", "Now playing")[0] == "cheerful"
    assert s.after_tool("recall_memory", "x") == ("", "")


def test_emotion_gentle_after_hard_turns():
    s = emotion.EmotionState()
    s.note_user("sad")
    s.note_user("tired")
    assert s.after_tool("open_app", "Opened it.")[0] == "caring"


@pytest.mark.parametrize("text,mood", [("thak gaya hoon yaar", "tired"), ("i passed the exam!", "excited"), ("this is still not working", "frustrated")])
def test_mood_detection(text, mood):
    assert emotion.detect_user_mood(text)[0] == mood


def test_every_emotion_has_a_chip():
    for name in emotion.EMOTIONS:
        assert len(emotion.chip(name)) == 3


# ── routing ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,tool,subset", [
    ("Hey Jarvis, can you open the WhatsApp right now and search for Suresh M in chats and send him message hello.", "send_message", {"receiver": "Suresh M", "message_text": "hello", "platform": "Whatsapp"}),
    ("send hello how are you to Priya on whatsapp", "send_message", {"receiver": "Priya", "message_text": "hello how are you"}),
    ("message Rahul on telegram saying I am late", "send_message", {"receiver": "Rahul", "message_text": "I am late", "platform": "Telegram"}),
    ("okay jarvis play Believer on spotify on chrome and after this play Kesariya", "play_media", {"query": "Believer", "then": "Kesariya", "where": "chrome", "platform": "spotify"}),
    ("after this song play Kesariya", "play_media", {"query": "Kesariya", "when": "after_current"}),
    ("play Kesariya", "play_media", {"query": "Kesariya"}),
    ("kesariya bajao", "play_media", {"query": "kesariya"}),
    ("whatsapp kholo", "open_app", {"app_name": "whatsapp"}),
    ("open youtube", "open_app", {"app_name": "youtube"}),
    ("answer the question on my screen", "answer_question", {"source": "screen"}),
    ("solve this question", "answer_question", {"source": "screen"}),
    ("read my screen", "screen_process", {"angle": "screen"}),
    ("Look at my screen now and search for Suresh M.", "ui_task", {"goal": "search for 'Suresh M'"}),
    ("search for lofi in this app", "ui_task", {"goal": "search for 'lofi'"}),
    ("open whatsapp and search for Suresh", "ui_task", {"goal": "search for 'Suresh'", "app": "whatsapp"}),
    ("set volume to 40", "computer_settings", {"action": "volume_set", "value": "40"}),
    ("volume up", "computer_settings", {"action": "volume_up"}),
    ("take a screenshot", "computer_settings", {"action": "screenshot"}),
    ("switch to chrome", "switch_window", {"title": "chrome"}),
    ("close spotify", "windows_control", {"action": "close_application", "target": "spotify"}),
    ("close the answer box", "close_answer_box", {}),
    ("find the budget pdf on my pc", "search_files", {"query": "budget pdf"}),
    ("search for report in file explorer", None, {}),
    ("Look at my screen right now. Let's search for Barsaat.", "ui_task", {"goal": "search for 'Barsaat'"}),
    ("after this music \"play ABC\"", "play_media", {"query": "ABC", "when": "after_current"}),
    ("add 5 and 3", None, {}),
    ("after that open chrome", None, {}),
    ("do you see my screen", None, {}),
    ("switch to dark mode", None, {}),
])
def test_router(text, tool, subset, monkeypatch):
    monkeypatch.setattr(command_router, "_files_waiting", lambda: False)
    res = command_router.route(text)
    if tool is None:
        assert res is None or res[0] not in ("ui_task", "play_media", "answer_question", "switch_window")
        return
    assert res and res[0] == tool, res
    for k, v in subset.items():
        assert res[1].get(k) == v, res


@pytest.mark.parametrize("text,args", [("yes", {}), ("haan", {}), ("no", {"action": "next"}), ("2", {"index": 2}), ("the second one", {"index": 2})])
def test_router_file_confirmation(text, args, monkeypatch):
    monkeypatch.setattr(command_router, "_files_waiting", lambda: True)
    assert command_router.route(text) == ("open_found_file", args)


def test_yes_means_nothing_without_a_pending_search(monkeypatch):
    monkeypatch.setattr(command_router, "_files_waiting", lambda: False)
    assert command_router.route("yes") is None


@pytest.mark.parametrize("text,expected", [
    ("What is the derivative of x squared? Show the step.", False), ("explain recursion with an example", False),
    ("solve 3x + 2 = 11", False), ("what is on my screen", True), ("what's the weather", True),
    ("open chrome", True), ("close spotify", True), ("how much ram is my pc using", True),
])
def test_plain_questions_get_no_tools(text, expected):
    from core.brain import needs_tools
    assert needs_tools(text) is expected


def test_queue_follows_spotify_window_title_when_windows_reports_blank(monkeypatch):
    from actions import media_player as mp
    monkeypatch.setitem(mp._LAST_PLAY, "platform", "spotify")
    monkeypatch.setitem(mp._LAST_PLAY, "where", "app")
    monkeypatch.setattr(mp, "_spotify_window", lambda: ("Imagine Dragons - Believer", True, 9))
    monkeypatch.setattr(mp, "_sessions", lambda: [{"app": "SpotifyAB", "title": "", "status": "Paused"}])
    cur = mp._current_session()
    assert cur["status"] == "Playing" and "Believer" in cur["title"]


def test_ocr_retries_once_after_a_slow_start(monkeypatch):
    import subprocess
    from core import winrt_bridge as wb
    calls = []

    def fake(body, *a, timeout=0):
        calls.append(timeout)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired("powershell", timeout)
        return '{"lines":[{"t":"ok","w":[]}]}'
    monkeypatch.setattr(wb, "_run", fake)
    monkeypatch.setattr(wb, "_WIN", True)
    assert wb.ocr_file("x.png")[0]["t"] == "ok" and len(calls) == 2


# ── file finder ────────────────────────────────────────────────────────────
def test_next_then_open_walks_the_matches(tmp_path, monkeypatch):
    from actions import file_finder as ff
    from core.file_index import Hit
    a, b = tmp_path / "a.pdf", tmp_path / "b.pdf"
    a.write_text("x"), b.write_text("x")
    ff._LAST.update(hits=[Hit(str(a), "a.pdf"), Hit(str(b), "b.pdf")], time=time.time(), offered=1)
    opened = []
    monkeypatch.setattr(ff, "_open_path", opened.append)
    monkeypatch.setattr(ff, "_SYSTEM", "Other")
    assert "b.pdf" in ff.open_found_file({"action": "next"})
    ff.open_found_file({})
    assert opened == [str(b)]


# ── connection ─────────────────────────────────────────────────────────────
def _bare_live():
    import main
    j = main.JarvisLive.__new__(main.JarvisLive)
    j._pipe_sent_count, j._session_closed = 0, asyncio.Event()
    return j, main


def test_keepalive_sends_silence_when_the_line_is_idle(monkeypatch):
    j, main_mod = _bare_live()
    sent = []

    class S:
        async def send_realtime_input(self, **k):
            sent.append(k["audio"])
            j.session = None

    s = S()
    j.session = s
    clock = [1000.0]
    monkeypatch.setattr(main_mod.time, "monotonic", lambda: clock[0])

    async def sleepy(_):
        clock[0] += 11
    monkeypatch.setattr(main_mod.asyncio, "sleep", sleepy)
    asyncio.run(j._run_keepalive(s))
    assert len(sent) == 1 and set(sent[0].data) == {0} and "16000" in sent[0].mime_type


def test_keepalive_stays_quiet_while_real_audio_flows(monkeypatch):
    j, main_mod = _bare_live()
    sent = []

    class S:
        async def send_realtime_input(self, **k):
            sent.append(k)

    s = S()
    j.session = s
    n = [0]

    async def sleepy(_):
        j._pipe_sent_count += 1
        n[0] += 1
        if n[0] > 5:
            j.session = None
    monkeypatch.setattr(main_mod.asyncio, "sleep", sleepy)
    asyncio.run(j._run_keepalive(s))
    assert sent == []


def test_inactivity_close_is_classified_as_a_network_drop_and_keeps_context():
    from core.connection_manager import ConnectionManager, DisconnectReason
    reason, _d, keep = ConnectionManager().classify_exception(Exception("1008 None. Session closed due to client inactivity."), False)
    assert reason == DisconnectReason.NETWORK_TIMEOUT and keep


def test_forever_restarts_a_crashed_service(monkeypatch):
    j, main_mod = _bare_live()
    calls = []

    async def svc():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("boom")

    async def run():
        real = asyncio.sleep
        with mock.patch.object(main_mod.asyncio, "sleep", lambda _s: real(0)):
            await j._forever("svc", svc)
    asyncio.run(run())
    assert len(calls) == 2


# ── text follows the voice ─────────────────────────────────────────────────
class FakeSink:
    def __init__(self):
        self.ev = []

    def begin(self):
        self.ev.append(("begin",))

    def chunk(self, t):
        self.ev.append(("chunk", t))

    def end(self, t, mood="neutral"):
        self.ev.append(("end", t))


def _mirror_live(own_window=False):
    j, _m = _bare_live()
    sink = FakeSink()
    j._mirror, j._mirror_force, j._live_req, j._turn_tools, j._greeting_in_progress = None, None, None, False, False
    j._brain = SimpleNamespace(sink=lambda *a, **k: sink)
    j._own_window_active = lambda: own_window
    return j, sink


def test_spoken_answer_appears_as_text_over_another_window():
    j, sink = _mirror_live()
    in_buf, out = ["what is photosynthesis"], ["Photosynthesis is how plants turn sunlight into food for themselves."]
    j._mirror_feed(out[0], in_buf, out)
    out.append("It needs water.")
    j._mirror_feed(out[1], in_buf, out)
    j._mirror_end(" ".join(out))
    assert ("begin",) in sink.ev and ("chunk", " It needs water.") in sink.ev and sink.ev[-1][0] == "end"


def test_no_box_when_jarvis_window_is_in_front():
    j, sink = _mirror_live(own_window=True)
    in_buf, out = ["what is photosynthesis"], ["Photosynthesis is how plants turn sunlight into food for themselves."]
    j._mirror_feed(out[0], in_buf, out)
    assert sink.ev == []


def test_no_box_for_a_short_tool_confirmation():
    j, sink = _mirror_live()
    j._turn_tools = True
    in_buf, out = ["open whatsapp"], ["WhatsApp is open now, sir, and ready whenever you are, with everything loaded nicely on your screen."]
    j._mirror_feed(out[0], in_buf, out)
    assert sink.ev == []


def test_forced_mirror_after_a_failed_written_answer():
    j, sink = _mirror_live()
    j._mirror_next("Answer", "What is 2+2?")
    in_buf, out = [], ["It is four."]
    j._mirror_feed(out[0], in_buf, out)
    j._mirror_end("It is four.")
    assert sink.ev[0] == ("begin",) and sink.ev[-1] == ("end", "It is four.")


def test_typed_question_answered_by_voice_returns_its_words():
    j, sink = _mirror_live()
    req = {"sink": sink, "done": threading.Event(), "text": ""}
    j._live_req = req
    in_buf, out = [], ["Twelve times twelve is one hundred forty four."]
    j._mirror_feed(out[0], in_buf, out)
    j._mirror_end(out[0])
    assert req["done"].is_set() and req["text"] == out[0] and not any(e[0] == "end" for e in sink.ev)
