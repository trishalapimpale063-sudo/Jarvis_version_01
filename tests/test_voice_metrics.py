"""Latency must describe the current utterance, not an earlier unacknowledged noise trigger."""
from core.voice_metrics import VoiceMetricsTracker


def test_new_utterance_drops_stale_endpoint(monkeypatch):
    now = [10.0]
    monkeypatch.setattr("core.voice_metrics.time.monotonic", lambda: now[0])
    tracker = VoiceMetricsTracker(logger_fn=lambda _: None)
    tracker.mark_speech_start()
    now[0] = 11.0
    tracker.mark_speech_endpoint()
    now[0] = 100.0
    tracker.mark_speech_start()
    now[0] = 102.0
    tracker.mark_speech_endpoint()
    now[0] = 102.2
    tracker.mark_first_audio_chunk(100)
    turn = tracker.get_current_turn()
    assert turn.speech_to_endpoint_ms == 2000.0
    assert turn.endpoint_to_first_audio_ms == 200.0


def test_speech_start_does_not_erase_an_active_response(monkeypatch):
    now = [10.0]
    monkeypatch.setattr("core.voice_metrics.time.monotonic", lambda: now[0])
    tracker = VoiceMetricsTracker(logger_fn=lambda _: None)
    tracker.mark_speech_start()
    now[0] = 11.0
    tracker.mark_speech_endpoint()
    tracker.mark_model_first_content()
    turn = tracker.get_current_turn()
    tracker.mark_speech_start()
    assert tracker.get_current_turn() is turn
    assert turn.t_speech_endpoint == 11.0
