"""Tests for the upgrade: multi-provider brain, first-launch keys, app launcher index, whole-PC file finder,
verified media playback, real screen reading, emotions, and the connection-stability fixes.
Everything runs offline with fakes — no API keys, no audio, no Windows needed."""
import asyncio
import json
import os
import pathlib
import sys
import tempfile
import time
import types as pytypes
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("JARVIS_DISABLE_INDEXING", "1")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from memory import config_manager as cm
from core import llm_router as R
from core import emotion, command_router, brain as B, app_index as A, file_index as F, vision, ui_agent
from core.tool_bus import ToolBus, to_openai_tools


class TmpConfig(unittest.TestCase):
    """Base: point the config at a throw-away folder so tests never touch the real keys."""
    def setUp(self):
        self._tmp = pathlib.Path(tempfile.mkdtemp())
        self._p = [patch.object(cm, "CONFIG_DIR", self._tmp), patch.object(cm, "CONFIG_FILE", self._tmp / "api_keys.json")]
        for p in self._p:
            p.start()
        R.reset_health(); R._cache_mem.clear()

    def tearDown(self):
        for p in self._p:
            p.stop()


class TestConfigKeys(TmpConfig):
    def test_keys_merge_and_never_wipe(self):
        cm.save_provider_keys(gemini="AIzaTESTKEY1234567890", deepseek="sk-deep-1234567890")
        cm.save_provider_keys(openai="sk-open-1234567890")
        cm.save_provider_keys(gemini="", deepseek=None)                 # blank = keep
        keys = cm.get_all_api_keys()
        self.assertTrue(all(keys[p] for p in ("gemini", "deepseek", "openai")))   # the three saved keys survive a blank save
        self.assertEqual(keys.get("anthropic", ""), "")                          # the optional Claude key (16 Nov) was never set
        cm.save_voice("Kore")
        self.assertEqual(cm.get_voice(), "Kore")                         # other settings survive
        self.assertTrue(cm.get_api_key("gemini").startswith("AIza"))

    def test_setup_flag_is_one_time(self):
        self.assertFalse(cm.keys_setup_done())
        cm.mark_keys_setup_done()
        self.assertTrue(cm.keys_setup_done())

    def test_placeholders_are_not_keys(self):
        self.assertEqual(cm.clean_key("PASTE_YOUR_KEY_HERE"), "")
        self.assertEqual(cm.clean_key('  "abc123"  '), "abc123")
        self.assertEqual(cm.mask_key("AIzaSyD1234567890xyz"), "AIza…xyz")


class TestLLMRouter(TmpConfig):
    def test_openai_models_ranked_and_junk_skipped(self):
        names = ["gpt-4o", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-4o-mini", "gpt-4o-audio-preview",
                 "gpt-4o-2024-08-06", "text-embedding-3-large", "gpt-image-1", "o3", "gpt-5.6-codex"]
        with patch.object(R, "list_models", return_value=names):
            smart, fast = R.pick_models("openai", "smart"), R.pick_models("openai", "fast")
        self.assertEqual(smart[0], "gpt-5.6-sol")
        self.assertEqual(fast[0], "gpt-5.6-terra")
        for bad in ("gpt-4o-audio-preview", "gpt-image-1", "text-embedding-3-large", "gpt-4o-2024-08-06", "gpt-5.6-codex"):
            self.assertNotIn(bad, smart + fast)

    def test_deepseek_uses_current_names_and_falls_back_to_legacy(self):
        with patch.object(R, "list_models", return_value=["deepseek-v4-flash", "deepseek-v4-pro"]):
            self.assertEqual(R.pick_models("deepseek", "smart")[0], "deepseek-v4-pro")
            self.assertEqual(R.pick_models("deepseek", "fast")[0], "deepseek-v4-flash")
        with patch.object(R, "list_models", return_value=["deepseek-chat", "deepseek-reasoner"]):
            self.assertEqual(R.pick_models("deepseek", "fast")[0], "deepseek-chat")
        with patch.object(R, "list_models", return_value=[]):                       # provider unreachable
            self.assertEqual(R.pick_models("deepseek", "smart")[0], "deepseek-v4-pro")

    def test_gemini_ranking_ignores_live_image_models(self):
        names = ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-pro-preview", "gemini-3.1-flash-live-preview",
                 "gemini-3.6-flash-image", "gemini-2.5-flash-preview-tts"]
        with patch.object(R, "list_models", return_value=names):
            self.assertEqual(R.pick_models("gemini", "fast")[0], "gemini-3.5-flash-lite")     # proven models before the newest
            self.assertIn("gemini-3.6-flash", R.pick_models("gemini", "fast"))
            self.assertNotIn("gemini-3.1-flash-live-preview", R.pick_models("gemini", "smart"))

    def test_self_healing_drops_unsupported_parameter(self):
        cm.save_provider_keys(openai="sk-open-1234567890")
        bodies = []

        def fake_post(url, headers=None, json=None, stream=False, timeout=None):
            bodies.append(dict(json))
            if "reasoning_effort" in json:
                return SimpleNamespace(status_code=400, close=lambda: None,
                                       json=lambda: {"error": {"message": "Unsupported parameter: 'reasoning_effort' is not supported with this model."}}, text="")
            return SimpleNamespace(status_code=200, close=lambda: None,
                                   json=lambda: {"choices": [{"message": {"content": "hello"}}]})
        with patch.object(R.requests, "post", side_effect=fake_post):
            res = R._chat_openai_compat("openai", "gpt-x", [{"role": "user", "content": "hi"}], None, None, "fast", False, None, 30)
        self.assertEqual(res.text, "hello")
        self.assertEqual(len(bodies), 2)
        self.assertIn("reasoning_effort", bodies[0]); self.assertNotIn("reasoning_effort", bodies[1])

    def test_stream_parser_joins_text_and_split_tool_call(self):
        lines = [b'data: {"choices":[{"delta":{"content":"Hel"}}]}', b'data: {"choices":[{"delta":{"content":"lo"}}]}',
                 b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"open_app","arguments":"{\\"app_na"}}]}}]}',
                 b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"me\\": \\"youtube\\"}"}}]}}]}', b"", b"data: [DONE]"]
        got = []
        res = R._consume_stream(SimpleNamespace(iter_lines=lambda decode_unicode=False: iter(lines)), got.append, None)
        self.assertEqual(res.text, "Hello"); self.assertEqual("".join(got), "Hello")
        self.assertEqual(res.tool_calls, [{"id": "c1", "name": "open_app", "args": {"app_name": "youtube"}}])

    def test_failover_moves_on_after_auth_error_and_remembers_it(self):
        cm.save_provider_keys(deepseek="sk-deep-1234567890", openai="sk-open-1234567890")
        calls = []

        def fake_call(prov, model, *a, **k):          # OpenAI is tried first (the default since 12 Nov 2026)
            calls.append(prov)
            if prov == "openai":
                raise R.LLMError("401 bad key", "auth", 401, "openai")
            return R.LLMResult(text=f"from {prov}", provider=prov, model=model)
        with patch.object(R, "_call", side_effect=fake_call), patch.object(R, "list_models", return_value=[]):
            res = R.chat([{"role": "user", "content": "hi"}])
            self.assertEqual(calls[0], "openai")
            self.assertNotEqual(res.provider, "openai")
            self.assertNotIn("openai", R.available())                   # rejected key is parked…
            cm.save_provider_keys(openai="sk-open-NEWKEY123456")
            self.assertIn("openai", R.available())                      # …until the user enters a different one

    def test_vision_never_goes_to_deepseek_and_no_keys_is_clear(self):
        cm.save_provider_keys(gemini="AIzaTESTKEY1234567890", deepseek="sk-deep-1234567890")
        self.assertEqual(R.provider_order(need_vision=True), ["gemini"])
        cm.save_provider_keys(clear=("gemini", "deepseek"))
        with patch.dict("os.environ", {"GEMINI_API_KEY": "", "DEEPSEEK_API_KEY": "", "OPENAI_API_KEY": ""}), self.assertRaises(R.NoProviderError):
            R.chat([{"role": "user", "content": "hi"}])


class TestToolBus(unittest.TestCase):
    def test_gemini_schema_becomes_standard_json_schema(self):
        decls = [{"name": "t", "description": "d", "parameters": {"type": "OBJECT", "properties": {
            "a": {"type": "STRING"}, "n": {"type": "INTEGER"}, "l": {"type": "ARRAY", "items": {"type": "OBJECT"}}}, "required": ["a"]}}]
        f = to_openai_tools(decls)[0]["function"]
        self.assertEqual(f["parameters"]["type"], "object")
        self.assertEqual(f["parameters"]["properties"]["n"]["type"], "integer")
        self.assertEqual(f["parameters"]["properties"]["l"]["items"], {"type": "object", "properties": {}})

    def test_run_prefers_inline_then_registry_and_survives_crashes(self):
        bus = ToolBus()
        bus.inline_decls = [{"name": "inl", "description": "", "parameters": {}}]
        bus.inline_handler = lambda n, a: "inline-ok" if n == "inl" else None
        reg = SimpleNamespace(has=lambda n: n in ("boom", "fine"), run=lambda n, a, c: (_ for _ in ()).throw(RuntimeError("x")) if n == "boom" else "fine-ok",
                              get_tool_declarations=lambda: [])
        bus.action_registry = reg
        self.assertEqual(bus.run("inl"), "inline-ok"); self.assertEqual(bus.run("fine"), "fine-ok")
        self.assertIn("failed", bus.run("boom")); self.assertIn("Unknown", bus.run("nope"))


class TestCommandRouter(unittest.TestCase):
    CASES = {
        "open youtube": ("open_app", {"app_name": "youtube"}),
        "Jarvis, launch VS Code": ("open_app", {"app_name": "VS Code"}),
        "open file explorer": ("open_app", {"app_name": "file explorer"}),
        "play Believer on spotify on chrome": ("play_media", {"query": "Believer", "platform": "spotify", "where": "chrome"}),
        "Play shape of you song on Spotify": ("play_media", {"query": "shape of you", "platform": "spotify"}),
        "play Kesariya on youtube": ("play_media", {"query": "Kesariya", "platform": "youtube"}),
        "open spotify and play blinding lights": ("play_media", {"query": "blinding lights", "platform": "spotify"}),
        "open youtube and play despacito": ("play_media", {"query": "despacito", "platform": "youtube"}),
        "next song": ("play_media", {"action": "next"}),
        "find the pdf named resume final": ("search_files", {"query": "resume final", "file_type": "pdf"}),
        "find folder projects": ("search_files", {"query": "projects", "kind": "folder"}),
    }
    NOT_ROUTED = ["find the best pizza near me", "open downloads folder",
                  "what is the capital of france", "search for flights to delhi", "explain recursion"]

    def test_basic_commands_route_to_the_right_tool(self):
        for text, (tool, args) in self.CASES.items():
            with self.subTest(text):
                self.assertEqual(command_router.route(text), (tool, args))

    def test_everything_else_goes_to_the_brain(self):
        for text in self.NOT_ROUTED:
            with self.subTest(text):
                self.assertIsNone(command_router.route(text))


class TestBrain(TmpConfig):
    def _brain(self):
        events = []
        ui = SimpleNamespace(ui_event=events.append, set_emotion=lambda n, l: events.append({"emo": n}))
        bus = ToolBus()
        bus.inline_decls = [{"name": "open_app", "description": "o", "parameters": {"type": "OBJECT", "properties": {"app_name": {"type": "STRING"}}}}]
        calls = []
        bus.inline_handler = lambda n, a: (calls.append((n, a)) or "Opened it.")
        spoken = []
        return B.Brain(bus=bus, ui=ui, speak_cb=spoken.append), events, calls, spoken

    def test_fast_path_never_calls_the_model(self):
        brain, events, calls, spoken = self._brain()
        with patch.object(R, "chat", side_effect=AssertionError("LLM must not run")):
            out = brain.handle("open youtube")
        self.assertEqual(out, "Opened it."); self.assertEqual(calls, [("open_app", {"app_name": "youtube"})])

    def test_typed_mood_reaches_the_model_and_the_finished_reply(self):
        brain, events, _, _ = self._brain()
        state = emotion.EmotionState()
        with patch.object(emotion, "STATE", state), patch.object(R, "chat", return_value=R.LLMResult(text="Sure thing.")) as chat:
            brain.handle("I'm overwhelmed. How should I organize my week?", speak=False)
        self.assertEqual(state.user_mood, "stressed")
        self.assertIn(emotion.delivery_hint("stressed"), chat.call_args.args[0][0]["content"])
        self.assertEqual([e["mood"] for e in events if e.get("type") == "end"], ["calm"])

    def test_tool_loop_streams_answer_and_hides_spoken_line(self):
        brain, events, calls, spoken = self._brain()
        seq = iter(["tool", "final"])

        def fake(messages, **kw):
            if next(seq) == "tool":
                return R.LLMResult(tool_calls=[{"id": "c1", "name": "open_app", "args": {"app_name": "spotify"}}])
            for piece in ["Spotify is open.\n\n**Answer:** done ", "🎵\nSPO", "KEN: Spotify is open, sir."]:
                kw["stream_cb"](piece)
            return R.LLMResult(text="x", provider="deepseek", model="m")
        with patch.object(R, "chat", side_effect=fake):
            out = brain.handle("please launch spotify and tell me when it is ready")
        self.assertEqual(calls, [("open_app", {"app_name": "spotify"})])
        self.assertEqual(out, "Spotify is open.\n\n**Answer:** done 🎵")
        self.assertNotIn("SPOKEN", "".join(e.get("text", "") for e in events if e.get("type") == "chunk"))
        self.assertEqual(spoken, ["Spotify is open, sir."])

    def test_failure_is_reported_honestly_not_crashed(self):
        brain, events, calls, spoken = self._brain()
        with patch.object(R, "chat", side_effect=R.NoProviderError("no key", "auth")):
            out = brain.handle("explain photosynthesis")
        self.assertIn("key", out); self.assertEqual([e for e in events if e.get("type") == "end"][-1]["mode"], "chat")

    def test_make_spoken_strips_markdown_and_code(self):
        t = B.make_spoken("Here:\n```py\nprint(1)\n```\nThe answer is **42**. More follows here and there and everywhere.")
        self.assertNotIn("```", t); self.assertNotIn("**", t); self.assertIn("code is on your screen", t)


class TestEmotion(unittest.TestCase):
    def test_cues_respect_word_boundaries_and_negation(self):
        for phrase in ("I wonder how to reschedule it", "Show the saddle", "I'm not really tired"):
            self.assertEqual(emotion.detect_user_mood(phrase), ("neutral", 0.0))
        self.assertEqual(emotion.detect_user_mood("It doesn’t work")[0], "frustrated")

    def test_reads_the_user_and_picks_a_reaction(self):
        self.assertEqual(emotion.detect_user_mood("I'm so tired today")[0], "tired")
        self.assertEqual(emotion.detect_user_mood("kya yaar bakwas hai")[0], "frustrated")
        self.assertEqual(emotion.detect_user_mood("I passed my exam!!")[0], "excited")
        self.assertEqual(emotion.detect_user_mood("what time is it"), ("neutral", 0.0))
        self.assertEqual(emotion.react_to_user("sad"), "caring"); self.assertEqual(emotion.react_to_user("frustrated"), "calm")
        self.assertEqual(emotion.detect_own_emotion("Sorry, I couldn't find that."), "apologetic")
        self.assertEqual(emotion.choose("sad", "I'm here for you")[0], "caring")


class TestAppIndex(unittest.TestCase):
    ENTRIES = [
        A.AppEntry("YouTube", r"...\Chrome Apps\YouTube.lnk", "lnk", "startmenu", exe="chrome_proxy.exe", pwa=True),
        A.AppEntry("YouTube Music", r"...\YouTube Music.lnk", "lnk", "startmenu", pwa=True),
        A.AppEntry("Spotify", "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify", "uwp", "getstartapps"),
        A.AppEntry("Uninstall Spotify", r"...\Uninstall Spotify.lnk", "lnk", "startmenu"),
        A.AppEntry("Visual Studio Code", r"...\VSCode.lnk", "lnk", "startmenu", exe="code.exe"),
        A.AppEntry("WhatsApp", "5319275A.WhatsAppDesktop!App", "uwp", "getstartapps"),
        A.AppEntry("Google Chrome", r"...\Chrome.lnk", "lnk", "startmenu", exe="chrome.exe"),
    ]

    def best(self, q):
        r = A.rank(q, self.ENTRIES, 3)
        return r[0][1].name if r else None

    def test_installed_apps_are_found_not_web_searched(self):
        self.assertEqual(self.best("youtube"), "YouTube")             # the installed web app, not YouTube Music
        for q in ("you tube", "YT", "open youtube app"):
            self.assertEqual(self.best(q), "YouTube")
        self.assertEqual(self.best("vs code"), "Visual Studio Code")
        self.assertEqual(self.best("whats app"), "WhatsApp"); self.assertEqual(self.best("chrome"), "Google Chrome")
        self.assertEqual(self.best("spotify"), "Spotify")             # never "Uninstall Spotify"

    def test_unknown_apps_are_not_guessed(self):
        self.assertIsNone(self.best("excel")); self.assertIsNone(self.best("door"))

    def test_start_apps_json_and_browser_progids(self):
        e = A.parse_startapps_json('[{"Name":"Calculator","AppID":"Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"}]')
        self.assertEqual((e[0].name, e[0].kind), ("Calculator", "uwp"))
        self.assertEqual(A.progid_to_browser("ChromeHTML"), "chrome"); self.assertEqual(A.progid_to_browser("MSEdgeHTM"), "edge")


class TestFileIndex(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = pathlib.Path(tempfile.mkdtemp())
        for f in ["Documents/Resume_Final_2024.pdf", "Documents/Resume_draft.docx", "Downloads/final-resume (1).pdf",
                  "Documents/Taxes/Income_Tax_Receipt_2025.pdf", "Documents/Annual Budget Report 2026 - Final Version.pdf",
                  "Documents/Budget Planner.xlsx", "Music/Tum Hi Ho.mp3", "Projects/node_modules/x/resume.pdf", "Downloads/setup.dll"]:
            p = cls.root / f; p.parent.mkdir(parents=True, exist_ok=True); p.write_text("x")
        cls.idx = F.FileIndex(roots=[str(cls.root)]); cls.idx.start()
        t0 = time.time()
        while cls.idx.state != "ready" and time.time() - t0 < 10:
            time.sleep(0.02)

    def names(self, q, **kw):
        return [h.name for h in self.idx.search(q, **kw)["hits"]]

    def test_small_word_of_a_long_name_finds_it(self):
        self.assertIn("Annual Budget Report 2026 - Final Version.pdf", self.names("budget report"))
        self.assertEqual(set(self.names("resume final")[:2]), {"Resume_Final_2024.pdf", "final-resume (1).pdf"})

    def test_type_words_typos_and_junk(self):
        self.assertTrue(all(n.endswith(".pdf") for n in self.names("pdf")))
        self.assertIn("Income_Tax_Receipt_2025.pdf", self.names("recipt 2025"))        # typo
        self.assertNotIn("setup.dll", self.names("setup"))                              # system junk skipped
        self.assertFalse(any("node_modules" in h.path for h in self.idx.search("resume")["hits"]))

    def test_no_duplicates_and_folders(self):
        n = self.names("resume final"); self.assertEqual(len(n), len(set(n)))
        self.assertIn("Taxes", self.names("taxes", kind="folder"))

    def test_users_own_dev_and_windows_folders_are_searchable_but_system_ones_are_not(self):
        base = pathlib.Path(tempfile.mkdtemp())
        for f in ["dev/thesis_notes.txt", "Backup/Windows/old_drivers_list.txt", "node_modules/pkg/skipme.txt"]:
            p = base / f; p.parent.mkdir(parents=True, exist_ok=True); p.write_text("x")
        idx = F.FileIndex(roots=[str(base)]); idx.start()
        while idx.state != "ready": time.sleep(0.02)
        names = [h.name for h in idx.search("notes")["hits"]] + [h.name for h in idx.search("drivers")["hits"]]
        self.assertIn("thesis_notes.txt", names); self.assertIn("old_drivers_list.txt", names)
        self.assertEqual(idx.search("skipme")["hits"], [])                           # junk folders still skipped anywhere
        self.assertTrue(F._skip_dir("windows", "C:\\") if F._WIN else F._skip_dir("proc", "/"))   # real system roots skipped
        self.assertFalse(F._skip_dir("windows", os.path.join(str(base), "Backup")))

    def test_search_does_not_wait_for_the_quiet_start_delay(self):
        root = pathlib.Path(tempfile.mkdtemp()); (root / "Documents").mkdir(); (root / "Documents" / "late_invoice.pdf").write_text("x")
        idx = F.FileIndex(roots=[str(root)]); idx.start(delay=30)                     # as in the app: scan begins 20-30 s after launch
        from actions import file_finder as FF
        with patch.object(FF.file_index, "INDEX", idx):
            out = FF.search_files({"query": "late invoice"})
        self.assertIn("late_invoice.pdf", out)

    def test_tool_asks_before_opening_then_opens_chosen_match(self):
        from actions import file_finder as FF
        opened = []
        with patch.object(FF.file_index, "INDEX", self.idx), patch.object(FF, "_open_path", side_effect=opened.append):
            out = FF.search_files({"query": "annual budget final"})
            self.assertIn("[ASK_USER]", out); self.assertEqual(opened, [])                 # nothing opened yet
            msg = FF.open_found_file({"index": 1})
        self.assertIn("Annual Budget Report", os.path.basename(opened[0])); self.assertIn("Opened", msg)


class TestMediaPlayer(unittest.TestCase):
    def setUp(self):
        from actions import media_player as M
        self.M = M
        self.clock = {"t": 0.0}
        self.state = {"title": "Spotify Free", "keys": [], "uri": None}
        win = lambda t: SimpleNamespace(process_name="Spotify.exe", title=t, class_name="Chrome_WidgetWin_1", hwnd=42)   # noqa: E731
        self._p = [
            patch.object(M, "_SYSTEM", "Windows"),
            patch.object(M, "time", SimpleNamespace(time=lambda: self.clock["t"], sleep=lambda s: self.clock.__setitem__("t", self.clock["t"] + s))),
            patch.object(M, "_windows", lambda visible_only=False: [win(self.state["title"])]),
            patch.object(M, "_open_uri", lambda u: self.state.__setitem__("uri", u)),
            patch.object(M, "_spotify_app_installed", lambda: True),
            patch.object(M, "resolve_spotify", lambda q, kind="auto": {"kind": "track", "id": "x" * 22, "url": "u", "uri": "spotify:track:" + "x" * 22, "title": "Believer — Imagine Dragons"}),
        ]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()

    def test_helpers(self):
        M = self.M
        self.assertEqual(M.clean_spotify_title("Believer - song and lyrics by Imagine Dragons | Spotify"), "Believer — Imagine Dragons")
        self.assertTrue(M.is_spotify_playing_title("Imagine Dragons - Believer")); self.assertFalse(M.is_spotify_playing_title("Spotify Premium"))
        self.assertTrue(M.title_matches("Imagine Dragons - Believer", "Believer — Imagine Dragons")); self.assertFalse(M.title_matches("Coldplay - Yellow", "Believer"))
        html = ('var ytInitialData = {"c":[{"videoRenderer":{"videoId":"AAAAAAAAAAA","title":{"runs":[{"text":"Live"}]},"upcomingEventData":{"startTime":"1"}}},'
                '{"videoRenderer":{"videoId":"dQw4w9WgXcQ","title":{"runs":[{"text":"Never Gonna Give You Up"}]},"ownerText":{"runs":[{"text":"Rick Astley"}]}}}]}; </script>')
        self.assertEqual([v["id"] for v in M.parse_youtube_results(html)], ["dQw4w9WgXcQ"])          # upcoming/live placeholder skipped

    def test_media_key_rescues_a_uri_that_did_not_autoplay(self):
        self.M._press = lambda k: self.state.update(title="Imagine Dragons - Believer", keys=self.state["keys"] + [k])
        out = self.M.play_media({"query": "Believer", "where": "app"})
        self.assertIn("Now playing on Spotify", out); self.assertEqual(self.state["keys"], ["playpause"])
        self.assertEqual(self.state["uri"], "spotify:track:" + "x" * 22)

    def test_wrong_track_is_fixed_by_clicking_play_on_screen(self):
        self.state["title"] = "Coldplay - Yellow"
        self.M._click_play = lambda d, q, hwnd=0: (self.state.update(title="Imagine Dragons - Believer"), "clicked 'Play'")[1]
        self.assertIn("Now playing on Spotify", self.M.play_media({"query": "Believer", "where": "app"}))

    def test_never_claims_success_when_it_cannot_confirm(self):
        self.state["title"] = "Coldplay - Yellow"
        self.M._click_play = lambda d, q, hwnd=0: "clicked 'Play'"
        out = self.M.play_media({"query": "Believer", "where": "app"})
        self.assertIn("could NOT confirm", out); self.assertNotIn("Now playing", out)

    def test_second_song_is_a_complete_independent_job(self):
        self.M._press = lambda k: self.state.update(title="Imagine Dragons - Believer")
        self.assertIn("Believer", self.M.play_media({"query": "Believer", "where": "app"}))
        self.M.resolve_spotify = lambda q, kind="auto": {"kind": "track", "id": "y" * 22, "url": "u", "uri": "spotify:track:" + "y" * 22, "title": "Yellow — Coldplay"}
        self.state["title"] = "Imagine Dragons - Believer"                       # previous song still playing
        self.M._click_play = lambda d, q, hwnd=0: (self.state.update(title="Coldplay - Yellow"), "clicked 'Play'")[1]
        out = self.M.play_media({"query": "Yellow", "where": "app"})
        self.assertIn("Coldplay - Yellow", out); self.assertEqual(self.state["uri"], "spotify:track:" + "y" * 22)

    def test_app_missing_is_reported_not_faked(self):
        with patch.object(self.M, "_spotify_app_installed", lambda: False):
            self.assertIn("not installed", self.M.play_media({"query": "x", "where": "app"}))


class TestVisionAndAgent(unittest.TestCase):
    def test_coordinates_map_to_the_right_monitor(self):
        s = vision.Shot(b"", "image/jpeg", 1600, 900, left=1920, top=0, region_w=1920, region_h=1080)
        self.assertEqual(s.to_screen(500, 500), (2880, 540)); self.assertEqual(s.to_screen(0, 0), (1920, 0))
        self.assertEqual(s.to_screen(5000, -9), (3840, 0))                         # clamped, never off-screen

    def test_json_is_pulled_out_of_chatty_replies(self):
        self.assertEqual(vision.extract_json('```json\n{"found": true, "point": [500, 250]}\n```'), {"found": True, "point": [500, 250]})
        self.assertEqual(vision.extract_json('Sure! {"a": {"b": [1,2]}} hope that helps'), {"a": {"b": [1, 2]}})
        self.assertIsNone(vision.extract_json("no json here"))

    def test_agent_only_reports_success_after_the_screen_confirms(self):
        shots = iter(vision.Shot(b"x", "image/jpeg", 10, 10, 0, 0, 1920, 1080, title="Spotify", hash=f"{i:016b}" * 9) for i in range(9))
        decisions = iter([{"action": "click", "point": [40, 300]}, {"action": "type", "text": "तुम ही हो", "enter": True},
                          {"action": "done", "evidence": "results visible"}, {"action": "done", "evidence": "now playing"}])
        verdicts = iter([{"achieved": False, "missing": "still loading"}, {"achieved": True, "evidence": "Now playing bar visible"}])
        typed, clicks = [], []
        with patch.object(vision, "capture", lambda *a, **k: next(shots)), patch.object(ui_agent, "_decide", lambda *a, **k: next(decisions)), \
                patch.object(ui_agent, "_verify", lambda *a, **k: next(verdicts)), patch.object(ui_agent.time, "sleep", lambda s: None), \
                patch.object(ui_agent.inputs, "click", lambda x, y, **k: clicks.append((x, y))), \
                patch.object(ui_agent.inputs, "type_text", lambda t, enter=False, **k: typed.append((t, enter))), \
                patch.object(ui_agent, "_ocr_text", lambda: ""), patch("core.screen_reader.is_locked", lambda: False):
            res = ui_agent.run_goal("search and play", max_steps=8, log=lambda *a: None)
        self.assertTrue(res["ok"]); self.assertEqual(res["steps"], 4)                # first "done" was rejected by the check
        self.assertEqual(typed, [("तुम ही हो", True)]); self.assertEqual(clicks, [(576, 43)])

    def test_agent_fails_honestly_when_nothing_works(self):
        shot = vision.Shot(b"x", "image/jpeg", 10, 10, 0, 0, 1920, 1080, hash="0" * 144)
        with patch.object(vision, "capture", lambda *a, **k: shot), patch.object(ui_agent, "_decide", lambda *a, **k: {"action": "wait", "seconds": 1}), \
                patch.object(ui_agent.time, "sleep", lambda s: None), patch.object(ui_agent, "_ocr_text", lambda: ""), \
                patch("core.screen_reader.is_locked", lambda: False):
            res = ui_agent.run_goal("impossible", max_steps=3, log=lambda *a: None)
        self.assertFalse(res["ok"])


_SHARED = {}


def _shared_window():
    """ONE MainWindow for the whole test process (the app builds exactly one). Creating several in a test
    run makes the telemetry thread emit into dead windows and aborts Qt — an environment artefact."""
    if "win" not in _SHARED:
        import ui
        from PyQt6.QtWidgets import QApplication
        _SHARED["app"] = QApplication.instance() or QApplication(sys.argv)
        tmp = pathlib.Path(tempfile.mkdtemp()) / "api_keys.json"
        tmp.write_text(json.dumps({"gemini_api_key": "AIzaOLDKEY1234567890", "os_system": "windows"}))
        patch.object(ui, "API_FILE", tmp).start()
        patch.object(ui, "append_message", lambda *a, **k: None).start()
        _SHARED["ui"], _SHARED["win"] = ui, ui.MainWindow("face.png")
    return _SHARED["ui"], _SHARED["win"], _SHARED["app"]


class TestUiUpgrade(TmpConfig):
    def setUp(self):
        super().setUp()
        self.ui, self.win, self.app = _shared_window()
        self._api = patch.object(self.ui, "API_FILE", cm.CONFIG_FILE)
        self._api.start()
        if self.win._overlay is not None:
            self.win._overlay.hide(); self.win._overlay = None

    def tearDown(self):
        self._api.stop()
        super().tearDown()

    def test_key_screen_shows_once_keeps_old_settings_and_never_returns(self):
        cm.CONFIG_FILE.write_text(json.dumps({"gemini_api_key": "AIzaOLDKEY1234567890", "os_system": "windows", "voice": "Kore", "user_name": "Ravi"}))
        self.assertFalse(self.win._check_config())                                # existing user: the key screen is due ONCE
        self.win._show_setup()
        self.win._show_setup()                                                    # asking twice must not stack screens
        ov = self.win._overlay
        ov._inputs["deepseek"].setText("sk-deepseek-NEWKEY123456"); ov._inputs["openai"].setText("sk-openai-NEWKEY123456")
        ov._submit()
        d = json.loads(cm.CONFIG_FILE.read_text())
        self.assertTrue(d["gemini_api_key"].startswith("AIzaOLD"))               # blank field = keep the saved key
        self.assertTrue(d["deepseek_api_key"]); self.assertTrue(d["openai_api_key"])
        self.assertEqual((d["voice"], d["user_name"], d["keys_setup_done"]), ("Kore", "Ravi", True))   # nothing else wiped
        self.assertTrue(self.win._check_config())                                 # next launch: no key screen

    def test_gemini_is_required_on_a_brand_new_install(self):
        cm.CONFIG_FILE.write_text("{}")
        self.assertFalse(self.win._check_config())
        self.win._show_setup()
        got = []
        self.win._overlay.done.connect(got.append); self.win._overlay._saved = {}; self.win._overlay._submit()
        self.assertEqual(got, [])

    def test_chat_bubble_is_tall_enough_for_its_content(self):
        from PyQt6.QtWidgets import QWidget, QVBoxLayout, QTextEdit
        md = "Plan:\n\n1. **Open** the file\n2. Edit it\n3. Save it\n\n```python\nprint('hi')\n```\n\nThe **answer** is 42, " + "because six times seven. " * 8
        host = QWidget(); lay = QVBoxLayout(host); w = self.ui.ChatMessageWidget("assistant", "…", "10:00:00", "JARVIS"); lay.addWidget(w)
        host.resize(640, 700); host.show()
        for _ in range(4): self.app.processEvents()
        w.set_content(md)                                                          # streaming replaces the content
        for _ in range(6): self.app.processEvents(); time.sleep(0.03)
        edits = [c for c in w._body_widgets if isinstance(c, QTextEdit)]
        for c in edits:
            self.assertGreaterEqual(c.height(), int(c.document().size().height()))   # never clipped
        self.assertGreater(edits[0].height(), 70)                                  # the 3-item list is no longer cut to one line
        host.close()

    def test_popup_streams_markdown_and_asks_followups(self):
        import ui_extras as X
        from PyQt6.QtCore import Qt
        pop = X.AnswerPopup(); got = []; pop.follow_up.connect(got.append)
        pop.begin("Answer", "What is 6x7?"); pop.chunk("**42** because "); pop.chunk("6×7"); pop.end("**42** because 6×7", "proud")
        for _ in range(4): self.app.processEvents(); time.sleep(0.05)
        self.assertIn("42", pop.body.toPlainText())
        self.assertTrue(pop.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))   # never steals focus from the study window
        self.assertTrue(pop.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        pop._input.setText("why?"); pop._send(); self.assertEqual(got, ["why?"])
        pop.close()

    def test_streaming_chat_bubble_and_mood_chip_through_the_event_path(self):
        api = self.ui.JarvisUI(self.win)
        before = len(self.win._chat_area._message_widgets)
        api.ui_event({"type": "begin", "mode": "chat"}); api.ui_event({"type": "chunk", "mode": "chat", "text": "Hello **there**"})
        api.ui_event({"type": "end", "mode": "chat", "text": "Hello **there** 😊", "mood": "happy"})
        for _ in range(6): self.app.processEvents(); time.sleep(0.05)
        self.assertEqual(len(self.win._chat_area._message_widgets), before + 1)
        self.assertIn("Happy", self.win._chat_area._mood_badge.text())
        self.assertGreater(self.win.hud._emo_target, 0)
        self.assertEqual(self.win._ultimate.state.emotion[0], "happy")
        self.win._ultimate.refresh()
        self.assertIn("Happy", self.win._ultimate.info.toolTip())


class TestStability(unittest.IsolatedAsyncioTestCase):
    async def test_voice_transcript_updates_mood_before_and_after_the_reply(self):
        session = self.FakeSession([self._ev(input_text="I'm exhausted."), self._ev(output_text="Sure thing.", turn_complete=True)])
        self.jarvis.session = session
        self.jarvis.ui.set_emotion = MagicMock()
        state = emotion.EmotionState()
        with patch.object(emotion, "STATE", state):
            await self.jarvis._receive_audio(session)
        self.assertEqual(state.user_mood, "tired")
        self.assertEqual([call.args[0] for call in self.jarvis.ui.set_emotion.call_args_list], ["caring", "caring"])

    async def test_changed_integration_tools_refresh_voice_only_when_idle(self):
        from main import _BUS
        session = self.jarvis.session = object()
        self.jarvis._session_closed = asyncio.Event()
        reg = SimpleNamespace(revision=1, get_tool_declarations=lambda: list(tools))
        tools = [{"name": "first"}]
        self.jarvis._integration_tools = list(tools)
        self.jarvis._integration_revision = 0
        self.jarvis.request_reconnect = MagicMock()
        ticks = []

        async def tick(_delay):
            ticks.append(True)
            if len(ticks) == 2:
                reg.revision += 1
                tools.append({"name": "new"})
            self.assertLessEqual(len(ticks), 3)

        self.jarvis._is_idle = lambda quiet: len(ticks) != 2
        with patch.object(_BUS, "integration_registry", reg), patch("main.get_pref", return_value=0), patch("main.asyncio.sleep", tick):
            await self.jarvis._run_session_rotation(session, time.monotonic())
        self.assertEqual(len(ticks), 3)
        self.jarvis.request_reconnect.assert_called_once_with(keep_context=False, reason="integration_tools_changed")

    async def asyncSetUp(self):
        from tests.test_voice_pipeline_turn_detection import DummyUI, FakeSession, _server_event
        from main import JarvisLive
        self.FakeSession, self._ev = FakeSession, _server_event
        self.ui = DummyUI(); self.jarvis = JarvisLive(self.ui)
        self.jarvis._loop = asyncio.get_running_loop(); self.jarvis._greeting_in_progress = False; self.jarvis._awake = True

    async def test_slow_tool_no_longer_blocks_the_websocket_reader(self):
        """The root cause of the random disconnects: a long tool used to freeze the receive loop."""
        session = self.FakeSession([self._ev(tool_name="system_status"), self._ev(output_text="On it.", turn_complete=True)])
        self.jarvis.session = session
        slow = types_fr = pytypes.SimpleNamespace(id="fc1", name="system_status", response={"result": "done"})

        async def slow_tool(fc):
            await asyncio.sleep(0.5)
            return slow
        with patch.object(self.jarvis, "_execute_tool", new=slow_tool):
            t0 = time.monotonic()
            await asyncio.wait_for(self.jarvis._receive_audio(session), timeout=2.0)
            reader_time = time.monotonic() - t0
            self.assertLess(reader_time, 0.3)                                      # reader finished while the tool still runs
            self.assertTrue(self.jarvis._tool_tasks)
            await asyncio.wait_for(asyncio.gather(*list(self.jarvis._tool_tasks)), timeout=2.0)
        self.assertTrue(any("On it" in l for l in self.ui.logs))                    # the next message WAS processed meanwhile

    async def test_result_that_finishes_after_a_disconnect_is_not_lost(self):
        session = self.FakeSession([self._ev(tool_name="system_status")])
        self.jarvis.session = session
        fr = pytypes.SimpleNamespace(id="fc1", name="system_status", response={"result": "CPU 12%"})

        async def tool(fc):
            await asyncio.sleep(0.2)
            return fr
        with patch.object(self.jarvis, "_execute_tool", new=tool):
            await self.jarvis._receive_audio(session)                              # stream ends → session marked closed
            await asyncio.gather(*list(self.jarvis._tool_tasks))
        session.send_tool_response.assert_not_awaited()
        self.assertEqual(self.jarvis._orphan_results, [("system_status", "CPU 12%")])      # parked, to be announced after reconnect

    async def test_goaway_waits_for_a_quiet_moment_before_reconnecting(self):
        states = iter([False, False, False, True])
        self.jarvis._is_idle = lambda quiet=1.5: next(states, True)
        self.jarvis.request_reconnect = MagicMock()
        session = object(); self.jarvis.session = session
        await self.jarvis._graceful_goaway(session, 30.0)
        self.jarvis.request_reconnect.assert_called_once_with(keep_context=True, reason="server_go_away")

    async def test_scheduled_refresh_happens_only_at_a_quiet_moment(self):
        session = object(); self.jarvis.session = session; self.jarvis._session_closed = asyncio.Event()
        idle = iter([False, False, True]); self.jarvis._is_idle = lambda quiet=1.5: next(idle, True)
        self.jarvis.request_reconnect = MagicMock()
        with patch("main.get_pref", return_value=0.001), patch("main.asyncio.sleep", new=AsyncMock()):
            await asyncio.wait_for(self.jarvis._run_session_rotation(session, time.monotonic() - 5), timeout=2.0)
        self.jarvis.request_reconnect.assert_called_once_with(keep_context=True, reason="scheduled_refresh")
        self.assertTrue(self.jarvis._quiet_reconnect)                              # no chat noise / summary spam for it

    async def test_an_interrupted_answer_keeps_its_text(self):
        session = self.FakeSession([self._ev(output_text="Partial answer text"), self._ev(interrupted=True), self._ev(turn_complete=True)])
        self.jarvis.session = session
        await asyncio.wait_for(self.jarvis._receive_audio(session), timeout=2.0)
        self.assertTrue(any("Partial answer text" in l for l in self.ui.logs))

    def test_websocket_keepalive_and_buffer_are_applied(self):
        import main
        c = SimpleNamespace(_api_client=SimpleNamespace(_websocket_ssl_ctx={"ssl": object()}))
        main._tune_ws_kwargs(c)
        kw = c._api_client._websocket_ssl_ctx
        self.assertEqual((kw["ping_interval"], kw["ping_timeout"], kw["max_queue"]), (20, 60, 2048))
        self.assertEqual((main._parse_seconds("50s"), main._parse_seconds(None), main._parse_seconds(7)), (50.0, None, 7.0))


if __name__ == "__main__":
    unittest.main()
