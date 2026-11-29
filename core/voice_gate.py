"""
core/voice_gate.py — is the user talking to JARVIS, or is that just the room?

WHAT WENT WRONG (log of 13 Nov 2026)
    The microphone carried steady sound at 1,100-1,700 RMS (a TV, music or people elsewhere in the room, at high
    microphone gain). The speech threshold was capped at 1,500, so the room counted as "the user speaking" in 63% of
    samples. Background sound was streamed to Gemini without a break, its own detector never heard an end, and
    one "turn" stayed open for 103 seconds. Replies arrived 31 s and 260 s after the user had stopped talking.
    The same fixed numbers let the room interrupt JARVIS: 43 false interruptions in one morning.

WHAT IS MEASURED HERE, PER 32 ms FRAME
    level      overall loudness (RMS), as before
    presence   loudness above 1 kHz. Sound from across a room has lost most of this (6% of its energy on the
               real microphone); a voice near the microphone keeps it. So this band separates "near" from "far"
               far better than loudness alone.

    Both are compared with what the room itself has been doing for the last six seconds: its quiet level (20th
    percentile of all frames) and its usual peaks (90th percentile of frames that were not speech). Nothing is
    capped at a fixed number, so a loud room simply needs a voice that is clearly louder than the room.

IN A QUIET ROOM NOTHING CHANGES: the test is the old one (level above 2.5 x the floor, at least 108).

A sound that stays "speech" for 15 seconds without a pause in a loud room is the room having become louder, not a
sentence: the utterance is closed and the detector is made stricter for a few seconds while the new level is learned.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np

RATE = 16000
FRAME = 512                              # 32 ms
MIN_LEVEL = 108.0                        # the old quiet-room threshold (60 * 1.8)
LOUD_FLOOR = 300.0                       # above this the room is "loud": stricter rules, nothing streamed between utterances
MAX_LEVEL_THRESHOLD = 20000.0            # a threshold above this would mean nobody could ever be heard
WINDOW = 190                             # ~6 s of frames
EVERY = 8                                # recompute the percentiles every 8 frames (keeps the audio callback cheap)
START_FRAMES = 3                         # ~0.1 s of speech starts an utterance (quiet room)
START_FRAMES_LOUD = 4
END_FRAMES = 20                          # 0.64 s: responsive, with room for short pauses between words
END_SILENCE_MS = END_FRAMES * FRAME * 1000 // RATE
MAX_UTTERANCE_LOUD = int(15.0 * RATE / FRAME)
STRICT_FRAMES = int(6.0 * RATE / FRAME)  # how long the detector stays stricter after a forced end
PRESENCE_FROM_HZ = 1000.0
BARGE_MIN = 2400.0                       # the old fixed interruption threshold, now only the lower bound


@dataclass
class Verdict:
    speech: bool          # this frame is the user's voice
    started: bool         # an utterance began with this frame
    ended: bool           # the utterance ended with this frame (send the end-of-speech marker)
    loud: bool            # loud room: stream only while the user speaks
    level: float
    presence: float
    forced: bool = False  # ended because it ran too long, not because of silence


class _Stat:
    """Percentiles over the last few seconds, recomputed only now and then."""

    def __init__(self, window: int = WINDOW):
        self.buf: deque = deque(maxlen=window)
        self.n = 0
        self.p20 = 0.0
        self.p90 = 0.0

    def add(self, v: float) -> None:
        self.buf.append(float(v))
        self.n += 1
        if self.n % EVERY == 0 and len(self.buf) >= 24:
            a = np.fromiter(self.buf, dtype=np.float32)
            self.p20 = float(np.percentile(a, 20))
            self.p90 = float(np.percentile(a, 90))


_HANN = np.hanning(FRAME).astype(np.float32)
_FREQS = np.fft.rfftfreq(FRAME, 1.0 / RATE)
_HIGH = _FREQS >= PRESENCE_FROM_HZ
_NORM = float(FRAME * np.sum(_HANN ** 2) / 2.0)


def measure(samples) -> tuple[float, float]:
    """-> (level, presence) of one frame of int16 samples. (0, 0) for anything that is not audio."""
    try:
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError):
        return 0.0, 0.0
    if x.size == 0 or not np.isfinite(x).all():
        return 0.0, 0.0
    level = float(np.sqrt(np.mean(x * x)))
    if x.size != FRAME:
        x = np.resize(x, FRAME) if x.size > FRAME else np.pad(x, (0, FRAME - x.size))
    spec = np.abs(np.fft.rfft((x - x.mean()) * _HANN)) ** 2
    presence = float(np.sqrt(spec[_HIGH].sum() / _NORM))
    return level, presence


class VoiceGate:
    # Chosen from a sweep over four synthetic rooms shaped like the real one (13 Nov 2026): with these two values pure
    # background was passed on 2.9% of the time (the old detector: 85-90%), 30 of 32 commands were heard at 3.7x the
    # room's median level and 32 of 32 at 5.6x. Lower values hear quieter voices but let more of the room through.
    LEVEL_PEAK_FACTOR = 1.15              # loud room: a voice must exceed the room's usual peaks by this much
    PRESENCE_PEAK_FACTOR = 2.5            # ... and its above-1-kHz peaks by this much
    CONTINUE_LEVEL = 0.8                  # once speaking, this fraction of both thresholds keeps the utterance open
    CONTINUE_PRESENCE = 0.6
    START_OF = 8                          # loud room: START_FRAMES_LOUD strong frames within this many start an utterance

    ECHO_FACTOR = 2.0                     # a voice must be this much louder than the PC's own sound at the microphone
    OUTPUT_AUDIBLE = 0.02                 # playback-meter reading above which the PC counts as "playing something"

    def __init__(self):
        self._recent: deque = deque(maxlen=self.START_OF)
        self.output = 0.0                 # what the PC itself is playing right now, 0..1 (core/output_meter.py)
        self._ratios: deque = deque(maxlen=250)
        self.coupling = 0.0               # learned: microphone level per unit of playback level
        self.all_level = _Stat()          # every frame: follows a room that got louder even while "speech" is detected
        self.all_presence = _Stat()
        self.quiet_level = _Stat()        # only frames that were not speech: the room's usual peaks
        self.quiet_presence = _Stat()
        self.speaking = False
        self._run = 0                     # consecutive speech frames
        self._gap = 0                     # consecutive non-speech frames inside an utterance
        self._length = 0                  # frames since the utterance started
        self._strict = 0                  # frames left in "stricter" mode
        self.forced_ends = 0

    # ── what the room is doing ───────────────────────────────────────────────
    @property
    def ready(self) -> bool:
        """False for the first second, before there is any estimate of the room."""
        return self.all_level.n >= 32

    @property
    def floor(self) -> float:
        return self.all_level.p20

    @property
    def loud(self) -> bool:
        return self.ready and (self.floor > LOUD_FLOOR or self.expected_echo > LOUD_FLOOR)

    # ── the PC's own sound (music it is playing) ─────────────────────────────
    def note_output(self, playback_level: float) -> None:
        self.output = max(0.0, float(playback_level or 0.0))

    def _learn_echo(self, level: float) -> None:
        """While the PC plays something, remember how loud that arrives at the microphone. The median over the last
        eight seconds is used, so the user talking over the music for part of that time does not shift it much."""
        if self.output > self.OUTPUT_AUDIBLE:
            self._ratios.append(level / self.output)
            if len(self._ratios) >= 30 and (self.coupling == 0.0 or len(self._ratios) % EVERY == 0):
                self.coupling = float(np.median(np.fromiter(self._ratios, dtype=np.float32)))

    @property
    def expected_echo(self) -> float:
        """Level the microphone is expected to show from the PC's own playback alone."""
        return self.coupling * self.output if self.output > self.OUTPUT_AUDIBLE else 0.0

    @property
    def echo_unknown(self) -> bool:
        """The PC has started playing something and it is not yet known how loud that arrives at the microphone
        (about the first second, once). Until it is, that sound must not count as a voice or an interruption."""
        return self.output > self.OUTPUT_AUDIBLE and len(self._ratios) < 30

    @property
    def threshold(self) -> float:
        """Level a frame must exceed to count as speech."""
        base = max(MIN_LEVEL, self.floor * 2.5, self.expected_echo * self.ECHO_FACTOR)
        if self.loud:
            base = max(base, self.quiet_level.p90 * self.LEVEL_PEAK_FACTOR)
            if self._strict:
                base *= 1.5
        return min(MAX_LEVEL_THRESHOLD, base)

    @property
    def presence_threshold(self) -> float:
        """Above-1-kHz level a frame must also exceed, in a loud room."""
        base = max(40.0, self.all_presence.p20 * 2.5, self.quiet_presence.p90 * self.PRESENCE_PEAK_FACTOR)
        return base * (1.5 if self._strict else 1.0)

    def is_voice(self, level: float, presence: float) -> bool:
        """Strong evidence: what it takes to start an utterance."""
        if not self.ready or self.echo_unknown or level <= self.threshold:
            return False
        return presence > self.presence_threshold if self.loud else True

    def still_voice(self, level: float, presence: float) -> bool:
        """Weaker evidence, enough to keep an utterance going: vowels carry little above 1 kHz, so a spoken
        sentence dips below the starting threshold many times without the speaker having stopped."""
        if not self.ready or level <= self.threshold * (self.CONTINUE_LEVEL if self.loud else 1.0):
            return False
        return presence > self.presence_threshold * self.CONTINUE_PRESENCE if self.loud else True

    def barge_threshold(self, speaker_level: float = 0.0, own_voice: bool = False) -> float:
        """How loud the microphone must be to count as the user interrupting JARVIS or a running task.
        own_voice: JARVIS itself is speaking. Its voice is what the playback meter shows then, and `speaker_level`
        (taken from the very samples being played) already accounts for it, so the playback term is left out."""
        echo = 0.0 if own_voice else self.expected_echo * 2.2
        return max(BARGE_MIN, speaker_level * 1.5, self.quiet_level.p90 * 2.0, self.floor * 3.0, echo)

    def is_interruption(self, level: float, presence: float, speaker_level: float = 0.0, own_voice: bool = False) -> bool:
        if not own_voice and self.echo_unknown:
            return False
        if level <= self.barge_threshold(speaker_level, own_voice):
            return False
        return presence > self.presence_threshold * 1.3 if self.loud else True

    # ── feeding frames ───────────────────────────────────────────────────────
    def observe(self, level: float, presence: float) -> None:
        """A frame heard while JARVIS is not listening for a command (a task is running): the room is still learned."""
        self._learn_echo(level)
        self.all_level.add(level)
        self.all_presence.add(presence)
        self.quiet_level.add(level)
        self.quiet_presence.add(presence)

    def reset_utterance(self) -> None:
        self.speaking = False
        self._run = self._gap = self._length = 0
        self._recent.clear()

    def feed(self, level: float, presence: float) -> Verdict:
        """One frame while listening. Returns what to do with it."""
        loud_before = self.loud
        strong = self.is_voice(level, presence)
        voice = strong or (self.speaking and self.still_voice(level, presence))
        self._learn_echo(level)
        self.all_level.add(level)
        self.all_presence.add(presence)
        if not voice:
            self.quiet_level.add(level)
            self.quiet_presence.add(presence)
        if self._strict:
            self._strict -= 1

        started = ended = forced = False
        self._recent.append(strong)
        self._run = self._run + 1 if strong else 0
        if not self.speaking:
            begin = (sum(self._recent) >= START_FRAMES_LOUD) if loud_before else (self._run >= START_FRAMES)
            if begin:
                self.speaking = started = True
                self._length = self._gap = 0
        elif voice:
            self._gap = 0
        else:
            self._gap += 1
            if self._gap >= END_FRAMES:
                ended = True
        if self.speaking and not ended:
            self._length += 1
            if loud_before and self._length >= MAX_UTTERANCE_LOUD:
                ended = forced = True
                self._strict = STRICT_FRAMES
                self.forced_ends += 1
        if ended:
            self.reset_utterance()
        return Verdict(voice, started, ended, self.loud, level, presence, forced)
