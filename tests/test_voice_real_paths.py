"""The microphone loop itself, driven with a stand-in for the sound card.

tests/test_microphone_stability.py has two tests that print "VERIFIED" without calling the code they name. These run the
real loop from main.py (unchanged) with a fake input stream, capture the real callback it registers, and feed it frames.
No sound device is opened here; the live hardware check is recorded in reports/TEST_RESULTS.md."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import numpy as np

import main
from main import CHUNK_SIZE, JarvisLive


class DummyUI:
    def __init__(self):
        self.muted, self.logs, self.levels = False, [], []
        self.on_text_command = self.on_remote_clicked = self.on_interrupt = self.on_voice_change = self.on_audio_device_change = None
        self.current_file = None

    def set_state(self, state):
        pass

    def write_log(self, text):
        self.logs.append(text)

    def set_audio_level(self, level):
        self.levels.append(level)


class FakeStream:
    made: list = []
    fail_devices: set = set()

    def __init__(self, **kw):
        if kw.get("device") in FakeStream.fail_devices:
            raise OSError(f"device {kw.get('device')!r} unavailable")
        self.kw, self.active, self.device, self.closed = kw, False, kw.get("device"), False
        FakeStream.made.append(self)

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    def close(self):
        self.closed = True


class TestMicrophoneLoopForReal(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        FakeStream.made, FakeStream.fail_devices = [], set()
        self.ui = DummyUI()
        self.jarvis = JarvisLive(self.ui)
        self.jarvis._loop = asyncio.get_running_loop()
        self.task = None

    async def asyncTearDown(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except BaseException:
                pass

    async def start_loop(self, devices=None):
        patches = [patch.object(main.sd, "InputStream", FakeStream), patch.object(main, "get_input_device", return_value=""),
                   patch.object(main.audio_devices, "resolve", return_value=None)]
        if devices is not None:
            patches.append(patch.object(main.sd, "query_devices", return_value=devices))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.task = asyncio.create_task(self.jarvis._run_mic_pipeline())
        for _ in range(100):
            if FakeStream.made and FakeStream.made[-1].active:
                return FakeStream.made[-1]
            await asyncio.sleep(0.02)
        self.fail("the microphone loop never opened a stream")

    async def test_real_callback_counts_frames_and_marks_the_stream_alive(self):
        stream = await self.start_loop()
        cb = stream.kw["callback"]
        self.assertEqual((stream.kw["samplerate"], stream.kw["blocksize"], stream.kw["dtype"]), (16000, CHUNK_SIZE, "int16"))
        before = self.jarvis._last_mic_frame_time
        await asyncio.sleep(0.02)
        cb(np.full((CHUNK_SIZE, 1), 900, dtype=np.int16), CHUNK_SIZE, None, None)
        cb(np.zeros((CHUNK_SIZE, 1), dtype=np.int16), CHUNK_SIZE, None, None)
        self.assertEqual(self.jarvis._pipe_cb_count, 2)
        self.assertGreater(self.jarvis._last_mic_frame_time, before)
        self.assertEqual(self.jarvis._pipe_cb_errors, 0)

    async def test_real_callback_swallows_a_broken_frame_and_keeps_working(self):
        stream = await self.start_loop()
        cb = stream.kw["callback"]
        cb(None, CHUNK_SIZE, None, None)                               # what a failing driver can hand over
        cb("not audio", CHUNK_SIZE, None, None)
        self.assertEqual(self.jarvis._pipe_cb_errors, 2)               # counted, not raised into PortAudio
        cb(np.full((CHUNK_SIZE, 1), 500, dtype=np.int16), CHUNK_SIZE, None, None)
        self.assertEqual(self.jarvis._pipe_cb_errors, 2)
        self.assertFalse(self.task.done())                             # the loop is still running

    async def test_falls_back_to_another_microphone_when_the_default_cannot_open(self):
        FakeStream.fail_devices = {None}
        stream = await self.start_loop(devices=[{"name": "Speakers", "max_input_channels": 0}, {"name": "USB Mic", "max_input_channels": 1}])
        self.assertEqual(stream.kw["device"], 1)
        self.assertTrue(any("fallback microphone: USB Mic" in ln for ln in self.ui.logs))

    async def test_device_change_reopens_the_stream_once(self):
        first = await self.start_loop()
        self.jarvis._mic_restart_event.set()
        for _ in range(150):
            if len(FakeStream.made) >= 2 and FakeStream.made[-1].active:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(len(FakeStream.made), 2)
        self.assertTrue(first.closed)
        await asyncio.sleep(0.7)
        self.assertEqual(len(FakeStream.made), 2)                      # no reopen loop


class FakeMeter:
    """Stands in for core/output_meter.py: what the PC itself is playing, 0..1."""

    def __init__(self, value=0.0):
        self.value = value

    def level(self):
        return self.value


_rng = np.random.default_rng(9)


def _band(lo, hi, level, frames):
    n = frames * CHUNK_SIZE
    spec = np.fft.rfft(_rng.normal(0, 1, n))
    f = np.fft.rfftfreq(n, 1 / 16000)
    spec[(f < lo) | (f > hi)] = 0
    x = np.fft.irfft(spec, n=n)
    x *= level / np.sqrt(np.mean(x * x))
    return [np.clip(x[i * CHUNK_SIZE:(i + 1) * CHUNK_SIZE], -32768, 32767).astype(np.int16).reshape(-1, 1) for i in range(frames)]


def far(level, frames):
    """Sound from across the room, as measured on 13 Nov 2026: voice band, nothing above 1 kHz."""
    return _band(250, 900, level, frames)


def near(level, frames):
    """A voice at the microphone."""
    return [np.clip(a.astype(np.int32) + b, -32768, 32767).astype(np.int16)
            for a, b in zip(_band(250, 900, level * 0.8, frames), _band(1000, 5000, level * 0.6, frames))]


class TestRoomNoiseIsNotTheUser(TestMicrophoneLoopForReal):
    """The fault of 13 Nov 2026, through the real callback: the room was streamed as speech and interrupted tasks."""

    async def go_live(self, connected=True, playing=0.0):
        j = self.jarvis
        j._out_meter = FakeMeter(playing)
        j._greeting_in_progress = False
        j._wake_enabled = False
        j._phone_active = False
        if connected:
            j.session = object()
            j._session_closed.clear()
        stream = await self.start_loop()
        return stream.kw["callback"]

    async def feed(self, cb, frames):
        for fr in frames:
            cb(fr, CHUNK_SIZE, None, None)
        await asyncio.sleep(0.05)                                      # let the loop run what the callback scheduled

    def drain(self):
        items = []
        while not self.jarvis.out_queue.empty():
            items.append(self.jarvis.out_queue.get_nowait())
        return items

    async def test_loud_room_is_not_streamed_but_a_near_voice_is_and_the_turn_is_closed(self):
        cb = await self.go_live()
        await self.feed(cb, far(1200, 120))                            # 4 s: the room is learned
        self.drain()
        await self.feed(cb, far(1200, 60) + far(2400, 30) + far(1200, 30))
        self.assertEqual(self.drain(), [])                             # the old loop streamed all 120 of these
        self.assertFalse(self.jarvis._user_speaking)
        speech = [np.clip(a.astype(np.int32) + b, -32768, 32767).astype(np.int16) for a, b in zip(near(6000, 40), far(1200, 40))]
        await self.feed(cb, speech)
        sent = self.drain()
        self.assertTrue(self.jarvis._user_speaking)
        self.assertGreaterEqual(len(sent), 40)                         # the sentence plus the half second held back before it
        self.assertTrue(all("data" in m for m in sent))
        await self.feed(cb, far(1200, 40))
        after = self.drain()
        self.assertEqual([m.get("type") for m in after if "type" in m], ["vad_end"])      # end of speech after 0.8 s
        self.assertFalse(self.jarvis._user_speaking)
        self.assertEqual(self.jarvis._pipe_cb_errors, 0)

    async def test_nothing_is_queued_while_the_connection_is_down(self):
        cb = await self.go_live(connected=False)
        await self.feed(cb, near(6000, 120))
        self.assertEqual(self.jarvis.out_queue.qsize(), 0)             # was: queue full, thousands of dropped chunks
        self.assertEqual(self.jarvis._pipe_cb_errors, 0)

    async def test_full_queue_keeps_latest_voice_frames(self):
        self.jarvis.out_queue = asyncio.Queue(maxsize=3)
        cb = await self.go_live()
        await self.feed(cb, far(35, 60))
        speech = near(900, 16)
        await self.feed(cb, speech)
        self.assertEqual([m["data"] for m in self.drain()], [s.tobytes() for s in speech[-3:]])

    async def test_silent_lookup_allows_immediate_followup_but_keeps_prior_launch_guard(self):
        cb = await self.go_live()
        await self.feed(cb, far(35, 60))
        self.drain()
        lookup = SimpleNamespace(id="lookup", name="recall_memory", args={"query": "test"})
        with patch.object(main, "search_memory", return_value="No matches"):
            await self.jarvis._execute_tool(lookup)
            speech = near(900, 3)
            await self.feed(cb, speech)
            self.assertTrue(b"".join(m["data"] for m in self.drain()).endswith(
                b"".join(f.tobytes() for f in speech)))
            launch = SimpleNamespace(id="launch", name="open_app")
            with patch.object(self.jarvis, "_execute_tool_inner", new=AsyncMock(return_value=SimpleNamespace(response={}))):
                await self.jarvis._execute_tool(launch)
            deadline = self.jarvis._tool_quiet_until
            await self.jarvis._execute_tool(lookup)
            self.assertEqual(self.jarvis._tool_quiet_until, deadline)
            await self.feed(cb, speech)
            self.assertFalse(self.drain())

    def test_device_picker_skips_input_probes_while_muted(self):
        with patch.object(main.audio_devices, "_input_muted", return_value=True), patch.object(main.sd, "InputStream") as mic:
            self.assertFalse(main.audio_devices._usable(0, "input"))
            self.assertFalse(main.audio_devices._transport_works(0, "input", ("test", "input")))
            mic.assert_not_called()

    async def test_room_noise_does_not_interrupt_a_running_task_but_the_user_can(self):
        cb = await self.go_live()
        await self.feed(cb, far(1700, 150))
        self.drain()                                                   # the first second, before the room is known
        self.jarvis._tool_busy = 1
        with patch.object(self.jarvis, "interrupt") as stop:
            await self.feed(cb, far(1700, 30) + far(3600, 60))         # what "interrupted" JARVIS 43 times that morning
            stop.assert_not_called()
            await self.feed(cb, near(15000, 16))
            stop.assert_called_with("voice_barge_in")
        self.assertEqual(self.drain(), [])                             # nothing is streamed while a task runs
        self.assertEqual(self.jarvis._pipe_cb_errors, 0)

    async def test_music_the_pc_itself_plays_is_not_taken_for_the_user(self):
        cb = await self.go_live(playing=0.0)
        await self.feed(cb, far(40, 60))
        self.jarvis._out_meter.value = 0.5                             # a play task has started a song
        self.jarvis._tool_busy = 1
        music = near(4000, 150)
        with patch.object(self.jarvis, "interrupt") as stop:
            await self.feed(cb, music[:70])
            self.jarvis._tool_busy = 0
            self.jarvis._tool_quiet_until = 0.0
            self.drain()
            await self.feed(cb, music[70:])
            stop.assert_not_called()                                   # was about 30 times in 25 seconds
        self.assertEqual(self.drain(), [])
        self.assertFalse(self.jarvis._user_speaking)

    async def test_quiet_room_holds_noise_preserves_onset_and_stops_after_endpoint(self):
        cb = await self.go_live()
        await self.feed(cb, far(35, 100))
        self.assertEqual(self.drain(), [])
        speech = near(900, 10)
        await self.feed(cb, speech)
        sent = self.drain()
        payload = b"".join(m["data"] for m in sent)
        # The onset is detected on frame three, but frames one and two must arrive too, in order and once.
        self.assertTrue(payload.endswith(b"".join(fr.tobytes() for fr in speech)))
        self.assertEqual(sum(payload.count(fr.tobytes()) for fr in speech), len(speech))
        self.assertTrue(self.jarvis._user_speaking)
        await self.feed(cb, far(35, main._voice_gate.END_FRAMES))
        ended = self.drain()
        self.assertEqual(ended[-1], {"type": "vad_end"})
        self.assertEqual(sum("data" in m for m in ended), main._voice_gate.END_FRAMES)
        await self.feed(cb, far(35, 100))
        self.assertEqual(self.drain(), [])
        # The next sentence is heard immediately; it does not wait for a server response.
        await self.feed(cb, near(900, 3))
        self.assertTrue(self.jarvis._user_speaking)
        self.assertTrue(self.drain())
        self.assertEqual(self.jarvis._pipe_cb_errors, 0)

    async def test_mute_discards_preroll_before_listening_resumes(self):
        cb = await self.go_live()
        await self.feed(cb, far(35, 60))
        self.assertTrue(self.jarvis._preroll)
        self.ui.muted = True
        self.jarvis._on_mute_changed(True)
        self.jarvis._wake_enabled = True
        self.jarvis._awake = False
        with patch.object(self.jarvis, "_wake_detector") as wake:
            count = self.jarvis._pipe_cb_count
            await self.feed(cb, near(900, 10))
            wake.feed.assert_not_called()
            self.assertEqual(self.jarvis._pipe_cb_count, count)
        self.assertTrue(FakeStream.made[0].closed)
        self.assertFalse(self.jarvis._preroll)
        self.assertEqual(self.drain(), [])
        self.jarvis._mic_restart_event.set()  # a device change while muted
        await asyncio.sleep(0.35)
        self.assertEqual(len(FakeStream.made), 1)
        self.jarvis._awake = True
        self.ui.muted = False
        self.jarvis._on_mute_changed(False)
        for _ in range(100):
            if len(FakeStream.made) == 2 and FakeStream.made[1].active:
                break
            await asyncio.sleep(0.01)
        fresh = near(900, 3)
        await self.feed(cb, fresh)  # late callback from the closed stream
        self.assertEqual(self.drain(), [])
        await self.feed(FakeStream.made[1].kw["callback"], fresh)
        self.assertEqual(b"".join(m["data"] for m in self.drain()),
                         b"".join(fr.tobytes() for fr in fresh))

    async def test_first_command_after_wake_uses_the_room_learned_while_asleep(self):
        cb = await self.go_live()
        self.jarvis._wake_enabled = True
        self.jarvis._awake = False
        self.jarvis._wake_detector = None
        await self.feed(cb, far(35, 60))
        self.assertTrue(self.jarvis._gate.ready)
        self.assertEqual(self.drain(), [])
        self.jarvis._awake = True
        speech = near(900, 3)
        await self.feed(cb, speech)
        self.assertTrue(self.jarvis._user_speaking)
        self.assertEqual(b"".join(m["data"] for m in self.drain()),
                         b"".join(fr.tobytes() for fr in speech))


if __name__ == "__main__":
    unittest.main()
