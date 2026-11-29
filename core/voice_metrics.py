"""
core/voice_metrics.py
High-precision structured latency tracker and diagnostics for Jarvis voice pipeline.

Measures:
- Microphone capture start & transmission
- User speech start & endpoint detection
- Hybrid VAD signal transmission (audio_stream_end)
- Speech recognition completion (input transcription)
- Model response start
- First response audio chunk received
- First audio chunk written to output stream (first audible output)
- Turn completion & total turn duration
- Disconnection and reconnection timing & diagnostics
"""

from __future__ import annotations

import time
import logging
from dataclasses import dataclass
from typing import Optional, Callable

logger = logging.getLogger("JarvisMetrics")


@dataclass
class VoiceTurnMetrics:
    turn_id: int
    t_speech_start: Optional[float] = None
    t_speech_endpoint: Optional[float] = None
    t_endpoint_sent: Optional[float] = None
    t_input_transcription: Optional[float] = None
    t_model_first_content: Optional[float] = None
    t_first_audio_chunk: Optional[float] = None
    t_first_audio_playback: Optional[float] = None
    t_turn_complete: Optional[float] = None
    user_transcript: str = ""
    model_transcript: str = ""
    audio_chunks_received: int = 0
    total_audio_bytes: int = 0

    @property
    def speech_to_endpoint_ms(self) -> Optional[float]:
        if self.t_speech_start and self.t_speech_endpoint:
            return round((self.t_speech_endpoint - self.t_speech_start) * 1000, 1)
        return None

    @property
    def endpoint_to_first_audio_ms(self) -> Optional[float]:
        """Core response latency: time from user finished speaking to first audio received."""
        if self.t_speech_endpoint and self.t_first_audio_chunk:
            return round((self.t_first_audio_chunk - self.t_speech_endpoint) * 1000, 1)
        return None

    @property
    def endpoint_to_playback_ms(self) -> Optional[float]:
        """Time from user finished speaking to first sound played."""
        if self.t_speech_endpoint and self.t_first_audio_playback:
            return round((self.t_first_audio_playback - self.t_speech_endpoint) * 1000, 1)
        return None

    @property
    def recognition_latency_ms(self) -> Optional[float]:
        """Time from speech endpoint to input transcription display."""
        if self.t_speech_endpoint and self.t_input_transcription:
            return round((self.t_input_transcription - self.t_speech_endpoint) * 1000, 1)
        return None

    @property
    def total_turn_duration_ms(self) -> Optional[float]:
        if self.t_speech_start and self.t_turn_complete:
            return round((self.t_turn_complete - self.t_speech_start) * 1000, 1)
        return None

    def summary(self) -> dict:
        return {
            "turn_id": self.turn_id,
            "speech_duration_ms": self.speech_to_endpoint_ms,
            "recognition_latency_ms": self.recognition_latency_ms,
            "endpoint_to_first_audio_ms": self.endpoint_to_first_audio_ms,
            "endpoint_to_playback_ms": self.endpoint_to_playback_ms,
            "total_turn_duration_ms": self.total_turn_duration_ms,
            "audio_chunks": self.audio_chunks_received,
            "total_audio_bytes": self.total_audio_bytes,
        }


class VoiceMetricsTracker:
    def __init__(self, logger_fn: Optional[Callable[[str], None]] = None):
        self._turn_counter = 0
        self._current_turn: Optional[VoiceTurnMetrics] = None
        self._history: list[VoiceTurnMetrics] = []
        self._logger_fn = logger_fn or (lambda msg: print(f"[Metrics] {msg}"))
        self._session_start_time = time.monotonic()
        self._disconnection_events: list[dict] = []

    def start_turn(self) -> VoiceTurnMetrics:
        self._turn_counter += 1
        self._current_turn = VoiceTurnMetrics(
            turn_id=self._turn_counter,
            t_speech_start=time.monotonic()
        )
        return self._current_turn

    def get_current_turn(self) -> VoiceTurnMetrics:
        if self._current_turn is None:
            return self.start_turn()
        return self._current_turn

    def mark_speech_start(self):
        # A local noise trigger may have ended without any server response. A new utterance must not inherit
        # that old endpoint (which made seconds/minutes of idle time look like recognition latency).
        pending = self._current_turn
        if (pending is not None and pending.t_speech_endpoint is not None
                and pending.t_first_audio_chunk is None and pending.t_model_first_content is None):
            self.start_turn()
            return
        turn = self.get_current_turn()
        if turn.t_speech_start is None:
            turn.t_speech_start = time.monotonic()

    def mark_speech_endpoint(self):
        turn = self.get_current_turn()
        if turn.t_speech_endpoint is None:
            turn.t_speech_endpoint = time.monotonic()

    def mark_endpoint_sent(self):
        turn = self.get_current_turn()
        turn.t_endpoint_sent = time.monotonic()

    def mark_input_transcription(self, text: str):
        turn = self.get_current_turn()
        turn.t_input_transcription = time.monotonic()
        turn.user_transcript = text

    def mark_model_first_content(self):
        turn = self.get_current_turn()
        if turn.t_model_first_content is None:
            turn.t_model_first_content = time.monotonic()

    def mark_first_audio_chunk(self, chunk_len: int = 0):
        turn = self.get_current_turn()
        now = time.monotonic()
        if turn.t_first_audio_chunk is None:
            turn.t_first_audio_chunk = now
            if turn.t_speech_endpoint:
                e2a = round((now - turn.t_speech_endpoint) * 1000, 1)
                self._logger_fn(f"First audio chunk received: {e2a}ms after speech endpoint")
        turn.audio_chunks_received += 1
        turn.total_audio_bytes += chunk_len

    def mark_first_audio_playback(self):
        turn = self.get_current_turn()
        now = time.monotonic()
        if turn.t_first_audio_playback is None:
            turn.t_first_audio_playback = now
            if turn.t_speech_endpoint:
                e2p = round((now - turn.t_speech_endpoint) * 1000, 1)
                self._logger_fn(f"First audible playback: {e2p}ms after speech endpoint")

    def mark_turn_complete(self, model_text: str = ""):
        if self._current_turn is None:
            return
        turn = self._current_turn
        turn.t_turn_complete = time.monotonic()
        turn.model_transcript = model_text

        # Output structured summary
        summary = turn.summary()
        self._history.append(turn)
        self._current_turn = None

        log_parts = [f"Turn #{summary['turn_id']} complete:"]
        if summary['endpoint_to_first_audio_ms'] is not None:
            log_parts.append(f"Speech->Audio: {summary['endpoint_to_first_audio_ms']}ms")
        if summary['endpoint_to_playback_ms'] is not None:
            log_parts.append(f"Speech->Playback: {summary['endpoint_to_playback_ms']}ms")
        if summary['recognition_latency_ms'] is not None:
            log_parts.append(f"Recognition: {summary['recognition_latency_ms']}ms")
        if summary['total_turn_duration_ms'] is not None:
            log_parts.append(f"Total: {summary['total_turn_duration_ms']}ms")

        self._logger_fn(" | ".join(log_parts))

    def record_disconnection(self, reason: str, details: str = "", will_reconnect: bool = True):
        event = {
            "timestamp": time.time(),
            "uptime_seconds": round(time.monotonic() - self._session_start_time, 1),
            "reason": reason,
            "details": details,
            "will_reconnect": will_reconnect,
        }
        self._disconnection_events.append(event)
        self._logger_fn(f"Disconnection Event: {reason} ({details}) [Uptime: {event['uptime_seconds']}s]")

    def record_reconnection(self, attempt: int, duration_seconds: float, success: bool, restored_context: bool):
        event = {
            "timestamp": time.time(),
            "attempt": attempt,
            "duration_seconds": round(duration_seconds, 2),
            "success": success,
            "restored_context": restored_context,
        }
        status = "SUCCESS" if success else "FAILED"
        self._logger_fn(
            f"Reconnection {status} (Attempt {attempt}): took {event['duration_seconds']}s "
            f"(Context Restored: {restored_context})"
        )

    def latest_timing(self) -> dict:
        """Latest completed local timing; no audio or transcripts leave this tracker."""
        latest = self._history[-1:]  # a single safe slice if a turn just completed on another thread
        return latest[0].summary() if latest else {}

    def get_average_latencies(self) -> dict:
        if not self._history:
            return {}
        e2a_list = [t.endpoint_to_first_audio_ms for t in self._history if t.endpoint_to_first_audio_ms is not None]
        e2p_list = [t.endpoint_to_playback_ms for t in self._history if t.endpoint_to_playback_ms is not None]
        rec_list = [t.recognition_latency_ms for t in self._history if t.recognition_latency_ms is not None]

        return {
            "total_turns": len(self._history),
            "avg_endpoint_to_first_audio_ms": round(sum(e2a_list) / len(e2a_list), 1) if e2a_list else None,
            "avg_endpoint_to_playback_ms": round(sum(e2p_list) / len(e2p_list), 1) if e2p_list else None,
            "avg_recognition_latency_ms": round(sum(rec_list) / len(rec_list), 1) if rec_list else None,
            "total_disconnections": len(self._disconnection_events),
        }

