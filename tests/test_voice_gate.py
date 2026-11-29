"""Who is talking: the user, or the room? (core/voice_gate.py, core/output_meter.py, core/single_instance.py)

Pure tests on generated sound. No microphone, no speakers, no JARVIS files. The numbers come from the real room
measured on 13 Nov 2026: steady sound at a level of 1,100-1,700 with almost nothing above 1 kHz, which the old
detector (threshold capped at 1,500) passed on as "the user speaking" 65% of the time."""
import time
import uuid

import numpy as np
import pytest

from core import output_meter, single_instance
from core import voice_gate as vg

N = vg.FRAME
_rng = np.random.default_rng(5)


def _band(lo, hi, level, frames, rng=_rng):
    """Noise limited to lo..hi Hz, scaled so each frame's level is about `level`. -> list of int16-range frames"""
    n = frames * N
    spec = np.fft.rfft(rng.normal(0, 1, n))
    f = np.fft.rfftfreq(n, 1 / vg.RATE)
    spec[(f < lo) | (f > hi)] = 0
    x = np.fft.irfft(spec, n=n)
    x *= level / np.sqrt(np.mean(x * x))
    return [x[i * N:(i + 1) * N].astype(np.float32) for i in range(frames)]


def far(level, frames):
    """Sound from across the room: voice band only, nothing above 1 kHz."""
    return _band(250, 900, level, frames)


def near(level, frames):
    """A voice at the microphone: the same band plus the part above 1 kHz that distance removes."""
    return [a + b for a, b in zip(_band(250, 900, level * 0.8, frames), _band(1000, 5000, level * 0.6, frames))]


def run(gate, frames):
    out = []
    for fr in frames:
        out.append(gate.feed(*vg.measure(fr)))
    return out


# ── measuring one frame ──────────────────────────────────────────────────────
def test_level_is_the_plain_loudness_and_presence_is_the_part_above_1khz():
    t = np.arange(N) / vg.RATE
    low = 3000 * np.sin(2 * np.pi * 500 * t)
    high = 3000 * np.sin(2 * np.pi * 3000 * t)
    l1, p1 = vg.measure(low)
    l2, p2 = vg.measure(high)
    assert abs(l1 - 3000 / np.sqrt(2)) < 60 and abs(l2 - 3000 / np.sqrt(2)) < 60
    assert p1 < 0.05 * l1 and p2 > 0.8 * l2


@pytest.mark.parametrize("bad", [None, "not audio", [], np.array([np.nan, 1.0])])
def test_anything_that_is_not_audio_measures_as_silence(bad):
    assert vg.measure(bad) == (0.0, 0.0)


# ── a quiet room behaves exactly as before ───────────────────────────────────
def test_quiet_room_keeps_the_old_threshold_and_timing():
    g = vg.VoiceGate()
    run(g, far(35, 60))
    assert not g.loud and g.threshold == vg.MIN_LEVEL
    v = run(g, near(900, 3))
    assert [x.started for x in v] == [False, False, True]             # three frames (about 0.1 s) start it
    v = run(g, far(35, vg.END_FRAMES))
    assert [x.ended for x in v] == [False] * (vg.END_FRAMES - 1) + [True]
    assert vg.END_FRAMES * vg.FRAME / vg.RATE == 0.64
    assert vg.END_SILENCE_MS == 640


def test_before_the_first_second_nothing_counts_as_speech():
    g = vg.VoiceGate()
    assert not any(x.speech for x in run(g, near(5000, 20))) and not g.ready


def test_short_pause_between_words_keeps_one_utterance():
    g = vg.VoiceGate()
    run(g, far(35, 60))
    run(g, near(900, 8))
    # A 480 ms pause must not split a command into two separate tasks.
    paused = run(g, far(35, 15))
    resumed = run(g, near(900, 8))
    assert g.speaking and not any(v.ended or v.started for v in paused + resumed)


# ── the room that broke it on 13 Nov ─────────────────────────────────────────
def test_threshold_is_no_longer_capped_below_a_loud_room():
    g = vg.VoiceGate()
    run(g, far(1700, 120))
    assert g.loud and g.threshold > 1700 * 1.1                        # the old cap was 1500, under the room itself


def test_loud_far_background_is_never_passed_on_as_speech():
    g = vg.VoiceGate()
    frames = far(1200, 300) + far(2400, 60) + far(1200, 300)          # 21 s, with a louder stretch like the real room
    v = run(g, frames)
    assert sum(x.started for x in v) == 0 and not g.speaking and v[-1].loud


def test_a_near_voice_over_that_background_is_heard_and_closed_quickly():
    g = vg.VoiceGate()
    run(g, far(1200, 250))
    speech = [a + b for a, b in zip(near(5000, 60), far(1200, 60))]
    v = run(g, speech)
    first = next(i for i, x in enumerate(v) if x.started)
    assert first <= 8                                                # within about a quarter of a second
    after = run(g, far(1200, 40))
    ended = next(i for i, x in enumerate(after) if x.ended)
    assert ended == vg.END_FRAMES - 1 and not after[ended].forced


def test_far_sound_that_is_merely_loud_does_not_start_an_utterance():
    """Loudness alone is not enough in a loud room: it must also carry the part above 1 kHz."""
    g = vg.VoiceGate()
    run(g, far(1200, 250))
    v = run(g, far(6000, 30))
    assert sum(x.started for x in v) == 0


def test_a_vowel_dip_inside_a_sentence_does_not_end_it():
    g = vg.VoiceGate()
    run(g, far(1200, 250))
    run(g, [a + b for a, b in zip(near(6000, 20), far(1200, 20))])
    assert g.speaking
    weak = [a + b for a, b in zip(_band(250, 900, 4500, 15), _band(1000, 5000, 1200, 15))]      # loud, little above 1 kHz
    v = run(g, weak + [a + b for a, b in zip(near(6000, 10), far(1200, 10))])
    assert g.speaking and not any(x.ended for x in v)


def test_steady_new_sound_is_learned_as_the_room_within_seconds():
    """A radio switched on next to the microphone: it opens an utterance once, then becomes the room."""
    g = vg.VoiceGate()
    run(g, far(1200, 200))
    v = run(g, near(7000, 600))                                      # 19 s without a pause
    ends = [i for i, x in enumerate(v) if x.ended]
    assert sum(x.started for x in v) == 1 and len(ends) == 1
    assert ends[0] * vg.FRAME / vg.RATE < 8.0 and not g.speaking     # closed by itself; the old detector never closed it
    assert g.threshold > 7000


def test_sound_that_keeps_coming_in_bursts_is_closed_after_15_seconds_and_the_gate_gets_stricter():
    """Bursts closer together than 0.8 s never leave a pause, and the quiet gaps keep the room estimate low."""
    g = vg.VoiceGate()
    run(g, far(1200, 200))
    burst = []
    for _ in range(40):
        burst += near(8000, 6) + far(1200, 14)                       # 0.2 s loud, 0.45 s quiet, for 26 s
    before = g.threshold
    v = run(g, burst)
    forced = [i for i, x in enumerate(v) if x.forced]
    assert forced and v[forced[0]].ended and g.forced_ends >= 1
    assert forced[0] * vg.FRAME / vg.RATE <= 15.5
    strict = vg.VoiceGate()
    strict.__dict__.update({k: v_ for k, v_ in g.__dict__.items() if k not in ("_strict",)})
    strict._strict = 10
    relaxed = vg.VoiceGate()
    relaxed.__dict__.update({k: v_ for k, v_ in g.__dict__.items() if k not in ("_strict",)})
    relaxed._strict = 0
    assert strict.threshold == pytest.approx(relaxed.threshold * 1.5) and before > 0


# ── interrupting JARVIS ──────────────────────────────────────────────────────
def test_interruption_threshold_follows_the_room_instead_of_a_fixed_2400():
    quiet, loud = vg.VoiceGate(), vg.VoiceGate()
    for _ in range(100):
        quiet.observe(40, 5)
    for lv, pr in (vg.measure(f) for f in far(1700, 150) + far(3600, 30)):       # the real room: peaks of 3,000-4,000
        loud.observe(lv, pr)
    assert quiet.barge_threshold() == vg.BARGE_MIN == 2400.0
    assert quiet.barge_threshold(4000) == 6000.0                     # JARVIS's own voice in the speakers still counts
    assert loud.barge_threshold() > 3600
    lv, pr = vg.measure(far(3600, 1)[0])
    assert not loud.is_interruption(lv, pr)                          # 43 of these "interrupted" JARVIS on 13 Nov
    lv, pr = vg.measure(near(9000, 1)[0])
    assert loud.is_interruption(lv, pr)


# ── the PC's own music ───────────────────────────────────────────────────────
def test_music_the_pc_plays_is_expected_not_mistaken_for_a_voice():
    g = vg.VoiceGate()
    run(g, far(40, 60))
    music = near(4000, 120)                                          # the PC's speakers are near the microphone: full band
    g.note_output(0.5)
    for fr in music[:60]:
        g.observe(*vg.measure(fr))                                   # heard while the play task was still running
    assert 7000 < g.coupling < 9000 and 3500 < g.expected_echo < 4500
    v = run(g, music[60:])
    assert sum(x.started for x in v) == 0 and v[-1].loud             # was: 30 false interruptions in 25 s, then a stuck turn
    lv, pr = vg.measure(music[0])
    assert not g.is_interruption(lv, pr)
    v = run(g, [a + b for a, b in zip(near(14000, 20), music[:20])])
    assert any(x.started for x in v)                                 # speaking over the music still gets through
    g.note_output(0.0)
    assert g.expected_echo == 0.0


def test_first_second_of_a_song_cannot_interrupt_but_the_user_can_always_interrupt_jarvis_speaking():
    g = vg.VoiceGate()
    for _ in range(60):
        g.observe(40, 5)
    g.note_output(0.6)                                               # a song has just started; its level is not known yet
    lv, pr = vg.measure(near(5000, 1)[0])
    assert g.echo_unknown and not g.is_interruption(lv, pr) and not g.is_voice(lv, pr)
    assert g.is_interruption(lv, pr, speaker_level=1500, own_voice=True)        # JARVIS talking: the user is still heard
    for _ in range(30):
        g.observe(lv, pr)
    assert not g.echo_unknown and g.expected_echo > 3000


def test_output_meter_reports_the_loudest_recent_reading_and_zero_when_unreadable(monkeypatch):
    import sys
    from types import SimpleNamespace
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(CoInitialize=lambda: None))
    monkeypatch.setattr(output_meter, "_WIN", True)
    m = output_meter.OutputMeter()
    assert m.level() == 0.0
    now = time.monotonic()
    m._samples.extend([(now - 5.0, 0.9), (now - 0.2, 0.3), (now - 0.05, 0.1)])
    assert m.level() == 0.3                                          # the 5-second-old 0.9 no longer counts

    class Meter:
        def GetPeakValue(self):
            return 0.42
    live = output_meter.OutputMeter()
    monkeypatch.setattr(live, "_open", lambda: Meter())
    live.start()
    for _ in range(100):
        if live.level() == 0.42:
            break
        time.sleep(0.02)
    live.stop()
    assert live.level() == 0.42 and live.available

    broken = output_meter.OutputMeter()
    monkeypatch.setattr(broken, "_open", lambda: (_ for _ in ()).throw(OSError("no device")))
    broken.start()
    time.sleep(0.2)
    broken.stop()
    assert broken.level() == 0.0 and not broken.available


# ── one JARVIS at a time ─────────────────────────────────────────────────────
def test_a_second_jarvis_is_refused_while_the_first_holds_the_lock():
    name = f"Local\\JARVIS_test_{uuid.uuid4().hex}"
    try:
        assert single_instance.acquire(name) is True
        assert single_instance.acquire(name) is False                # what a second launch sees
    finally:
        single_instance.release()
    assert single_instance.acquire(name) is True                     # free again once the first one is gone
    single_instance.release()
