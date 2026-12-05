"""End-to-end check of every Ultimate menu feature in an isolated workspace (offscreen Qt).
usage: python tools/ultimate_ui_check.py reports/ultimate-check-<date>   (JARVIS may stay closed or open; nothing real is touched)"""
import os, sys, time, traceback, json, tempfile
from dataclasses import replace
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("JARVIS_DISABLE_INDEXING", "1")
ROOT = Path(__file__).resolve().parent.parent      # was E:\Jarvis_Upgraded, the old laptop's folder
sys.path.insert(0, str(ROOT))
from tools.run_tests import prepare_workspace  # noqa: E402

OUT = Path(sys.argv[1]).resolve(); OUT.mkdir(parents=True, exist_ok=True)
sandbox = prepare_workspace()

from PyQt6.QtCore import QTimer  # noqa: E402
from PyQt6.QtGui import QFontDatabase  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox, QWidget  # noqa: E402
app = QApplication.instance() or QApplication(sys.argv)
fdir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
for f in ("segoeui.ttf", "segoeuib.ttf", "consola.ttf", "bahnschrift.ttf", "seguiemj.ttf", "seguisym.ttf"):
    if (fdir / f).exists():
        QFontDatabase.addApplicationFont(str(fdir / f))

import ui  # noqa: E402
results = []


def settle(n=6):
    for _ in range(n):
        app.processEvents(); time.sleep(0.02)


def check(name):
    def deco(fn):
        t = time.perf_counter()
        try:
            note = fn() or ""
            results.append({"feature": name, "ok": True, "note": note, "ms": int((time.perf_counter() - t) * 1000)})
        except Exception as e:
            results.append({"feature": name, "ok": False, "note": f"{type(e).__name__}: {e}",
                            "trace": traceback.format_exc()[-1500:]})
        return fn
    return deco


def shot(widget, name):
    widget.grab().save(str(OUT / f"{name}.png"))


def close_modal_later(name, delay=300, collect=None):
    """Grab and close whatever modal dialog is open after `delay` ms."""
    def go():
        w = app.activeModalWidget()
        if w is not None:
            shot(w, name)
            if collect is not None:
                collect.append(w)
            if isinstance(w, QMessageBox):
                w.close()
            else:
                w.reject()
    QTimer.singleShot(delay, go)


win = ui.MainWindow(str(ROOT / "config" / "jarvis.ico"))
win.resize(1280, 800); win.show(); settle()
panel = win._ultimate


@check("Main window with Ultimate core (default preset)")
def _():
    shot(win, "01_main_default")
    return f"preset={panel.prefs.preset}, legacy HUD visible={win.hud.isVisible()}, core canvas visible={panel.canvas.isVisible()}"


@check("Ultimate menu lists all features")
def _():
    acts = [a.text() for a in win._ultimate_button.menu().actions()]
    assert len(acts) == 11 and "Agents" in acts, acts          # "Agents" (Command Center) added with the specialists
    return " | ".join(acts)


@check("Core presets, palettes and power modes render")
def _():
    from ultimate.preferences import PRESETS, PALETTES, POWER
    base = panel.prefs
    done = []
    for preset in list(PRESETS):
        for palette in list(PALETTES)[:2]:
            panel.apply(replace(base, preset=preset, palette=palette, power=list(POWER)[0]))
            settle(3)
            img = win.grab().toImage()
            assert not img.isNull()
            done.append(f"{preset}/{palette}")
        shot(win, f"02_preset_{preset.replace(' ', '_')}")
    for p in list(POWER):
        panel.apply(replace(base, power=p)); settle(2)
    panel.apply(base); settle(2)
    return f"{len(done)} preset/palette combos + {len(POWER)} power modes"


@check("Experience settings dialog opens and cancels")
def _():
    got = []
    close_modal_later("03_settings", collect=got)
    panel.settings()
    assert got, "settings dialog did not appear"
    return f"{len(got[0].findChildren(QWidget))} widgets"


@check("Visual Intelligence Hub: render, export, PNG")
def _():
    panel.visuals(); settle(8)
    hub = panel._dialogs["visuals"]
    shot(hub, "04_visuals")
    from ultimate.visual_spec import EXAMPLE
    if hasattr(hub, "editor"):
        hub.editor.setPlainText(EXAMPLE if isinstance(EXAMPLE, str) else json.dumps(EXAMPLE))
    hub.render_edit(); settle(4)
    png = Path(tempfile.mkdtemp()) / "v.png"
    ok = hub.save_png(str(png)) if hub.save_png.__code__.co_argcount > 1 else None
    shot(hub, "04b_visuals_rendered")
    return f"png saved={png.exists() and png.stat().st_size > 0 if ok is not False else ok}"


@check("Your World briefing (off and on)")
def _():
    panel.world(); settle(4)
    w = panel._dialogs["world"]
    w.refresh(False); settle(2)
    w.refresh(True); settle(4)
    shot(w, "05_world")
    return ""


@check("Notes & reminders: create, save, search, delete")
def _():
    panel.notes(); settle(4)
    n = panel._dialogs["notes"]
    n.new(); settle(2)
    n.title.setText("Ultimate check note")
    if hasattr(n, "body"):
        n.body.setPlainText("written by the offscreen check")
    n.save(); settle(3)
    items = n.db.items("Ultimate check")
    assert items, "note not saved"
    shot(n, "06_notes")
    n.current = items[0] if isinstance(items[0], dict) else n.current
    count_before = len(n.db.items(""))
    got = []
    QTimer.singleShot(200, lambda: [w.button(QMessageBox.StandardButton.Yes).click()
                                    for w in [app.activeModalWidget()] if isinstance(w, QMessageBox)])
    n.delete(); settle(3)
    return f"saved, then delete: {count_before} -> {len(n.db.items(''))} items"


@check("Reminder popup for a due item")
def _():
    from ultimate.notebook import Notebook
    nb = Notebook()
    nb.save(kind="Reminder", title="Check reminder", due=time.time() - 60)
    before = set(app.topLevelWidgets())
    panel.remind(); settle(4)
    popups = [w for w in app.topLevelWidgets() if w not in before and isinstance(w, QMessageBox) and w.isVisible()]
    assert popups, "no reminder popup"
    shot(popups[0], "07_reminder"); text = popups[0].text(); popups[0].close()
    panel.remind(); settle(2)
    again = [w for w in app.topLevelWidgets() if w not in before and isinstance(w, QMessageBox) and w.isVisible()]
    assert not again, "reminder shown twice"
    return text.replace("\n", " / ")


@check("Desktop Copilot dialog (window list only, nothing sent)")
def _():
    panel.explain = lambda *a, **k: "stub"
    panel.copilot(); settle(6)
    c = panel._dialogs["copilot"]
    shot(c, "08_copilot")
    return ""


@check("Anywhere setup & status")
def _():
    panel.anywhere(); settle(6)
    m = panel._dialogs["mobile"]
    shot(m, "09_anywhere")
    return m.label.text()


@check("Performance & privacy diagnostics")
def _():
    panel.diagnostics(); settle(4)
    d = panel._dialogs["diagnostics"]
    shot(d, "10_diagnostics")
    return ""


@check("Static desktop background export")
def _():
    from ultimate.wallpaper import save_background
    p = Path(tempfile.mkdtemp()) / "bg.png"
    ok = save_background(str(p), panel.prefs)
    assert ok and p.stat().st_size > 10_000, (ok, p.exists())
    return f"{p.stat().st_size // 1024} KB"


@check("Tour dialog")
def _():
    got = []
    close_modal_later("11_tour", collect=got)
    panel.tour()
    assert got
    return f"tour_seen={panel.prefs.tour_seen}"


@check("Floating mini assistant builds and shows")
def _():
    import ultimate.panel as up
    up._foreground_fills = lambda screen: False          # no real foreground window offscreen
    panel.apply(replace(panel.prefs, floating=True, push_to_talk=True)); settle(2)
    win.showMinimized(); settle(4); panel.refresh(); settle(3)
    assert panel.mini is not None and panel.mini.isVisible(), "mini not shown while minimized"
    shot(panel.mini, "12_mini")
    win.showNormal(); settle(4); panel.refresh(); settle(2)
    assert not panel.mini.isVisible(), "mini still shown after restore"
    panel.hide_mini(); settle(2)
    return f"mini hidden after Hide={panel.mini is None or not panel.mini.isVisible()}"


@check("Global push-to-talk shortcut registers and releases")
def _():
    panel.apply(replace(panel.prefs, push_to_talk=True)); settle(2)
    err = panel._hotkey_error
    panel.apply(replace(panel.prefs, push_to_talk=False)); settle(2)
    return f"offscreen register result: {err or 'ok'} (real-window check is separate); released"


@check("Hold-to-talk refuses without a voice session")
def _():
    panel.apply(replace(panel.prefs, push_to_talk=True)); settle(1)
    started = panel.begin()
    panel.finish()
    assert started is False
    return panel._notice


@check("Stop button with no task")
def _():
    panel.stop(); settle(2)
    return panel._notice


@check("All settings & integrations opens Settings hub")
def _():
    win._open_settings_hub(); settle(4)
    assert win._settings_modal.isVisible()
    win._settings_modal.close_modal()
    return ""


panel.close()
win.close(); settle()
(OUT / "results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
for r in results:
    print(("PASS " if r["ok"] else "FAIL ") + r["feature"] + (" — " + r["note"] if r["note"] else ""))
print(f"\n{sum(r['ok'] for r in results)}/{len(results)} passed")
