"""The optional Claude-style skin: switches on, follows new widgets and dialogs, and restores the original exactly."""
from dataclasses import replace

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from ultimate import notebook, panel
from ultimate.claude_skin import PALETTES
from ultimate.preferences import CLAUDE_PRESETS, PRESETS, Preferences


@pytest.fixture
def window(tmp_path, monkeypatch):
    from ui import MainWindow
    monkeypatch.setattr(notebook, "PATH", tmp_path / "notes.sqlite")
    monkeypatch.setattr(panel.Panel, "_input_desktop_available", staticmethod(lambda: True))
    monkeypatch.setattr(panel, "_foreground_fills", lambda screen: False)
    app = QApplication.instance() or QApplication([])
    win = MainWindow("face.png")
    win.show()
    app.processEvents()
    try:
        yield win
    finally:
        win._ultimate.close()
        win.close()


def _state(win):
    return {w: (w.objectName(), w.styleSheet(), w.isVisible()) for w in [win, *win.findChildren(QWidget)]}


def test_claude_presets_are_offered_and_load(tmp_path):
    assert CLAUDE_PRESETS == ("Claude style · Light", "Claude style · Dark")
    assert set(CLAUDE_PRESETS) <= set(PRESETS)
    path = tmp_path / "prefs.json"
    replace(Preferences(), preset=CLAUDE_PRESETS[1]).save(path)
    assert Preferences.load(path).preset == CLAUDE_PRESETS[1]


def test_skin_switches_on_follows_new_widgets_and_restores_exactly(window):
    app = QApplication.instance()
    p = window._ultimate
    original = p.prefs
    chat = window._chat_area
    chat.add_message("user", "hello")
    app.processEvents()
    before = _state(window)

    p.apply(replace(original, preset="Claude style · Light"))
    app.processEvents()
    assert PALETTES["light"]["bg"] in window.styleSheet()
    assert not window.hud.isVisible() and not p.canvas.isVisible()
    assert not window._sidebar._bar_cpu.isVisible() and not window._clock_lbl.isVisible()
    user = chat._message_widgets[-1]
    assert user.property("role") == "user" and user.styleSheet() == ""
    assert window._composer._send_btn.objectName() == "claude_send"

    p.apply(replace(original, preset="Claude style · Dark"))
    app.processEvents()
    assert PALETTES["dark"]["bg"] in window.styleSheet()

    chat.add_message("assistant", "made while the skin is on")             # new widgets lose their inline look
    app.processEvents()
    new = chat._message_widgets[-1]
    assert new.styleSheet() == "" and new.property("role") == "assistant"
    box = QMessageBox(window)                                               # dialogs opened from JARVIS follow too
    box.show()
    app.processEvents()
    assert PALETTES["dark"]["bg"] in box.styleSheet()
    box.close()
    window._sidebar._toggle_collapse(); window._sidebar._toggle_collapse()  # expanding re-shows telemetry...
    app.processEvents(); app.processEvents()
    assert not window._sidebar._bar_cpu.isVisible()                         # ...the skin keeps it hidden

    new.setParent(None); chat._message_widgets.remove(new)
    p.apply(original)
    app.processEvents()
    assert box.styleSheet() == ""                                           # the dialog gets its own look back
    box.setParent(None)
    assert _state(window) == before
    assert window._claude_skin.variant is None


@pytest.mark.parametrize("preset", [n for n in PRESETS if n not in CLAUDE_PRESETS])
def test_other_presets_do_not_touch_the_window_style(window, preset):
    p = window._ultimate
    sheet = window.centralWidget().styleSheet()
    p.apply(replace(p.prefs, preset=preset))
    QApplication.instance().processEvents()
    assert window.centralWidget().styleSheet() == sheet and window.styleSheet() == ""
    assert window.hud.isVisible() == (preset == "Original HUD")
    assert p.canvas.isVisible() == (preset != "Original HUD")
