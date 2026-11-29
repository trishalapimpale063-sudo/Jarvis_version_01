"""The floating answer box can be moved and resized, and a question on screen costs one model call."""
import os
import pathlib
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("JARVIS_DISABLE_INDEXING", "1")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import pytest
from PIL import Image
from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import QApplication, QWidget

import ui_extras as X
from actions import screen_agent as sa
from core import llm_router as R
from core.brain import Brain
from core.tool_bus import BUS

LEFT, NONE = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
START = QRect(100, 100, 500, 500)       # wide enough to shrink by 40 px even with the test platform's larger fonts


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


def settle(app):
    for _ in range(4):
        app.processEvents()
        time.sleep(0.01)


@pytest.fixture
def box(app):
    b = X.AnswerPopup()
    b.begin("Answer", "What is 6x7?")
    b.setGeometry(START)
    settle(app)
    yield b
    b.close()


def send(w, kind, gp, button=LEFT, buttons=LEFT):
    QApplication.sendEvent(w, QMouseEvent(kind, QPointF(w.mapFromGlobal(gp)), QPointF(gp), button, buttons, Qt.KeyboardModifier.NoModifier))


def drag(app, w, start, end):
    send(w, QEvent.Type.MouseButtonPress, start)
    send(w, QEvent.Type.MouseMove, QPoint((start.x() + end.x()) // 2, (start.y() + end.y()) // 2), NONE)
    send(w, QEvent.Type.MouseMove, end, NONE)
    send(w, QEvent.Type.MouseButtonRelease, end, LEFT, NONE)
    settle(app)


def centre(w):
    return w.mapToGlobal(w.rect().center())


def test_dragging_the_header_moves_the_window_not_the_card_inside_it(app, box):
    card = box.card.geometry()
    c = centre(box._hdr)
    drag(app, box._hdr, c, c + QPoint(60, 40))
    assert (box.x(), box.y()) == (160, 140)
    assert box.card.geometry() == card
    assert box.size() == START.size()


@pytest.mark.parametrize("name", ["_title", "_mood"])
def test_the_words_in_the_header_are_a_handle_too(app, box, name):
    w = getattr(box, name)
    c = centre(w)
    drag(app, w, c, c + QPoint(30, 20))
    assert (box.x(), box.y()) == (130, 120)


# where to press, relative to the card's rim, and which sides should follow the mouse
RIM = {"l": (0, 200), "r": (1, 200), "t": (200, 0), "b": (200, 1), "lt": (0, 0), "rt": (1, 0), "lb": (0, 1), "rb": (1, 1)}


def rim_point(box, edges):
    c = box.card.geometry()
    a, b = RIM[edges]
    x = (c.left() + 2 if a == 0 else c.right() - 2) if a in (0, 1) else c.left() + a
    y = (c.top() + 2 if b == 0 else c.bottom() - 2) if b in (0, 1) else c.top() + b
    return box.mapToGlobal(QPoint(x, y))


@pytest.mark.parametrize("edges", list(RIM))
@pytest.mark.parametrize("delta", [(40, 30), (-40, -30)])
def test_every_edge_and_corner_resizes_only_its_own_sides(app, box, edges, delta):
    p, (dx, dy) = rim_point(box, edges), delta
    assert box._edges_at(p) == edges
    drag(app, box, p, p + QPoint(dx, dy))
    g = box.geometry()
    assert g.left() == START.left() + (dx if "l" in edges else 0)
    assert g.right() == START.right() + (dx if "r" in edges else 0)
    assert g.top() == START.top() + (dy if "t" in edges else 0)
    assert g.bottom() == START.bottom() + (dy if "b" in edges else 0)
    assert box._moved


def test_the_clear_margin_outside_the_card_also_resizes(app, box):
    p = box.mapToGlobal(QPoint(box.width() - 3, 200))
    assert box._edges_at(p) == "r"


def test_the_grip_resizes(app, box):
    c = centre(box._grip)
    drag(app, box._grip, c, c + QPoint(50, 70))
    assert (box.width(), box.height()) == (550, 570)
    assert (box.x(), box.y()) == (100, 100)


def test_it_cannot_be_shrunk_past_its_minimum_and_the_far_side_stays_put(app, box):
    p = rim_point(box, "lt")
    drag(app, box, p, p + QPoint(600, 600))
    g = box.geometry()
    assert g.right() == START.right() and g.bottom() == START.bottom()
    assert g.width() >= 320 and g.height() >= 210


def test_the_text_and_the_buttons_still_work_as_before(app, box):
    v = box.body.viewport()
    c = centre(v)
    drag(app, v, c, c + QPoint(30, 30))
    assert box.geometry() == START and box._gesture is None

    c = centre(box._b_copy)
    send(box._b_copy, QEvent.Type.MouseButtonPress, c)
    assert box._gesture is None
    send(box._b_copy, QEvent.Type.MouseButtonRelease, c, LEFT, NONE)
    assert box._b_copy.text() == "✓"
    assert box.geometry() == START

    c = centre(box._input)
    send(box._input, QEvent.Type.MouseButtonPress, c)
    assert box._gesture is None
    send(box._input, QEvent.Type.MouseButtonRelease, c, LEFT, NONE)


def test_a_plain_click_on_the_header_changes_nothing(app, box):
    got = []
    box.placed.connect(lambda *a: got.append(a))
    c = centre(box._hdr)
    drag(app, box._hdr, c, c)
    assert got == [] and not box._moved


def test_the_cursor_shows_what_a_drag_will_do(app, box):
    send(box.card, QEvent.Type.MouseMove, rim_point(box, "r"), NONE, NONE)
    assert box.cursor().shape() == Qt.CursorShape.SizeHorCursor
    send(box.card, QEvent.Type.MouseMove, rim_point(box, "rb"), NONE, NONE)
    assert box.cursor().shape() == Qt.CursorShape.SizeFDiagCursor
    send(box.card, QEvent.Type.MouseMove, centre(box.card), NONE, NONE)
    assert box.cursor().shape() == Qt.CursorShape.ArrowCursor


def test_a_box_thrown_off_the_screen_comes_back_within_reach(app, box):
    c = centre(box._hdr)
    drag(app, box._hdr, c, c + QPoint(-3000, -3000))
    assert box._reachable(box.geometry())
    c = centre(box._hdr)
    drag(app, box._hdr, c, c + QPoint(5000, 5000))
    assert box._reachable(box.geometry())


def test_the_next_answer_opens_where_the_user_left_it(app, box):
    p = rim_point(box, "rb")
    drag(app, box, p, p + QPoint(60, 30))
    c = centre(box._hdr)
    drag(app, box._hdr, c, c + QPoint(50, 20))
    where = box.geometry()
    box.hide()
    box.begin("Answer", "Next one")
    box.chunk("text")
    settle(app)
    assert box.geometry() == where


def test_position_is_saved_and_restored_after_a_restart(app):
    win, saved = QWidget(), {}
    with patch("memory.config_manager.get_pref", lambda n, d=None: saved.get(n, d)), \
            patch("memory.config_manager.save_pref", lambda n, v: saved.__setitem__(n, v)), \
            patch("memory.config_manager.get_speak_answers", lambda: True):
        r = X.UiEventRouter(win)
        r.handle({"mode": "popup", "type": "begin", "title": "Answer", "question": "q"})
        r.popup.setGeometry(START)
        settle(app)
        c = centre(r.popup._hdr)
        drag(app, r.popup._hdr, c, c + QPoint(70, 50))
        assert saved["answer_box_geometry"] == [170, 150, 500, 500]
        r.popup.close()

        again = X.UiEventRouter(win)
        again.handle({"mode": "popup", "type": "begin", "title": "Answer", "question": "q"})
        settle(app)
        assert again.popup.geometry() == QRect(170, 150, 500, 500)
        again.popup.close()
    win.deleteLater()


@pytest.mark.parametrize("bad", [None, "x", [1, 2], ["a", "b", "c", "d"]])
def test_a_damaged_saved_position_is_ignored(app, bad):
    b = X.AnswerPopup()
    b.restore_place(bad)
    assert not b._moved and (b.width(), b.height()) == (480, 440)
    b.close()


def test_a_saved_position_on_a_monitor_that_is_gone_falls_back_to_the_corner(app):
    b = X.AnswerPopup()
    b.restore_place([9000, 9000, 500, 300])
    assert not b._moved and (b.width(), b.height()) == (500, 300)
    b.close()


def test_the_file_list_moves_too_and_new_rows_can_be_used_as_handles(app):
    f = X.FileChoicePopup()
    f.set_hits("notes", [{"name": "a.pdf", "folder": "C:/x", "path": "C:/x/a.pdf", "size": "1 KB", "date": "today"}])
    f.move(100, 100)
    settle(app)
    c = centre(f._hdr)
    drag(app, f._hdr, c, c + QPoint(40, 30))
    assert (f.x(), f.y()) == (140, 130)
    f.close()


# ── one model call for a question on screen ─────────────────────────────────
class _Ui:
    def __init__(self):
        self.events = []

    def ui_event(self, ev):
        self.events.append(ev)


@pytest.fixture
def screen():
    view = SimpleNamespace(image=Image.new("RGB", (400, 300), "white"), left=0, top=0, title="Sheet.pdf", process="msedge.exe", text=lambda: "Q5. pH of 0.001 M HCl?")
    ui = _Ui()
    brain = Brain(bus=BUS, ui=ui)
    with patch("core.screen_reader.is_locked", lambda: False), patch("core.screen_reader.perceive", lambda *a, **k: view), \
            patch.object(sa, "_brain", lambda p: brain):
        yield SimpleNamespace(ui=ui, brain=brain)


def test_a_question_on_screen_is_found_and_solved_in_one_call(screen):
    calls = []

    def fake(messages, **k):
        calls.append((messages, k))
        k["stream_cb"]("**Q:** pH of 0.001 M HCl?\n\n**Answer:** 3\nSPOKEN: It is three.")
        return R.LLMResult(text="", provider="gemini", model="m")

    with patch.object(R, "chat", fake), patch("core.vision.extract_question", side_effect=AssertionError("second model call")):
        out = sa.answer_question({"source": "screen", "which": "question 5"}, player=screen.ui)

    assert len(calls) == 1
    msgs, k = calls[0]
    assert k["need_vision"] and msgs[-1]["images"]
    assert "question 5" in msgs[-1]["content"] and "pH of 0.001" in msgs[-1]["content"]
    assert "[SPEAK_THIS]" in out and "It is three." in out
    begins = [e for e in screen.ui.events if e.get("type") == "begin"]
    assert begins[-1]["question"] == "question 5"                 # the box shows what was asked, not the instruction
    assert screen.brain._last["question"] == "question 5"


def test_with_no_written_model_the_voice_model_gets_the_screen_text(screen):
    def boom(*a, **k):
        raise R.LLMError("all failed", "unknown")

    with patch.object(R, "chat", boom), patch.object(BUS, "busy_with_voice_tool", lambda: True), patch.object(BUS, "mirror_next_reply") as mirror:
        out = sa.answer_question({"source": "screen", "which": "question 5"}, player=screen.ui)

    assert "[SCREEN_READ]" in out and "pH of 0.001" in out and "screenshot" not in out
    assert mirror.call_args[0][1] == "question 5"


def test_a_spoken_question_still_goes_straight_to_the_solver(screen):
    with patch.object(screen.brain, "solve", return_value={"provider": "gemini", "spoken": "ok"}) as solve:
        sa.answer_question({"question": "explain inertia", "source": "voice"}, player=screen.ui)
    assert solve.call_args[0][0] == "explain inertia"
    assert not solve.call_args[1].get("images")


def test_a_locked_pc_is_reported_without_calling_a_model(screen):
    with patch("core.screen_reader.is_locked", lambda: True), patch.object(R, "chat", side_effect=AssertionError("no call")):
        out = sa.answer_question({"source": "screen"}, player=screen.ui)
    assert "locked" in out
