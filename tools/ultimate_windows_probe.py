"""Measure native Qt; optionally probe local mic frames without uploads or storing audio."""
import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import site
import statistics
import sys
import time


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--workspace', type=Path, required=True)
    p.add_argument('--deps', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--preview', type=Path)
    p.add_argument('--hardware', action='store_true')
    args = p.parse_args()
    workspace = args.workspace.resolve()
    if not (workspace / '.jarvis-test-workspace').is_file():
        p.error('The probe requires an isolated test workspace.')
    site.addsitedir(str(args.deps.resolve()))
    sys.path[:0] = [str(workspace), str(args.deps.resolve())]
    os.chdir(workspace)
    t0 = time.perf_counter()
    import psutil
    from PyQt6.QtCore import QEventLoop, Qt, QTimer
    from PyQt6.QtWidgets import QApplication
    from ui import MainWindow
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    w = MainWindow('face.png')
    w.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    w.resize(1180, 720)
    w.show()
    app.processEvents()
    cold_ms = (time.perf_counter() - t0) * 1000
    panel = getattr(w, '_ultimate', None)
    proc = psutil.Process()

    def wait(ms):
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def sample(ms):
        wait(200)
        start = time.perf_counter()
        first = proc.cpu_times()
        original_tick = getattr(w.hud, '_paint_tick', None)
        frames = panel.canvas.frame_count if panel else None
        wait(ms)
        end = time.perf_counter() - start
        now = proc.cpu_times()
        return {'cpu_percent_one_core': round(100 * ((now.user - first.user) + (now.system - first.system)) / end, 2),
                'rss_mib': round(proc.memory_info().rss / 2**20, 2), 'seconds': round(end, 3),
                'canvas_fps': round((panel.canvas.frame_count - frames) / end, 2) if panel else None,
                'legacy_tick_change': (w.hud._paint_tick - original_tick) if original_tick is not None else None}

    out = {'platform': app.platformName(), 'cold_window_ms': round(cold_ms, 2), 'foreground': sample(2400)}
    if args.preview:
        w.grab().save(str(args.preview))
    if panel:
        panel.apply(replace(panel.prefs, power='Low power'))
        out['low_power'] = sample(1700)
    w.showMinimized()
    out['minimized'] = sample(2200)
    if panel:
        panel.apply(replace(panel.prefs, floating=True, push_to_talk=True))
        wait(650)
        out['floating_visible_on_minimize'] = bool(panel.mini and panel.mini.isVisible())
        out['global_shortcut_registered'] = bool(panel.hotkey and panel.hotkey.registered)
        out['shortcut_error'] = panel._hotkey_error
        if panel.hotkey and panel.hotkey.registered:
            from ultimate.hotkey import PressShortcut
            from PyQt6.QtWidgets import QWidget
            other = QWidget()
            shortcut = PressShortcut(other, lambda: False, lambda: None, lambda: None)
            out['globally_reserved_shortcut_detects_conflict'] = bool(shortcut.register(panel.prefs.shortcut))
            shortcut.close()
            other.close()
        w.showNormal()
        wait(350)
        out['floating_hidden_on_restore'] = bool(panel.mini and not panel.mini.isVisible())
        before = time.perf_counter()
        w._state_sig.emit('SPEAKING')
        while time.perf_counter() - before < 1 and (panel._last_state or ('',))[0] != 'SPEAKING':
            wait(4)
        out['observed_speaking_state'] = (panel._last_state or ('',))[0] == 'SPEAKING'
        out['event_to_status_ms'] = round((time.perf_counter() - before) * 1000, 2)
        panel.close()
    w.hide()
    wait(120)
    warm = []
    for i in range(3):
        start = time.perf_counter()
        temp = MainWindow('face.png')
        temp.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        temp.show()
        app.processEvents()
        warm.append((time.perf_counter() - start) * 1000)
        if hasattr(temp, '_ultimate'):
            temp._ultimate.close()
        temp.hide()
        temp.deleteLater()
        wait(35)
    out['warm_window_ms_median'] = round(statistics.median(warm), 2)
    out['displays'] = [{'scale': screen.devicePixelRatio(), 'width': screen.size().width(), 'height': screen.size().height()} for screen in app.screens()]
    battery = psutil.sensors_battery() if hasattr(psutil, 'sensors_battery') else None
    out['ac_powered'] = battery.power_plugged if battery else None
    if args.hardware:
        from anywhere.desktop import desktop_state
        out['input_desktop'] = desktop_state()
        try:
            import sounddevice as sd
            import numpy as np
            counts = [0, 0]
            device = sd.query_devices(kind='input')

            def callback(data, frames, *_):
                counts[0] += frames
                if np.frombuffer(data, dtype=np.int16).any():
                    counts[1] += frames

            with sd.RawInputStream(samplerate=16000, channels=1, dtype='int16', callback=callback):
                sd.sleep(700)
            out['mic'] = {'default_input_opened': True, 'rate_hz': 16000, 'frames': counts[0], 'frames_in_nonzero_blocks': counts[1]}
        except Exception as ex:
            out['mic'] = {'default_input_opened': False, 'reason': f'{type(ex).__name__}: {ex}'}
    args.output.write_text(json.dumps(out, indent=2), encoding='utf-8')
    print(json.dumps(out, indent=2))


if __name__ == '__main__':
    main()
