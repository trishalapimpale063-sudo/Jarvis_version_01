"""Deadlines, rescheduling and acknowledgement using an isolated notebook and Qt window."""
from dataclasses import replace
from time import monotonic, time

import pytest
from PyQt6.QtCore import QDateTime
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

from ultimate import notebook, panel


def test_deadlines_survive_restart_and_stale_acknowledgement(tmp_path):
    path = tmp_path / "notes.sqlite"
    db = notebook.Notebook(path)
    assert db.reminder_status(0) == ((), None) and not path.exists()
    key = db.save(kind="Reminder", title="First", due=20)
    assert db.reminder_status(19) == ((), 20)
    pending, deadline = db.reminder_status(20)
    assert pending == ((key, 20, "First"),) and deadline is None
    assert db.due(21) == []
    db = notebook.Notebook(path)
    assert db.reminder_status(21)[0] == pending
    db.save(kind="Reminder", title="Second", due=25, id=key, revision=1)
    updated, _ = db.reminder_status(25)
    db.acknowledge(pending)
    assert db.reminder_status(26)[0] == updated
    db.acknowledge(updated)
    assert db.reminder_status(27) == ((), None)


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


def test_minimized_deadline_alert_waits_for_explicit_acknowledgement(window):
    p = window._ultimate
    p.apply(replace(p.prefs, floating=True))
    window.showMinimized()
    QApplication.processEvents()
    db = notebook.Notebook()
    due = time() + .30
    db.save(kind="Reminder", title="Check the draft", due=due)
    p.remind()
    assert 0 < p._reminder_timer.interval() <= 300
    timeout = monotonic() + 3
    while not p._due_alerts and monotonic() < timeout:
        QTest.qWait(10)
    p.refresh()
    assert p.mini_due.isVisible() and p.mini_due.text() == "1 reminder due"
    assert p._reminder_popup is None
    p.mini_due.click()
    assert p._reminder_popup.isVisible() and "Check the draft" in p._reminder_popup.text()
    p._reminder_popup.reject()
    assert db.reminder_status(time())[0] == p._due_alerts
    p.reminder_button.click()
    p._ack_button.click()
    QApplication.processEvents()
    assert not p._due_alerts and db.reminder_status(time()) == ((), None)
    assert p._reminder_timer.interval() == 30_000


def test_notes_save_delete_and_lock_recompute_next_deadline(window, monkeypatch):
    p = window._ultimate
    p.notes()
    editor = p._dialogs["notes"]
    editor.kind.setCurrentText("Reminder")
    editor.title.setText("Local test")
    editor.due_at.setDateTime(QDateTime.currentDateTime().addSecs(6))
    editor.save()
    QApplication.processEvents()
    assert 0 < p._reminder_timer.interval() <= 6000
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    editor.delete()
    QApplication.processEvents()
    assert p._reminder_timer.interval() == 30_000
    notebook.Notebook().save(kind="Reminder", title="Overdue", due=time()-10)
    monkeypatch.setattr(p, "_input_desktop_available", lambda: False)
    p.remind()
    assert not p._due_alerts and p._reminder_timer.interval() == 5000
    monkeypatch.setattr(p, "_input_desktop_available", lambda: True)
    p.remind()
    assert p._due_alerts and p._reminder_popup.isVisible()


def test_original_hud_can_reopen_later_and_acknowledge_only_displayed_batch(window):
    p = window._ultimate
    p.apply(replace(p.prefs, preset="Original HUD", push_to_talk=False))
    assert p.hud.isHidden()
    db = notebook.Notebook()
    count = notebook.ALERT_BATCH + 2
    titles = [f"Reminder number {i:02d}" for i in range(count)]
    for i, title in enumerate(titles):
        db.save(kind="Reminder", title=title, due=100 + i)
    p.remind()
    assert [r[2] for r in p._due_alerts] == titles[:notebook.ALERT_BATCH]
    assert p._reminder_timer.interval() == 30_000
    popup = p._reminder_popup
    later = next(b for b in popup.buttons() if b.text() == "Later")
    later.click()
    assert not popup.isVisible() and p.reminder_button.isVisible()
    p.reminder_button.click()
    assert popup.isVisible() and titles[-1] not in popup.text()
    p._ack_button.click()
    QApplication.processEvents()
    assert popup.isVisible() and [r[2] for r in p._due_alerts] == titles[notebook.ALERT_BATCH:]
    assert titles[-1] in popup.text() and titles[0] not in popup.text()
    p._ack_button.click()
    QApplication.processEvents()
    assert p.hud.isHidden() and not p._due_alerts and not popup.isVisible()
