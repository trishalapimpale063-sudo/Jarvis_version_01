"""
core/output_meter.py — how loud this PC itself is playing right now (0.0 to 1.0).

When JARVIS starts a song, the microphone hears the PC's own speakers. On 13 Nov 2026 that music measured
3,000-6,000 at the microphone and was taken for the user interrupting: about 30 false interruptions in 25 seconds,
then a "turn" held open for minutes. Windows already knows what it is playing (the same meter the volume mixer
shows), so the voice gate can expect that sound instead of mistaking it for a voice.

Reads the default playback device's peak meter through pycaw on a small background thread. Opens no audio
stream and records nothing. level() is 0.0 whenever the meter cannot be read, which simply leaves the gate
working from the microphone alone.
"""
from __future__ import annotations

import platform
import threading
import time
from collections import deque

_WIN = platform.system() == "Windows"


class OutputMeter:
    POLL = 0.02            # seconds between readings
    HOLD = 0.30            # level() is the loudest reading in this many seconds (covers speaker-to-microphone delay)
    REOPEN = 10.0          # look up the default device again this often (headphones plugged in, device switched)

    def __init__(self):
        self._samples: deque = deque(maxlen=int(self.HOLD / self.POLL) + 2)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.available = False

    def start(self) -> "OutputMeter":
        if _WIN and (self._thread is None or not self._thread.is_alive()):
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, daemon=True, name="OutputMeter")
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def level(self) -> float:
        now = time.monotonic()
        best = 0.0
        for t, v in list(self._samples):
            if now - t <= self.HOLD and v > best:
                best = v
        return best

    def _open(self):
        import comtypes
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
        dev = AudioUtilities.GetSpeakers()
        raw = getattr(dev, "_dev", dev)                  # newer pycaw wraps the device object
        return raw.Activate(IAudioMeterInformation._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(IAudioMeterInformation)

    def _run(self) -> None:
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception as e:
            print(f"[OutputMeter] unavailable: {type(e).__name__}: {e}")
            return
        meter, opened, warned = None, 0.0, False
        while not self._stop.is_set():
            now = time.monotonic()
            try:
                if meter is None or now - opened > self.REOPEN:
                    meter, opened = self._open(), now
                self._samples.append((now, float(meter.GetPeakValue())))
                self.available = True
            except Exception as e:
                meter, self.available = None, False
                if not warned:
                    warned = True
                    print(f"[OutputMeter] cannot read the playback level ({type(e).__name__}); the voice gate uses the microphone alone")
                self._stop.wait(2.0)
                continue
            self._stop.wait(self.POLL)
