"""
Scenario J: a learned skill meets an app whose control was renamed. SIMULATED desktop (the learned-skill test fakes).
The approved skill must never change by itself; a verified run only PROPOSES a new version as a draft.
"""
from __future__ import annotations

import pytest

from core.self_healing import policies
from core.skills import inference
from core.skills.engine import SkillEngine
from core.skills.runner import SkillRunner
from core.skills.store import SkillStore
from tests.test_desktop_skills import NOTEPAD_CONTROLS, Ctl, FakeDesktop, note_demo


@pytest.fixture
def mode(monkeypatch):
    state = {"mode": "safe"}
    monkeypatch.setattr(policies, "settings", lambda: {**policies.DEFAULTS, "mode": state["mode"]})
    return state


def desk_with_save(label: str, extra=()):
    desk = FakeDesktop()
    w = desk.add_window("notepad.exe", "Untitled - Notepad")
    desk.ctl[w["hwnd"]] = list(NOTEPAD_CONTROLS)

    def open_save(d):
        dlg = d.add_window("notepad.exe", "Save as")
        d.ctl[dlg["hwnd"]] = [Ctl("File name:", "Edit", 300, 300), Ctl(label, "Button", 600, 450), *extra]
    desk.on_key["ctrl+s"] = open_save
    desk.on_click[label] = lambda d: setattr(d, "fg", {**d.windows["notepad.exe"], "title": "list - Notepad"})
    return desk


def approved_skill(store):
    sk = inference.infer(note_demo(), use_llm=False)
    next(s for s in sk.steps if s.kind == "click").target.name = "Save files"   # taught as "Save files"
    sk.status = "approved"
    return store.save(sk)


def test_J_renamed_button_is_found_and_only_proposed(tmp_path, mode):
    store = SkillStore(tmp_path / "skills", log=lambda m: None)
    sk = approved_skill(store)
    desk = desk_with_save("Save file")                                  # the app update renamed it to "Save file"
    eng = SkillEngine(store, runner_factory=lambda progress=None: SkillRunner(desk, progress=progress, time_scale=0),
                      use_llm=False, memory_hook=False, tool_names=lambda: set())
    out = eng.run(sk.name, {"text": "milk", "file_name": "list"})
    assert out.startswith("Done:") and "proposed update" in out, out
    assert ("click", 600, 450, "left", False) in desk.log
    saved = store.get(sk.id)
    assert saved.version == 1 and next(s for s in saved.steps if s.kind == "click").target.name == "Save files"   # untouched
    draft = store.get_draft(sk.id)
    assert draft and next(s for s in draft.steps if s.kind == "click").target.name == "Save file"
    assert "approve" in eng.approve() or store.get(sk.id).version == 2
    assert store.versions(sk.id) == [1]                                       # the old version stays restorable


def test_J_two_lookalikes_or_off_mode_stop_without_guessing(tmp_path, mode):
    store = SkillStore(tmp_path / "skills", log=lambda m: None)
    sk = approved_skill(store)
    desk = desk_with_save("Save file", extra=[Ctl("Save filez", "Button", 650, 450)])
    res = SkillRunner(desk, time_scale=0).run(sk, {"text": "a", "file_name": "b"})
    assert not res.ok and "did not guess" in res.message
    assert not any(e[0] == "click" and e[1:3] in ((600, 450), (650, 450)) for e in desk.log)     # neither look-alike clicked
    mode["mode"] = "off"
    desk2 = desk_with_save("Save file")
    res2 = SkillRunner(desk2, time_scale=0).run(sk, {"text": "a", "file_name": "b"})
    assert not res2.ok and "clicking blindly" in res2.message


def test_J_irreversible_step_is_never_redirected(tmp_path, mode):
    from core.self_healing.skill_healing import reacquire
    from core.skills.schema import Target
    hit, why = reacquire([Ctl("Send now", "Button")], Target(name="Send", role="Button"), irreversible=True)
    assert hit is None and "cannot be undone" in why
    hit, why = reacquire([Ctl("Delete", "Button")], Target(name="Save", role="Button"), irreversible=False)
    assert hit is None                                                        # a harmless button is never swapped for Delete
