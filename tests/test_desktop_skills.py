"""
Self-Learning Desktop Skill Engine (core/skills, actions/desktop_skill.py).

Everything here runs against fakes: a fake desktop for the runner, synthetic input for the recorder, a fake model for the
one naming call. Nothing touches the real mouse, keyboard, apps, messages or files, and skills are written to the scratch
folder that conftest.py points JARVIS_SKILLS_DIR at.
"""
from __future__ import annotations

import json
import threading

import pytest

from core.skills import inference
from core.skills.engine import SkillEngine, apply_corrections, trigger_regex
from core.skills.recorder import Demonstration, EventBuilder
from core.skills.runner import SkillRunner
from core.skills.schema import Parameter, Skill, Step, Target, fill, missing_values, validate
from core.skills.store import SkillStore

OWN_PID = 4242


# ═════════════════════════════════════════════════════════════════════════════
#  Fakes
# ═════════════════════════════════════════════════════════════════════════════
class FakeProbe:
    """What the recorder would read from Windows, scripted."""

    def __init__(self):
        self.win = {"hwnd": 10, "pid": 100, "process": "notepad.exe", "title": "Untitled - Notepad", "class": "Notepad", "rect": (0, 0, 1000, 800)}
        self.at: dict = {}
        self.focus: dict = {}
        self.near = ""

    def window_at(self, x, y):
        return dict(self.win)

    def foreground(self):
        return dict(self.win)

    def element_at(self, x, y):
        return dict(self.at)

    def focused_element(self):
        return dict(self.focus)

    def text_near(self, x, y):
        return self.near

    def state(self, window):
        return {"process": window.get("process"), "title": window.get("title"), "controls": [["Button", "Save"], ["MenuItem", "File"]]}


class Ctl:
    def __init__(self, name, role="Button", x=100, y=100, text=""):
        self.name, self.role, self.x, self.y, self.text = name, role, x, y, text


class FakeDesktop:
    """A pretend Windows desktop for the runner."""

    def __init__(self):
        self.windows: dict[str, dict] = {}
        self.ctl: dict[int, list[Ctl]] = {}
        self.fg: dict | None = None
        self.log: list = []
        self.typed: list[str] = []
        self.opened: list[str] = []
        self.app_map = {"Notepad": "notepad.exe", "Chatter": "chatter.exe"}
        self.on_click: dict = {}
        self.on_key: dict = {}
        self.dialog_win = None
        self.visible: set = set()
        self.stop_keys = False
        self.mouse_override = None
        self.last_click = (0, 0)
        self.locked = False
        self._next = 100

    def add_window(self, process, title, controls=(), front=True):
        self._next += 1
        w = {"hwnd": self._next, "process": process, "title": title, "class": "X", "rect": (0, 0, 1000, 800), "pid": 1}
        self.windows[process] = w
        self.ctl[w["hwnd"]] = list(controls)
        if front:
            self.fg = w
        return w

    # driver API
    def find_window(self, process="", title=""):
        w = self.windows.get((process or "").lower())
        return dict(w) if w else None

    def foreground(self):
        return dict(self.fg) if self.fg else None

    def activate(self, hwnd):
        for w in self.windows.values():
            if w["hwnd"] == hwnd:
                self.fg = w
                return True
        return False

    def open_app(self, label):
        self.opened.append(label)
        proc = self.app_map.get(label)
        if proc:
            self.add_window(proc, label, self.ctl.get(-1, []))
            return f"Opened {label}."
        return f"Could not find {label}."

    def controls(self, hwnd):
        return self.ctl.get(hwnd, [])

    def locate(self, hwnd, target):
        for c in self.controls(hwnd):
            if target.name and (c.name.lower() == target.name.lower() or target.name.lower() in c.name.lower()):
                return c.x, c.y, "uia"
            if target.text and target.text.lower() in (c.text or c.name).lower():
                return c.x, c.y, "ocr"
        return None

    def focused(self):
        return {}

    def click(self, x, y, button="left", double=False):
        self.log.append(("click", x, y, button, double))
        self.last_click = (x, y)
        for w in self.windows.values():
            for c in self.controls(w["hwnd"]):
                if (c.x, c.y) == (x, y) and c.name in self.on_click:
                    self.on_click[c.name](self)

    def type_text(self, text):
        self.log.append(("type", text))
        self.typed.append(text)

    def press(self, keys):
        self.log.append(("key", keys))
        if keys in self.on_key:
            self.on_key[keys](self)

    def scroll(self, amount, x=None, y=None):
        self.log.append(("scroll", amount))

    def mouse_pos(self):
        return self.mouse_override or self.last_click

    def dialog(self, process):
        return self.dialog_win

    def text_visible(self, hwnd, text):
        return text in self.visible

    def screen_locked(self):
        return self.locked

    def stop_keys_down(self):
        return self.stop_keys

    def sleep(self, s):
        pass


def runner_for(desk):
    return lambda progress=None: SkillRunner(desk, progress=progress, time_scale=0.0)


def note_demo() -> Demonstration:
    """Notepad: type a note, Ctrl+S, the Save As dialog opens, type a file name, click Save."""
    d = Demonstration(task="save a note in Notepad")
    np = {"process": "notepad.exe", "title": "Untitled - Notepad", "class": "Notepad", "rect": [0, 0, 1000, 800]}
    dlg = {"process": "notepad.exe", "title": "Save as", "class": "#32770", "rect": [100, 100, 700, 500]}
    d.events = [
        {"t": 1, "kind": "focus", "window": np},
        {"t": 2, "kind": "type", "text": "buy milk", "sensitive": False, "chars": 8, "window": np,
         "element": {"name": "Text editor", "role": "Document", "automation_id": "", "class_name": "RichEditD2DPT"}},
        {"t": 3, "kind": "key", "keys": "ctrl+s", "window": np, "element": {}},
        {"t": 4, "kind": "focus", "window": dlg},
        {"t": 5, "kind": "type", "text": "groceries", "sensitive": False, "chars": 9, "window": dlg,
         "element": {"name": "File name:", "role": "Edit", "automation_id": "1001", "class_name": "Edit"}},
        {"t": 6, "kind": "click", "button": "left", "double": False, "rel": [0.8, 0.9], "window": dlg,
         "element": {"name": "Save", "role": "Button", "automation_id": "1", "class_name": "Button"}, "near_text": ""},
    ]
    d.states = [{"t": 1, "process": "notepad.exe", "title": "Untitled - Notepad",
                 "controls": [["MenuItem", "File"], ["MenuItem", "Edit"], ["MenuItem", "View"], ["Button", "Minimize"],
                              ["Button", "Maximize"], ["Button", "Close"], ["Button", "Settings"]]}]
    return d


def chat_demo() -> Demonstration:
    """A chat app: click Search, type a contact, click the matching result, type a message, press Enter (sends)."""
    d = Demonstration(task="send hello to Bob on Chatter")
    w = {"process": "chatter.exe", "title": "Chatter", "class": "Chrome_WidgetWin_1", "rect": [0, 0, 1200, 900]}
    tray = {"process": "explorer.exe", "title": "", "class": "Shell_TrayWnd", "rect": [0, 860, 1200, 900]}
    d.events = [
        {"t": 0, "kind": "click", "button": "left", "double": False, "rel": [0.1, 0.5], "window": tray, "element": {"name": "Chatter", "role": "Button"}, "near_text": ""},
        {"t": 1, "kind": "focus", "window": w},
        {"t": 2, "kind": "click", "button": "left", "double": False, "rel": [0.2, 0.1], "window": w,
         "element": {"name": "Search", "role": "Edit", "automation_id": "", "class_name": ""}, "near_text": ""},
        {"t": 3, "kind": "type", "text": "Bob", "sensitive": False, "chars": 3, "window": w,
         "element": {"name": "Search", "role": "Edit", "automation_id": "", "class_name": ""}},
        {"t": 4, "kind": "click", "button": "left", "double": False, "rel": [0.2, 0.3], "window": w,
         "element": {"name": "Bob Smith", "role": "ListItem", "automation_id": "", "class_name": ""}, "near_text": ""},
        {"t": 5, "kind": "type", "text": "hello", "sensitive": False, "chars": 5, "window": w,
         "element": {"name": "Type a message", "role": "Edit", "automation_id": "", "class_name": ""}},
        {"t": 6, "kind": "key", "keys": "enter", "window": w, "element": {}},
    ]
    return d


@pytest.fixture
def store(tmp_path):
    return SkillStore(tmp_path / "skills", log=lambda m: None)


# ═════════════════════════════════════════════════════════════════════════════
#  Schema
# ═════════════════════════════════════════════════════════════════════════════
def test_skill_round_trips_through_plain_json():
    sk = inference.infer(note_demo(), use_llm=False)
    again = Skill.from_dict(json.loads(json.dumps(sk.to_dict())))
    assert again.to_dict() == sk.to_dict()
    assert isinstance(again.steps[1], Step) and isinstance(again.parameters[0], Parameter)


def test_schema_has_every_required_field():
    d = inference.infer(chat_demo(), use_llm=False).to_dict()
    for key in ("id", "name", "application", "purpose", "preconditions", "parameters", "steps", "expected_result",
                "verification", "error_handling", "confirmation", "version", "confidence"):
        assert key in d, key
    click = next(s for s in d["steps"] if s["kind"] == "click")
    assert click["target"]["name"] and click["target"]["role"] and "expect" in click


def test_validate_catches_unsafe_or_broken_skills():
    sk = Skill(id="x", name="x", steps=[Step(1, "type", text="{who}")])
    assert any("{who}" in p for p in validate(sk))
    sk = Skill(id="x", name="x", steps=[Step(1, "click", target=Target())])
    assert any("cannot find again" in p for p in validate(sk))
    sk = Skill(id="x", name="x", steps=[Step(1, "key", keys="enter", irreversible=True)])
    assert any("confirmation" in p for p in validate(sk))
    sk.sync_confirmation()
    assert validate(sk) == []


def test_fill_and_missing_values():
    sk = Skill(id="x", name="x", parameters=[Parameter("a"), Parameter("b", default="B", required=False)])
    assert fill({"t": "{a}-{b}", "l": ["{a}"]}, {"a": "1", "b": "2"}) == {"t": "1-2", "l": ["1"]}
    assert missing_values(sk, {}) == ["a"]
    assert missing_values(sk, {"a": "x"}) == []


# ═════════════════════════════════════════════════════════════════════════════
#  Recorder (event building from synthetic input)
# ═════════════════════════════════════════════════════════════════════════════
def test_builder_records_clicks_with_control_names_and_groups_typing():
    p = FakeProbe()
    b = EventBuilder(p, own_pid=OWN_PID)
    p.at = {"name": "Search", "role": "Edit", "automation_id": "s1"}
    b.mouse_down(100, 50, "left", 1.0)
    b.mouse_up(100, 50, "left", 1.05)
    p.focus = {"name": "Search", "role": "Edit", "is_password": False}
    for i, ch in enumerate("Bobb"):
        b.key(ord(ch.upper()), ch, (), 2.0 + i / 10)
    b.key(0x08, "", (), 2.5)                                   # backspace fixes the typo inside the same run
    b.key(0x0D, "\r", (), 2.6)
    demo = b.finish(3.0)
    kinds = [e["kind"] for e in demo.events]
    assert kinds == ["focus", "click", "type", "key"]
    click = demo.events[1]
    assert click["element"]["name"] == "Search" and click["rel"] == [0.1, 0.0625]
    assert demo.events[2]["text"] == "Bob" and demo.events[3]["keys"] == "enter"
    assert demo.states and demo.states[0]["controls"]


def test_builder_never_keeps_password_text():
    p = FakeProbe()
    b = EventBuilder(p, own_pid=OWN_PID)
    p.focus = {"name": "Password", "role": "Edit", "is_password": True}
    for ch in "hunter2":
        b.key(ord(ch.upper()), ch, (), 1.0)
    demo = b.finish(2.0)
    t = next(e for e in demo.events if e["kind"] == "type")
    assert t["sensitive"] is True and t["text"] == "" and t["chars"] == 7
    assert "hunter2" not in json.dumps(demo.to_dict())


def test_builder_ignores_jarvis_own_windows():
    p = FakeProbe()
    p.win = {**p.win, "pid": OWN_PID, "process": "python.exe"}
    b = EventBuilder(p, own_pid=OWN_PID)
    b.mouse_down(5, 5, "left", 1.0)
    b.mouse_up(5, 5, "left", 1.1)
    b.key(ord("S"), "s", (), 1.2)
    demo = b.finish(2.0)
    assert demo.events == [] and demo.dropped >= 2


def test_builder_redacts_unknown_focus_and_rechecks_every_character():
    p = FakeProbe()
    b = EventBuilder(p, own_pid=OWN_PID)
    p.focus = {"name": "Search", "is_password": False}
    b.key(ord("A"), "a", (), 1.)
    p.focus = {"name": "Unclassified"}
    b.key(ord("B"), "b", (), 2.)
    p.focus = {"is_password": True}
    b.key(ord("C"), "c", (), 3.)
    def unavailable():
        raise RuntimeError("Focus lookup unavailable")
    p.focused_element = unavailable
    b.key(ord("D"), "d", (), 4.)
    b.key(ord("E"), "", (), 5.)
    p.focused_element = lambda: {"name": "Search", "is_password": False}
    b.key(ord("F"), "f", (), 6.)
    events = b.finish(7.).events
    assert [(e["text"], e["sensitive"], e["chars"]) for e in events if e["kind"] == "type"] == [
        ("a", False, 1), ("", True, 3), ("f", False, 1)]
    assert all(e["kind"] != "key" for e in events)


def test_builder_double_click_drag_scroll_and_shortcuts():
    p = FakeProbe()
    b = EventBuilder(p, own_pid=OWN_PID)
    p.at = {"name": "report.txt", "role": "ListItem"}
    b.mouse_down(200, 200, "left", 1.0); b.mouse_up(200, 200, "left", 1.05)
    b.mouse_down(201, 201, "left", 1.2); b.mouse_up(201, 201, "left", 1.25)
    b.mouse_down(10, 10, "left", 2.0); b.mouse_up(300, 300, "left", 2.3)
    b.wheel(-120, 50, 50, 3.0); b.wheel(-240, 50, 50, 3.2)
    b.key(ord("S"), "s", ("ctrl",), 4.0)
    b.key(0x09, "\t", ("shift",), 4.1)
    assert b.key(ord("X"), "x", ("ctrl", "alt"), 4.2) == "stop"        # the stop shortcut is never part of the lesson
    demo = b.finish(5.0)
    evs = [e for e in demo.events if e["kind"] != "focus"]
    assert evs[0]["kind"] == "click" and evs[0]["double"] is True
    assert evs[1]["kind"] == "drag"
    assert evs[2]["kind"] == "scroll" and evs[2]["amount"] == -3
    assert [e["keys"] for e in evs if e["kind"] == "key"] == ["ctrl+s", "shift+tab"]


def test_builder_stops_collecting_at_the_limit(monkeypatch):
    import core.skills.recorder as rec
    monkeypatch.setattr(rec, "MAX_EVENTS", 3)
    hit = []
    b = EventBuilder(FakeProbe(), own_pid=OWN_PID, on_limit=hit.append)
    for i in range(6):
        b.key(0x0D, "\r", (), float(i))
    assert len(b.demo.events) == 3 and hit == ["event limit"]


def test_recorder_runs_its_worker_without_hooks_and_reports_stop_key():
    from core.skills.recorder import Recorder
    got = threading.Event()
    r = Recorder(probe=FakeProbe(), on_stop_key=got.set)
    assert r.start("x", hooks=False)
    r._q.put(("k", ord("X"), 0, ("ctrl", "alt"), False, None, 1.0))
    r._q.put(("m", "down", "left", 10, 10, 1.1))
    r._q.put(("m", "up", "left", 10, 10, 1.2))
    demo = r.stop()
    assert got.wait(2.0)
    assert any(e["kind"] == "click" for e in demo.events)
    assert not r.running


# ═════════════════════════════════════════════════════════════════════════════
#  Inference
# ═════════════════════════════════════════════════════════════════════════════
def test_notepad_lesson_becomes_a_general_skill():
    sk = inference.infer(note_demo(), use_llm=False)
    assert sk.application == "notepad.exe" and sk.app_label == "Notepad"
    assert sk.steps[0].kind == "launch" and sk.steps[0].app == "Notepad"
    names = [p.name for p in sk.parameters]
    assert names == ["text", "file_name"]
    assert [s.text for s in sk.steps if s.kind == "type"] == ["{text}", "{file_name}"]
    ctrl_s = next(s for s in sk.steps if s.kind == "key")
    assert ctrl_s.expect.get("window_title_contains") == "Save as"          # the dialog is an expected state
    save = next(s for s in sk.steps if s.kind == "click")
    assert save.target.name == "Save" and save.target.role == "Button" and not save.target.allow_coordinates
    assert not sk.needs_confirmation()                                        # saving a file is not irreversible
    assert {"type": "window_title_contains", "value": "{file_name}", "optional": True} in sk.verification
    assert ["MenuItem", "File"] in sk.ui_signature
    assert validate(sk) == []


def test_chat_lesson_generalises_the_contact_and_guards_the_send():
    sk = inference.infer(chat_demo(), use_llm=False)
    assert [p.name for p in sk.parameters] == ["search_query", "message"]
    pick = [s for s in sk.steps if s.kind == "click"][1]
    assert pick.target.name == "{search_query}"                               # not "Bob Smith"
    enter = next(s for s in sk.steps if s.kind == "key")
    assert enter.irreversible and sk.needs_confirmation() and enter.id in sk.confirmation["before_steps"]
    assert any(v["type"] == "text_visible" for v in sk.verification)
    assert any("taskbar" in n for n in sk.notes)                              # the taskbar click was left out
    assert "send {message} to {search_query} on chatter" in sk.triggers


def test_send_button_is_marked_irreversible():
    d = chat_demo()
    d.events[-1] = {"t": 6, "kind": "click", "button": "left", "double": False, "rel": [0.9, 0.9], "window": d.events[1]["window"],
                    "element": {"name": "Send", "role": "Button"}, "near_text": ""}
    sk = inference.infer(d, use_llm=False)
    assert sk.steps[-1].irreversible and "send" in sk.steps[-1].risk_reason


def test_unnamed_click_is_kept_as_position_and_lowers_confidence():
    d = note_demo()
    d.events[-1]["element"] = {}
    sk = inference.infer(d, use_llm=False)
    click = next(s for s in sk.steps if s.kind == "click")
    assert click.target.allow_coordinates and click.target.rel_x == 0.8
    assert sk.confidence < inference.infer(note_demo(), use_llm=False).confidence
    assert any("position" in n for n in sk.notes)


def test_nothing_demonstrated_is_an_error():
    with pytest.raises(ValueError):
        inference.infer(Demonstration(), use_llm=False)


def test_model_sees_only_a_sanitised_outline_and_can_only_rename():
    seen = {}

    def fake_llm(system, prompt):
        seen["prompt"] = prompt
        return json.dumps({"name": "Message a contact", "purpose": "Send a chat message.",
                           "parameters": {"search_query": {"name": "recipient", "description": "who gets it"},
                                          "message": {"name": "BAD NAME"}},
                           "steps": {"2": "Open search"}, "triggers": ["message {recipient} saying {message}", "use {nope}"],
                           "risky_steps": [1, 99]})
    d = chat_demo()
    d.events[3]["text"] = "Bob 98765 bob@example.com"
    sk = inference.infer(d, use_llm=True, llm_call=fake_llm)
    for secret in ("98765", "bob@example.com", "hello", "Bob", "Smith"):           # list rows (contact names) are never named
        assert secret not in seen["prompt"], secret
    assert sk.name == "Message a contact"
    assert [p.name for p in sk.parameters] == ["recipient", "item", "message"]   # invalid rename refused; the clicked row is a value
    assert sk.steps[1].description == "Open search"
    assert "message {recipient} saying {message}" in sk.triggers and "use {nope}" not in sk.triggers
    assert len(sk.steps) == len(inference.infer(chat_demo(), use_llm=False).steps)
    assert not sk.steps[0].irreversible                                       # a launch step is never made "risky" by the model
    assert validate(sk) == []


def test_no_model_still_gives_a_usable_draft():
    def broken(system, prompt):
        raise RuntimeError("all providers failed")
    sk = inference.infer(note_demo(), use_llm=True, llm_call=broken)
    assert validate(sk) == [] and any("No AI model" in n for n in sk.notes)


def test_describe_never_shows_secrets():
    d = note_demo()
    d.events[1].update(sensitive=True, text="")
    sk = inference.infer(d, use_llm=False)
    text = inference.describe(sk)
    assert "secret" in text and "password field" in " ".join(sk.notes)


# ═════════════════════════════════════════════════════════════════════════════
#  Store and persistence
# ═════════════════════════════════════════════════════════════════════════════
def test_skills_survive_a_restart_and_keep_versions(store, tmp_path):
    sk = inference.infer(note_demo(), use_llm=False)
    sk.status = "approved"
    store.save(sk)
    sk2 = Skill.from_dict(sk.to_dict())
    sk2.purpose = "changed"
    store.save(sk2, change="fixed purpose")
    again = SkillStore(tmp_path / "skills", log=lambda m: None)            # a new process, a new conversation, another model
    got = again.find(sk.name)
    assert got and got.version == 2 and got.purpose == "changed"
    assert again.versions(sk.id) == [1]
    assert again.load_version(sk.id, 1).purpose != "changed"
    assert [h["change"] for h in got.history][-1] == "fixed purpose"


def test_drafts_are_kept_apart_and_damaged_files_recover(store):
    sk = inference.infer(note_demo(), use_llm=False)
    store.save_draft(sk)
    assert store.get_draft().id == sk.id and store.all() == []
    sk.status = "approved"
    store.save(sk)
    store.save(Skill.from_dict(sk.to_dict()))                                # second write leaves a .bak
    import os
    import time as _t
    os.utime(store.skills_path.with_name("skills.json.bak"), (_t.time() - 3600, _t.time() - 3600))
    store.skills_path.write_text("{ not json", encoding="utf-8")
    store._cache.clear()
    assert store.find(sk.name) is not None                                   # restored from the backup


def test_delete_archives_and_rollback_restores(store):
    eng = SkillEngine(store, use_llm=False, memory_hook=False, tool_names=lambda: set())
    sk = inference.infer(note_demo(), use_llm=False)
    store.save_draft(sk)
    eng.approve()
    eng.correct("call it Quick note", skill=sk.name)
    eng.approve()
    assert store.get(sk.id).name == "Quick note" and store.get(sk.id).version == 2
    assert "version 1" in eng.rollback("Quick note")
    assert store.get(sk.id).version == 3 and store.get(sk.id).name != "Quick note"
    assert "Deleted" in eng.delete(store.get(sk.id).name)
    assert store.all() == [] and store.versions(sk.id)


# ═════════════════════════════════════════════════════════════════════════════
#  Runner (fake desktop)
# ═════════════════════════════════════════════════════════════════════════════
def _note_skill():
    sk = inference.infer(note_demo(), use_llm=False)
    sk.status = "approved"
    return sk


NOTEPAD_CONTROLS = [Ctl("File", "MenuItem", 10, 10), Ctl("Edit", "MenuItem", 40, 10), Ctl("View", "MenuItem", 70, 10),
                    Ctl("Minimize", "Button", 900, 5), Ctl("Maximize", "Button", 930, 5), Ctl("Close", "Button", 960, 5),
                    Ctl("Settings", "Button", 980, 40), Ctl("Text editor", "Document", 500, 400)]


def _note_desk(with_dialog=True):
    desk = FakeDesktop()
    w = desk.add_window("notepad.exe", "Untitled - Notepad")
    desk.ctl[w["hwnd"]] = list(NOTEPAD_CONTROLS)

    def open_save(d):
        if with_dialog:
            dlg = d.add_window("notepad.exe", "Save as")
            d.ctl[dlg["hwnd"]] = [Ctl("File name:", "Edit", 300, 300), Ctl("Save", "Button", 600, 450)]
    desk.on_key["ctrl+s"] = open_save
    return desk


def test_runs_with_new_values_and_verifies():
    desk = _note_desk()
    sk = _note_skill()
    desk.on_click["Save"] = lambda d: d.windows.__setitem__("notepad.exe", {**d.windows["notepad.exe"], "title": "shopping - Notepad"}) or \
        setattr(d, "fg", d.windows["notepad.exe"])
    res = SkillRunner(desk, time_scale=0).run(sk, {"text": "call mum", "file_name": "shopping"})
    assert res.ok and res.status == "success" and res.verified is True, res.text()
    assert desk.typed == ["call mum", "shopping"]
    assert ("click", 600, 450, "left", False) in desk.log


def test_app_not_open_is_opened_with_open_app():
    desk = _note_desk()
    desk.windows.clear()
    desk.fg = None
    desk.ctl[-1] = list(NOTEPAD_CONTROLS)
    res = SkillRunner(desk, time_scale=0).run(_note_skill(), {"text": "a", "file_name": "b"})
    assert desk.opened == ["Notepad"]
    assert res.steps_done >= 2


def test_missing_control_stops_instead_of_clicking_blindly():
    desk = _note_desk()

    def renamed_dialog(d):
        dlg = d.add_window("notepad.exe", "Save as")
        d.ctl[dlg["hwnd"]] = [Ctl("File name:", "Edit", 300, 300), Ctl("Store", "Button", 600, 450)]   # app changed
    desk.on_key["ctrl+s"] = renamed_dialog
    res = SkillRunner(desk, time_scale=0).run(_note_skill(), {"text": "a", "file_name": "b"})
    assert not res.ok and res.status == "failed" and "clicking blindly" in res.message
    assert not any(e[0] == "click" for e in desk.log if len(e) > 1 and e[1:3] == (600, 450))


def test_expected_dialog_must_appear():
    desk = _note_desk(with_dialog=False)
    res = SkillRunner(desk, time_scale=0).run(_note_skill(), {"text": "a", "file_name": "b"})
    assert not res.ok and "Save as" in res.message and desk.typed == ["a"]


def test_stop_request_and_stop_keys_cancel_at_once():
    desk = _note_desk()
    stop = threading.Event()
    stop.set()
    res = SkillRunner(desk, time_scale=0).run(_note_skill(), {"text": "a", "file_name": "b"}, stop)
    assert res.status == "cancelled" and res.message.startswith("Stopped on request") and desk.log == []
    desk2 = _note_desk()
    desk2.on_key["ctrl+s"] = lambda d: setattr(d, "stop_keys", True)
    res = SkillRunner(desk2, time_scale=0).run(_note_skill(), {"text": "a", "file_name": "b"})
    assert res.status == "cancelled" and desk2.typed == ["a"]


def test_grabbing_the_mouse_hands_control_back():
    desk = _note_desk()
    sk = inference.infer(chat_demo(), use_llm=False)
    w = desk.add_window("chatter.exe", "Chatter")
    desk.ctl[w["hwnd"]] = [Ctl("Search", "Edit", 200, 80), Ctl("Alice Jones", "ListItem", 200, 240), Ctl("Type a message", "Edit", 600, 800)]
    desk.on_click["Search"] = lambda d: setattr(d, "mouse_override", (900, 10))     # the user moves the mouse away
    res = SkillRunner(desk, time_scale=0).run(sk, {"search_query": "Alice", "message": "hi"}, confirmed=True)
    assert res.status == "cancelled" and "moved the mouse" in res.message and desk.typed == []


def test_irreversible_skill_refuses_without_confirmation_and_verifies_send():
    desk = FakeDesktop()
    sk = inference.infer(chat_demo(), use_llm=False)
    w = desk.add_window("chatter.exe", "Chatter")
    desk.ctl[w["hwnd"]] = [Ctl("Search", "Edit", 200, 80), Ctl("Alice Jones", "ListItem", 200, 240), Ctl("Type a message", "Edit", 600, 800)]
    runner = SkillRunner(desk, time_scale=0)
    res = runner.run(sk, {"search_query": "Alice", "message": "see you"})
    assert not res.ok and "confirm" in res.message and desk.log == []
    desk.on_key["enter"] = lambda d: d.visible.add("see you")
    res = runner.run(sk, {"search_query": "Alice", "message": "see you"}, confirmed=True)
    assert res.ok and res.verified, res.text()
    assert ("click", 200, 240, "left", False) in desk.log                    # found "Alice Jones" through {search_query}
    assert desk.typed == ["Alice", "see you"] and ("key", "enter") in desk.log


def test_unexpected_dialog_and_changed_app_stop_the_run():
    desk = _note_desk()
    desk.dialog_win = {"hwnd": 999, "title": "Update available", "process": "notepad.exe"}
    res = SkillRunner(desk, time_scale=0).run(_note_skill(), {"text": "a", "file_name": "b"})
    assert not res.ok and "dialog" in res.message and desk.typed == []
    desk = _note_desk()
    w = desk.windows["notepad.exe"]
    desk.ctl[w["hwnd"]] = [Ctl("Brand new UI", "Button")]
    res = SkillRunner(desk, time_scale=0).run(_note_skill(), {"text": "a", "file_name": "b"})
    assert not res.ok and "looks different" in res.message and desk.typed == []


def test_missing_values_are_asked_for():
    res = SkillRunner(FakeDesktop(), time_scale=0).run(_note_skill(), {"text": "x"})
    assert res.status == "needs_input" and "file_name" in res.message and "[ASK_USER]" in res.message


def test_unverifiable_result_is_reported_honestly():
    desk = _note_desk()
    sk = _note_skill()
    sk.verification = [{"type": "text_visible", "value": "{text}"}]
    res = SkillRunner(desk, time_scale=0).run(sk, {"text": "zzz", "file_name": "b"})
    assert not res.ok and res.status == "failed" and "result check failed" in res.message
    sk.verification = []
    res = SkillRunner(_note_desk(), time_scale=0).run(sk, {"text": "zzz", "file_name": "b"})
    assert res.ok and res.status == "not_verified" and res.message.startswith("Not verified")
    from core.tool_result import Status, classify
    assert classify(res.message)[0] == Status.VERIFICATION_REQUIRED


# ═════════════════════════════════════════════════════════════════════════════
#  Engine: discovery, Teach Mode, review, approval, running
# ═════════════════════════════════════════════════════════════════════════════
class FakeRecorder:
    def __init__(self, demo, **kw):
        self.demo, self.running, self.event_count, self.error = demo, False, len(demo.events), ""
        self.kw = kw

    def start(self, task=""):
        self.running = True
        self.demo.task = task or self.demo.task
        return True

    def stop(self, stopped_by="user"):
        self.running = False
        self.demo.stopped_by = stopped_by
        return self.demo


ALL_TOOLS = {"send_message", "email_control", "play_media", "web_search", "file_controller", "computer_settings", "reminder",
             "weather_report", "browser_control", "open_app", "windows_control", "air_cursor", "search_files", "system_status",
             "desktop_skill", "flight_finder", "ui_task", "switch_window"}


def make_engine(store, demo=None, desk=None, notify=None):
    return SkillEngine(store, recorder_factory=lambda **kw: FakeRecorder(demo or note_demo(), **kw),
                       runner_factory=runner_for(desk or _note_desk()), use_llm=False, memory_hook=False,
                       notify=notify, tool_names=lambda: ALL_TOOLS)


@pytest.mark.parametrize("request_text,kind,tool", [
    ("open whatsapp and send hi to Bob", "native", "send_message"),
    ("send a message to my mom on telegram", "native", "send_message"),
    ("play believer on spotify", "native", "play_media"),
    ("set an alarm for 7", "native", "reminder"),
    ("find the pdf named invoice", "native", "search_files"),
    ("check the weather in Pune", "native", "weather_report"),
    ("turn the volume up", "native", "computer_settings"),
    ("save a note in Notepad", "unknown", ""),
    ("rename a layer in Photoshop", "unknown", ""),
    ("add a row in google sheets", "unknown", ""),
])
def test_discovery_prefers_existing_tools(store, request_text, kind, tool):
    d = make_engine(store).discover(request_text)
    assert d.kind == kind and d.tool == tool, (request_text, d)


def test_discovery_finds_plugins_then_learned_skills(store, monkeypatch):
    from core.tool_bus import BUS

    class Plugins:
        def get_tool_declarations(self):
            return [{"name": "jira_ticket", "description": "Create or update Jira tickets in the team's tracker."}]

        def has(self, n):
            return n == "jira_ticket"
    monkeypatch.setattr(BUS, "plugin_registry", Plugins())
    eng = make_engine(store)
    d = eng.discover("create a jira ticket for the login bug")
    assert d.kind == "plugin" and d.tool == "jira_ticket"
    sk = _note_skill()
    sk.triggers = ["save note {text} as {file_name}"]
    store.save(sk)
    d = eng.discover("save note buy eggs as shopping")
    assert d.kind == "skill" and d.values == {"text": "buy eggs", "file_name": "shopping"}


def test_teach_mode_refuses_what_jarvis_already_knows(store):
    eng = make_engine(store)
    msg = eng.teach_start("send a message on whatsapp")
    assert "already" in msg and not eng.teaching
    msg = eng.teach_start(force=True)                         # "teach anyway" keeps the task
    assert eng.teaching and "send a message on whatsapp" in msg
    eng.teach_cancel()
    assert not eng.teaching and store.get_draft() is None


def test_full_lesson_review_correct_approve_and_run(store):
    events = []
    desk = _note_desk()
    desk.on_click["Save"] = lambda d: setattr(d, "fg", {**d.windows["notepad.exe"], "title": "list - Notepad"})
    eng = make_engine(store, desk=desk)
    eng.on_status(events.append)
    assert "Teach Mode is on" in eng.teach_start("save a note in Notepad")
    review = eng.teach_stop()
    assert "Nothing is saved as a usable skill until you approve it" in review and "Steps:" in review
    assert store.all() == []                                                   # not runnable before approval
    assert "Changed" in eng.correct("rename parameter text to note")
    assert "Changed" in eng.correct('add trigger "jot {note} into {file_name}"')
    assert "did not change" in eng.correct("rename parameter nope to x")
    msg = eng.approve()
    assert "Saved" in msg and store.get_draft() is None
    out = eng.run(request="jot milk and bread into list")
    assert out.startswith("Done:"), out
    assert desk.typed == ["milk and bread", "list"]
    sk = store.all()[0]
    assert sk.stats["runs"] == 1 and sk.stats["succeeded"] == 1
    assert any(e.get("teaching") for e in events)


def test_risky_skill_waits_for_the_on_screen_confirmation(store, monkeypatch):
    from core import confirm
    monkeypatch.setattr(confirm, "asks", lambda: False)                       # the user's "no cards" setting...
    shown, reported = [], []
    confirm.bind(lambda t, d: shown.append((t, d)), lambda: None, result=lambda t, a, x: reported.append(x))
    try:
        desk = FakeDesktop()
        w = desk.add_window("chatter.exe", "Chatter")
        desk.ctl[w["hwnd"]] = [Ctl("Search", "Edit", 200, 80), Ctl("Alice Jones", "ListItem", 200, 240), Ctl("Type a message", "Edit", 600, 800)]
        desk.on_key["enter"] = lambda d: d.visible.add("hi")
        eng = make_engine(store, demo=chat_demo(), desk=desk)
        eng.teach_start(force=True)
        eng.teach_stop()
        eng.approve()
        out = eng.run(request="send hi to Alice on chatter")
        assert "[CONFIRMATION_PENDING]" in out and desk.log == []             # ...does not skip this one
        assert shown and "message: hi" in shown[0][1] and "Cannot be undone" in shown[0][1]
        done = threading.Event()
        confirm.set_continuation(None)
        confirm._pending.on_done = lambda ok, text: (reported.append(text), done.set())
        confirm.resolve(True)
        assert done.wait(5)
        assert reported[-1].startswith("Done:"), reported
        assert desk.typed == ["Alice", "hi"]
    finally:
        confirm.bind(None, None)
        confirm._pending = None
        confirm._waiting.clear()


def test_risky_skill_never_runs_without_an_interface(store, monkeypatch):
    from core import confirm
    monkeypatch.setattr(confirm, "_show_cb", None)
    desk = FakeDesktop()
    eng = make_engine(store, demo=chat_demo(), desk=desk)
    eng.teach_start(force=True)
    eng.teach_stop()
    eng.approve()
    out = eng.run(eng.store.all()[0].name, {"search_query": "A", "message": "b"})
    assert "have not done it" in out and desk.log == []


def test_run_asks_for_missing_values_and_unknown_skills(store):
    eng = make_engine(store)
    assert "no learned skill" in eng.run("nothing like this")
    eng.teach_start(force=True)
    eng.teach_stop()
    eng.approve()
    name = store.all()[0].name
    out = eng.run(name, {"text": "x"})
    assert "file_name" in out and "[ASK_USER]" in out


def test_stop_finishes_teach_mode_and_hotkey_path_notifies(store):
    told = []
    eng = make_engine(store, notify=lambda title, text: told.append((title, text)))
    eng.teach_start(force=True)
    assert "Teach Mode is off" in eng.stop()
    assert store.get_draft() is not None
    eng.discard()
    eng.teach_start(force=True)
    eng.recorder.kw["on_stop_key"]()                                             # Ctrl+Alt+X while recording
    for _ in range(50):
        if told:
            break
        threading.Event().wait(0.05)
    assert told and told[0][0] == "Teach Mode" and store.get_draft() is not None
    assert "Nothing is running" in eng.stop()


def test_a_draft_with_problems_cannot_be_approved(store):
    eng = make_engine(store)
    sk = inference.infer(note_demo(), use_llm=False)
    sk.steps.append(Step(len(sk.steps) + 1, "type", text="{ghost}"))
    store.save_draft(sk)
    assert "cannot save it yet" in eng.approve() and store.all() == []


def test_corrections_mark_risk_remove_steps_and_fix_values():
    sk = inference.infer(chat_demo(), use_llm=False)
    n = len(sk.steps)
    said = apply_corrections(sk, "step 3 sends; make search_query fixed as Bob")
    sk.sync_confirmation()
    assert sk.step(3).irreversible and 3 in sk.confirmation["before_steps"]
    assert sk.param("search_query").default == "Bob" and not sk.param("search_query").required
    apply_corrections(sk, "remove step 2")
    assert len(sk.steps) == n - 1 and [s.id for s in sk.steps] == list(range(1, n))
    assert len(said) == 2
    with pytest.raises(ValueError):
        apply_corrections(sk, "remove step 1")
    with pytest.raises(ValueError):
        apply_corrections(sk, {"triggers": ["say {missing}"]})


def test_works_with_no_model_and_after_an_engine_restart(store):
    eng = make_engine(store)
    eng.teach_start(force=True)
    eng.teach_stop()
    eng.correct('add trigger "jot {text} into {file_name}"')
    eng.approve()
    desk = _note_desk()
    desk.on_click["Save"] = lambda d: setattr(d, "fg", {**d.windows["notepad.exe"], "title": "list - Notepad"})
    fresh = SkillEngine(SkillStore(store.dir, log=lambda m: None), runner_factory=runner_for(desk), use_llm=False,
                        llm_call=lambda s, p: (_ for _ in ()).throw(RuntimeError("no model")), memory_hook=False,
                        tool_names=lambda: ALL_TOOLS)
    assert fresh.run(request="jot eggs into list").startswith("Done:")


def test_trigger_regex_needs_real_words():
    assert trigger_regex("{message}") is None
    assert trigger_regex("do {x}") is None
    rx = trigger_regex("send {message} to {who} on slack")
    m = rx.match("Jarvis, please send the report is ready to Priya on Slack!")
    assert m and m.group("message") == "the report is ready" and m.group("who") == "Priya"


# ═════════════════════════════════════════════════════════════════════════════
#  Integration: tool, router, permissions, confirm
# ═════════════════════════════════════════════════════════════════════════════
def test_tool_declaration_is_valid_and_dispatches(store, monkeypatch):
    from actions import desktop_skill as ds
    from core.action_loader import _validate_dict
    from core.skills import engine as engine_mod
    rec = _validate_dict(ds.TOOL, "desktop_skill.py")
    assert rec.valid, rec.error
    monkeypatch.setattr(engine_mod, "_ENGINE", make_engine(store))
    assert "Teach Mode is off" in ds.desktop_skill({"action": "status"})
    assert "not learned any" in ds.desktop_skill({"action": "list"})
    assert "already" in ds.desktop_skill({"action": "discover", "task": "play music on spotify"})
    assert "new to me" in ds.desktop_skill({"action": "discover", "task": "rename a layer in photoshop"})
    assert ds._values("recipient=Bob; message=see you, at 5") == {"recipient": "Bob", "message": "see you, at 5"}
    assert ds._values('{"a": 1}') == {"a": "1"}


def test_router_teach_commands_come_first_and_learned_triggers_last(store, monkeypatch):
    from core.command_router import route
    from core.skills import engine as engine_mod
    monkeypatch.setattr(engine_mod, "_ENGINE", make_engine(store))
    assert route("start teach mode") == ("desktop_skill", {"action": "teach_start"})            # not open_app "teach mode"
    assert route("Jarvis, let me show you how to export a report in Excel") == \
        ("desktop_skill", {"action": "teach_start", "task": "export a report in Excel"})
    assert route("stop teach mode") == ("desktop_skill", {"action": "teach_stop"})
    assert route("I'm done teaching") == ("desktop_skill", {"action": "teach_stop"})
    assert route("stop the skill") == ("desktop_skill", {"action": "stop"})
    assert route("run skill save note with text=hi; file_name=x")[1]["values"] == "text=hi; file_name=x"
    sk = _note_skill()
    sk.triggers = ["jot {text} into {file_name}", "open notepad and type {text}"]
    store.save(sk)
    assert route("jot hi into today") == ("desktop_skill", {"action": "run", "skill": sk.name, "request": "jot hi into today",
                                                            "values": "text=hi; file_name=today"})
    assert route("open notepad")[0] == "open_app"                                                # built-in tools still win
    assert route("send hi to Bob on whatsapp")[0] == "send_message"
    assert route("approve the skill") is None                                                    # no draft: not hijacked
    store.save_draft(inference.infer(note_demo(), use_llm=False))
    assert route("approve the skill") == ("desktop_skill", {"action": "approve"})
    assert route("step 3 sends") == ("desktop_skill", {"action": "correct", "change": "step 3 sends"})


def test_permissions_and_runtime_know_the_tool():
    from core import permissions, tool_runtime
    assert permissions.classify("desktop_skill", {"action": "list"})[0] == permissions.Level.LOW
    assert permissions.classify("desktop_skill", {"action": "run"})[0] == permissions.Level.MODIFY
    assert "desktop_skill" in permissions.SELF_GATED and not permissions.needs_runtime_gate("desktop_skill", {"action": "run"})
    assert tool_runtime.timeout_for("desktop_skill") == 300.0 and "desktop_skill" in tool_runtime.UI_TOOLS


def test_confirm_always_asks_even_when_cards_are_off(monkeypatch):
    from core import confirm
    monkeypatch.setattr(confirm, "asks", lambda: False)
    ran = []
    assert confirm.request("k1", "x", "y", run=lambda: ran.append(1) or "ran") == "ran"            # unchanged default
    monkeypatch.setattr(confirm, "_show_cb", None)
    out = confirm.request("k2", "x?", "y", run=lambda: ran.append(2) or "ran", always=True)
    assert "have not done it" in out and ran == [1]
    assert confirm.ask_and_wait("k3", "x?", "y", timeout=0.1, always=True) is False


def test_settings_page_and_pill_build_headless(store):
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from core.skills.ui import SkillsPage, install
    eng = make_engine(store)
    page = SkillsPage(eng)
    assert page.b_start.isEnabled() and not page.b_stop.isEnabled()
    eng.teach_start(force=True)
    page._on_status(eng.status())
    assert not page.b_start.isEnabled() and page.b_finish.isEnabled()
    bridge = install(eng)
    bridge._pill.show_status(eng.status())
    assert bridge._pill.isVisible()
    eng.teach_cancel()
    bridge._pill.show_status(eng.status())
    assert not bridge._pill.isVisible()
    page.deleteLater()
    app.processEvents()


# ═════════════════════════════════════════════════════════════════════════════
#  Fixes of 15 Nov 2026 (evening): what went wrong in the first real lesson
# ═════════════════════════════════════════════════════════════════════════════
def whatsapp_delete_demo() -> Demonstration:
    """Right-click a message, Delete, Delete for everyone: the lesson the user tried to give."""
    w = {"process": "whatsapp.root.exe", "title": "WhatsApp", "class": "X", "rect": [0, 0, 1200, 800]}
    d = Demonstration(task="delete a message in WhatsApp")
    d.events = [
        {"t": 1, "kind": "focus", "window": w},
        {"t": 2, "kind": "click", "button": "right", "double": False, "rel": [0.6, 0.5], "window": w,
         "element": {"name": "", "role": "Group"}, "near_text": "Hey, how the day is going on today?"},
        {"t": 3, "kind": "click", "button": "left", "double": False, "rel": [0.6, 0.6], "window": w,
         "element": {"name": "Delete", "role": "MenuItem"}, "near_text": ""},
        {"t": 4, "kind": "click", "button": "left", "double": False, "rel": [0.5, 0.5], "window": w,
         "element": {"name": "Delete for everyone", "role": "Button"}, "near_text": ""},
    ]
    return d


def test_clicked_content_becomes_a_value_with_the_lesson_as_default():
    sk = inference.infer(whatsapp_delete_demo(), use_llm=False)
    assert sk.app_label == "WhatsApp"
    item = sk.param("item")
    assert item and item.default == "Hey, how the day is going on today?" and not item.required
    assert sk.steps[1].button == "right" and sk.steps[1].target.text == "{item}"
    assert [s.irreversible for s in sk.steps] == [False, False, True, True] and sk.needs_confirmation()
    assert validate(sk) == []
    out = json.dumps(inference.outline(sk, {"item": item.default}))
    assert "how the day" not in out                                            # the message text never reaches a model


def test_deleting_another_message_uses_the_new_value():
    sk = inference.infer(whatsapp_delete_demo(), use_llm=False)
    desk = FakeDesktop()
    w = desk.add_window("whatsapp.root.exe", "WhatsApp")
    desk.ctl[w["hwnd"]] = [Ctl("", "Group", 700, 300, text="See you at five"), Ctl("", "Group", 700, 400, text="Old message"),
                           Ctl("Delete", "MenuItem", 720, 420), Ctl("Delete for everyone", "Button", 600, 450)]
    res = SkillRunner(desk, time_scale=0).run(sk, {"item": "See you at five"}, confirmed=True)
    assert res.ok, res.text()
    assert desk.log[0] == ("click", 700, 300, "right", False)


def test_tools_are_held_while_the_user_demonstrates(store, monkeypatch):
    from core import tool_runtime
    from core.skills import engine as engine_mod
    eng = make_engine(store)
    monkeypatch.setattr(engine_mod, "_ENGINE", eng)
    assert engine_mod.teach_gate("open_app", {"app_name": "Notepad"}) is None           # nothing is held outside a lesson
    msg = eng.teach_start(force=True)
    assert "[TEACH_MODE]" in msg and "Call NO tool" in msg
    held = engine_mod.teach_gate("open_app", {"app_name": "Notepad"})
    assert held and "must not operate the PC" in held and "[TEACH_MODE]" in held
    look = engine_mod.teach_gate("observe_screen", {})
    assert look and "no need to look at the screen" in look
    assert engine_mod.teach_gate("screen_process", {"text": "x"})
    for free in (("desktop_skill", {"action": "teach_stop"}), ("computer_settings", {"action": "volume_up"}), ("save_memory", {})):
        assert engine_mod.teach_gate(*free) is None
    assert engine_mod.teach_gate("computer_settings", {"action": "close_window"})
    ran = []
    res = tool_runtime.invoke("open_app", {"app_name": "Notepad"}, lambda p: ran.append(p) or "Opened.")
    assert ran == [] and not res.ok and "Teach Mode" in res.output                      # the one doorway refuses too
    from core.brain import clean_tool_text
    assert "[TEACH_MODE]" not in clean_tool_text(msg) and "Teach Mode is on" in clean_tool_text(msg)
    eng.teach_cancel()
    assert tool_runtime.invoke("open_app", {"app_name": "Notepad"}, lambda p: ran.append(p) or "Opened.").ok


def test_a_forgotten_lesson_finishes_or_cancels_itself(store, monkeypatch):
    import time as _t
    from core.skills import engine as engine_mod
    monkeypatch.setattr(engine_mod, "IDLE_POLL_S", 0.02)
    monkeypatch.setattr(engine_mod, "IDLE_FINISH_S", 0.05)
    monkeypatch.setattr(engine_mod, "IDLE_CANCEL_S", 0.05)
    told = []
    eng = make_engine(store, notify=lambda title, text: told.append(text))
    eng.teach_start(force=True)                                   # some actions were seen, then nothing
    eng.recorder.last_input_at = _t.time()
    for _ in range(100):
        if told:
            break
        _t.sleep(0.02)
    assert told and not eng.teaching and store.get_draft() is not None
    store.drop_draft(store.get_draft().id)
    told.clear()
    empty = Demonstration()
    eng2 = SkillEngine(store, recorder_factory=lambda **kw: FakeRecorder(empty, **kw), use_llm=False, memory_hook=False,
                       notify=lambda title, text: told.append(text), tool_names=lambda: ALL_TOOLS)
    eng2.teach_start(force=True)                                  # nothing was ever shown
    for _ in range(100):
        if told:
            break
        _t.sleep(0.02)
    assert told and "switched itself off" in told[0] and not eng2.teaching and store.get_draft() is None


def test_recorder_tracks_activity_and_helper_lines_are_parsed():
    import queue
    from core.skills.recorder import HelperSource, Recorder
    r = Recorder(probe=FakeProbe())
    assert r.start("x", hooks=False) and r.last_input_at == 0.0
    r._q.put(("m", "down", "left", 10, 10, 1.1))
    r._q.put(("m", "up", "left", 10, 10, 1.2))
    r.stop()
    assert r.last_input_at > 0
    assert HelperSource._python().lower().endswith(".exe") or HelperSource._python() == "python"
    assert isinstance(HelperSource(queue.Queue()).ok, bool)


def test_voice_prompt_teaches_the_lesson_rules():
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / "core" / "prompt.txt").read_text(encoding="utf-8")
    assert "LEARNED SKILLS AND TEACH MODE" in text and "NEVER REFUSE WORK INSIDE AN APP" in text
    assert "Call NO tool" in text and "teach_stop" in text and "Never invent a task" in text
