"""Voice pipeline turn-detection and diagnostic-stage tests.

These tests verify the regression that discarded client VAD end markers
instead of sending Gemini Live audio_stream_end, which left the model
waiting indefinitely after the user finished speaking.
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from google.genai import types

from main import JarvisLive, SEND_SAMPLE_RATE, CHANNELS, CHUNK_SIZE


class DummyUI:
    def __init__(self):
        self.state = "INIT"
        self.muted = False
        self.logs = []
        self.transcripts = []
        self.audio_levels = []
        self.on_text_command = None
        self.on_remote_clicked = None
        self.on_interrupt = None
        self.on_voice_change = None
        self.on_audio_device_change = None
        self.current_file = None

    def set_state(self, state):
        self.state = state

    def write_log(self, text):
        self.logs.append(text)

    def set_transcript(self, text):
        self.transcripts.append(text)

    def set_audio_level(self, level):
        self.audio_levels.append(level)


class FakeSession:
    def __init__(self, events):
        self._events = events
        self.send_realtime_input = AsyncMock()
        self.send_tool_response = AsyncMock()
        self.send_client_content = AsyncMock()

    async def receive(self):
        # Like the real SDK: each event is delivered once. _receive_audio now
        # re-enters receive() per turn, so a second call must find nothing new.
        events, self._events = self._events, []
        for event in events:
            yield event


def _server_event(
    *,
    data=None,
    input_text=None,
    output_text=None,
    turn_complete=False,
    interrupted=False,
    tool_name=None,
):
    sc = None
    if any(v is not None for v in (input_text, output_text)) or turn_complete or interrupted:
        sc = SimpleNamespace(
            interrupted=interrupted,
            waiting_for_input=False,
            output_transcription=SimpleNamespace(text=output_text) if output_text else None,
            input_transcription=SimpleNamespace(text=input_text) if input_text else None,
            turn_complete=turn_complete,
        )
    tool_call = None
    if tool_name:
        tool_call = SimpleNamespace(
            function_calls=[SimpleNamespace(id="fc1", name=tool_name, args={})]
        )
    return SimpleNamespace(
        data=data,
        server_content=sc,
        tool_call=tool_call,
        go_away=None,
        session_resumption_update=None,
        setup_complete=None,
        voice_activity=None,
        voice_activity_detection_signal=None,
    )


class TestVoicePipelineTurnDetection(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ui = DummyUI()
        self.jarvis = JarvisLive(self.ui)
        self.jarvis._loop = asyncio.get_running_loop()
        self.jarvis._greeting_in_progress = False
        self.jarvis._awake = True

    async def test_spoken_mute_closes_turn_and_discards_late_transcription(self):
        for separate_final in (True, False):
            with self.subTest(separate_final=separate_final):
                self.ui.muted = False
                self.jarvis._session_closed.clear()
                mute = _server_event(input_text="Mute.", turn_complete=not separate_final)
                mute.server_content.input_transcription.finished = separate_final
                session = FakeSession([mute, _server_event(input_text="private words", turn_complete=True)])
                self.jarvis.session = session
                await self.jarvis._receive_audio(session)
                self.assertTrue(self.ui.muted)
                self.assertTrue(self.jarvis._turn_done_event.is_set())
                self.assertNotIn("private words", self.ui.transcripts)

    async def test_partial_mute_in_a_speaker_command_leaves_microphone_active(self):
        session = FakeSession([_server_event(input_text="Mute"), _server_event(input_text="the speakers", turn_complete=True)])
        self.jarvis.session = session
        await self.jarvis._receive_audio(session)
        self.assertFalse(self.ui.muted)

    async def test_muting_drops_audio_already_waiting_to_send(self):
        session = AsyncMock()
        self.jarvis.session = session
        self.jarvis.out_queue.put_nowait({"data": b"old audio"})
        self.ui.muted = True
        self.jarvis._on_mute_changed(True)
        self.jarvis.out_queue.put_nowait({"data": b"muted audio"})
        sender = asyncio.create_task(self.jarvis._send_realtime(session))
        await asyncio.sleep(0.05)
        self.ui.muted = False
        self.jarvis._on_mute_changed(False)
        self.jarvis.out_queue.put_nowait({"data": b"new audio"})
        await asyncio.sleep(0.05)
        self.jarvis._session_closed.set()
        await asyncio.wait_for(sender, timeout=1)
        self.assertEqual([c.kwargs["audio"].data for c in session.send_realtime_input.await_args_list], [b"new audio"])

    def test_01_turn_done_event_is_live(self):
        self.assertIsInstance(self.jarvis._turn_done_event, asyncio.Event)

    def test_02_build_config_keeps_automatic_vad(self):
        with patch("main.get_voice", return_value="Puck"), \
             patch("main.load_memory", return_value={}), \
             patch("main.format_memory_for_prompt", return_value=""), \
             patch("main._load_system_prompt", return_value="You are JARVIS."):
            cfg = self.jarvis._build_config()
        ric = cfg.realtime_input_config
        self.assertIsNotNone(ric)
        aad = ric.automatic_activity_detection
        self.assertFalse(bool(aad.disabled))
        self.assertEqual(aad.silence_duration_ms, 640)
        self.assertEqual(SEND_SAMPLE_RATE, 16000)
        self.assertEqual(CHANNELS, 1)
        self.assertEqual(CHUNK_SIZE, 512)

    async def test_03_vad_end_sends_audio_stream_end(self):
        session = AsyncMock()
        self.jarvis.session = session
        await self.jarvis.out_queue.put({"type": "vad_end"})

        send_task = asyncio.create_task(self.jarvis._send_realtime(session))
        await asyncio.sleep(0.15)
        self.jarvis._session_closed.set()
        await asyncio.wait_for(send_task, timeout=1.0)

        session.send_realtime_input.assert_called()
        kwargs_list = [c.kwargs for c in session.send_realtime_input.call_args_list]
        self.assertTrue(
            any(k.get("audio_stream_end") is True for k in kwargs_list),
            f"audio_stream_end was not sent; calls={kwargs_list}",
        )

    async def test_04_pcm_chunk_sent_with_16k_mime(self):
        session = AsyncMock()
        self.jarvis.session = session
        pcm = b"\x10\x00" * 512
        await self.jarvis.out_queue.put({"data": pcm, "mime_type": "audio/pcm;rate=16000"})

        send_task = asyncio.create_task(self.jarvis._send_realtime(session))
        await asyncio.sleep(0.15)
        self.jarvis._session_closed.set()
        await asyncio.wait_for(send_task, timeout=1.0)

        session.send_realtime_input.assert_called()
        blob = session.send_realtime_input.call_args.kwargs["audio"]
        self.assertEqual(blob.mime_type, "audio/pcm;rate=16000")
        self.assertEqual(blob.data, pcm)

    async def test_05_greeting_still_gates_audio(self):
        session = AsyncMock()
        self.jarvis.session = session
        self.jarvis._greeting_in_progress = True
        await self.jarvis.out_queue.put({"data": b"\xff\x7f" * 64, "mime_type": "audio/pcm;rate=16000"})

        send_task = asyncio.create_task(self.jarvis._send_realtime(session))
        await asyncio.sleep(0.12)
        self.jarvis._session_closed.set()
        await asyncio.wait_for(send_task, timeout=1.0)

        session.send_realtime_input.assert_not_called()

    async def test_06_receive_clears_stuck_interrupt_on_transcription(self):
        self.jarvis._interrupted = True
        events = [
            _server_event(input_text="What is artificial intelligence?"),
            _server_event(output_text="AI is the field of building machines that learn."),
            _server_event(data=b"\x01\x00" * 1200),
            _server_event(turn_complete=True),
        ]
        session = FakeSession(events)
        self.jarvis.session = session

        recv_task = asyncio.create_task(self.jarvis._receive_audio(session))
        await asyncio.wait_for(recv_task, timeout=2.0)

        self.assertFalse(self.jarvis._interrupted)
        self.assertTrue(self.ui.transcripts)
        self.assertTrue(any("You:" in line for line in self.ui.logs))
        self.assertTrue(any("JARVIS:" in line or "AI is the field" in line for line in self.ui.logs))
        self.assertFalse(self.jarvis.audio_in_queue.empty())

    async def test_07_tool_call_dispatch_open_app_protocol(self):
        events = [
            _server_event(tool_name="system_status"),
        ]
        class _LiveSession(FakeSession):
            """Stays 'connected' until the background tool result is delivered, like a real socket."""
            def __init__(self, evs):
                super().__init__(evs)
                self.delivered = asyncio.Event()

                async def _deliver(*a, **k):
                    self.delivered.set()
                self.send_tool_response = AsyncMock(side_effect=_deliver)

            async def receive(self):
                async for ev in super().receive():
                    yield ev
                try:
                    await asyncio.wait_for(self.delivered.wait(), timeout=1.5)
                except asyncio.TimeoutError:
                    pass

        session = _LiveSession(events)
        self.jarvis.session = session

        fake_fr = types.FunctionResponse(id="fc1", name="system_status", response={"result": "ok"})
        with patch.object(self.jarvis, "_execute_tool", new=AsyncMock(return_value=fake_fr)) as exec_tool:
            recv_task = asyncio.create_task(self.jarvis._receive_audio(session))
            await asyncio.wait_for(recv_task, timeout=2.0)
            # Tools now run in the background (they no longer block the websocket reader), so wait for them.
            if self.jarvis._tool_tasks:
                await asyncio.wait_for(asyncio.gather(*list(self.jarvis._tool_tasks)), timeout=2.0)
            exec_tool.assert_awaited()
            session.send_tool_response.assert_awaited()

    async def test_08_consecutive_send_loops_stay_alive(self):
        session = AsyncMock()
        self.jarvis.session = session
        for i in range(3):
            await self.jarvis.out_queue.put({"data": bytes([i]) * 32, "mime_type": "audio/pcm;rate=16000"})
            await self.jarvis.out_queue.put({"type": "vad_end"})

        send_task = asyncio.create_task(self.jarvis._send_realtime(session))
        await asyncio.sleep(0.25)
        self.jarvis._session_closed.set()
        await asyncio.wait_for(send_task, timeout=1.0)

        audio_calls = [
            c for c in session.send_realtime_input.call_args_list if c.kwargs.get("audio") is not None
        ]
        end_calls = [
            c for c in session.send_realtime_input.call_args_list if c.kwargs.get("audio_stream_end") is True
        ]
        self.assertEqual(len(audio_calls), 3)
        self.assertEqual(len(end_calls), 3)

    def test_09_pipeline_stage_logger_format(self):
        captured = []
        with patch("builtins.print", side_effect=lambda *a, **k: captured.append(" ".join(str(x) for x in a))):
            self.jarvis._pipeline_stage("01", "MICROPHONE_STREAM_ACTIVE", "rate=16000")
            self.jarvis._pipeline_stage("05", "GEMINI_AUDIO_SENT", "audio_stream_end=True")
        joined = "\n".join(captured)
        self.assertIn("[01] MICROPHONE_STREAM_ACTIVE", joined)
        self.assertIn("[05] GEMINI_AUDIO_SENT", joined)


if __name__ == "__main__":
    unittest.main()
