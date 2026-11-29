"""Regression tests for the defects found in the November 2026 audit. Everything external is a fake: no network,
no real volume change, no scheduled task, no program run, and nothing outside pytest's temporary folders is written."""
import json
import sys
import threading
import time
import types
import weakref
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from core import confirm, permissions
from memory import config_manager as cfg, conversation_manager as conv, memory_manager as mm, safe_store


@pytest.fixture
def gate():
    shown = []
    confirm._pending, confirm._waiting[:] = None, []
    confirm.bind(lambda t, d: shown.append((t, d)), lambda: None, lambda m: None, None)
    yield shown
    if confirm._pending and confirm._pending.timer:
        confirm._pending.timer.cancel()
    confirm._pending, confirm._waiting[:] = None, []
    confirm.bind(None, None, None, None)


def wait(cond, timeout=4.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def answer_when_asked(yes: bool):
    """Press Confirm or Cancel as soon as a confirmation appears (stands in for the person)."""
    def run():
        if wait(lambda: confirm.pending_title()):
            confirm.resolve(yes)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


# ── a damaged file must not erase what it held ─────────────────────────────
@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(mm, "MEMORY_PATH", tmp_path / "long_term.json")
    monkeypatch.setattr(conv, "CONV_FILE", tmp_path / "conv.json")
    monkeypatch.setattr(conv, "CONV_DIR", tmp_path)
    monkeypatch.setattr(cfg, "CONFIG_FILE", tmp_path / "api_keys.json")
    monkeypatch.setattr(cfg, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(safe_store, "BACKUP_EVERY_SECONDS", 0.0)
    return tmp_path


def test_torn_memory_file_recovers_and_the_next_save_keeps_it(stores):
    mm.update_memory({"identity": {"city": {"value": "Pune"}}})
    mm.update_memory({"notes": {"a": {"value": "one"}}})
    mm.MEMORY_PATH.write_text('{"identity": {"city": {"val', encoding="utf-8")
    assert mm.load_memory()["identity"]["city"]["value"] == "Pune"
    mm.update_memory({"notes": {"b": {"value": "two"}}})
    after = mm.load_memory()
    assert after["identity"]["city"]["value"] == "Pune" and "b" in after["notes"]
    kept = list(stores.glob("long_term.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8").startswith('{"identity": {"city": {"val')


def test_damaged_file_with_no_backup_is_kept_aside_never_overwritten(stores):
    mm.MEMORY_PATH.write_text("not json at all", encoding="utf-8")
    assert mm.load_memory()["identity"] == {}
    mm.update_memory({"notes": {"x": {"value": "y"}}})
    kept = list(stores.glob("long_term.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "not json at all"
    assert mm.load_memory()["notes"]["x"]["value"] == "y"


def test_torn_chat_history_recovers(stores):
    conv.append_message("user", "first")
    conv.append_message("assistant", "second")
    conv.CONV_FILE.write_text('{"messages": [{"role": "us', encoding="utf-8")
    conv.append_message("user", "third")
    texts = [m["content"] for m in conv.load_conversation()]
    assert "first" in texts and "third" in texts and list(stores.glob("conv.json.corrupt-*"))


def test_torn_settings_file_keeps_the_keys(stores):
    cfg._write_config({"gemini_api_key": "AIzaFAKEFAKEFAKEFAKEFAKE1234", "voice": "Kore"})
    cfg.save_pref("speak_answers", True)
    cfg.CONFIG_FILE.write_text('{"gemini_api_key": "AIzaFAKEFAKEFAKEFAKEFAKE1234", "voi', encoding="utf-8")
    assert cfg.get_api_key("gemini").startswith("AIzaFAKE")
    cfg.save_pref("preferred_browser", "chrome")
    on_disk = json.loads(cfg.CONFIG_FILE.read_text(encoding="utf-8"))
    assert on_disk["gemini_api_key"].startswith("AIzaFAKE") and on_disk["voice"] == "Kore" and on_disk["preferred_browser"] == "chrome"


def test_backup_is_refreshed_at_most_once_per_window(tmp_path, monkeypatch):
    monkeypatch.setattr(safe_store, "BACKUP_EVERY_SECONDS", 1000.0)
    p = tmp_path / "f.json"
    for n in (1, 2, 3):
        safe_store.save(p, {"n": n})
    assert json.loads(safe_store.backup_path(p).read_text(encoding="utf-8")) == {"n": 1}
    assert json.loads(p.read_text(encoding="utf-8")) == {"n": 3}


def test_missing_main_file_falls_back_to_the_backup(tmp_path):
    p = tmp_path / "f.json"
    safe_store.backup_path(p).write_text('{"ok": 1}', encoding="utf-8")
    assert safe_store.load(p) == ({"ok": 1}, "backup")
    assert safe_store.load(tmp_path / "none.json") == (None, "missing")


def test_a_bad_backup_is_not_trusted(tmp_path):
    p = tmp_path / "f.json"
    p.write_text("{broken", encoding="utf-8")
    safe_store.backup_path(p).write_text("{also broken", encoding="utf-8")
    data, source = safe_store.load(p, log=lambda m: None)
    assert data is None and source == "lost" and list(tmp_path.glob("f.json.corrupt-*"))


def test_only_a_few_damaged_copies_are_kept(tmp_path):
    p = tmp_path / "f.json"
    for i in range(safe_store.KEEP_CORRUPT + 4):
        p.write_text(f"bad {i}", encoding="utf-8")
        safe_store.load(p, log=lambda m: None)
    assert len(list(tmp_path.glob("f.json.corrupt-*"))) == safe_store.KEEP_CORRUPT


def test_wrong_shape_counts_as_damaged(tmp_path):
    p = tmp_path / "f.json"
    p.write_text('"just a string"', encoding="utf-8")
    assert safe_store.load(p, valid=lambda d: isinstance(d, dict), log=lambda m: None)[1] == "lost"


def test_session_pop_does_not_hang(stores):
    mm.save_session_summary("We planned the trip")
    box = {}
    t = threading.Thread(target=lambda: box.update(v=mm.pop_last_session()), daemon=True)
    t.start()
    t.join(3)
    assert not t.is_alive() and box["v"]["summary"] == "We planned the trip" and mm.pop_last_session() is None


def test_monitor_changes_use_the_safe_writer(stores):
    from actions import background_monitor as bm
    mm.update_memory({"identity": {"city": {"value": "Pune"}}})
    bm.add_monitor("cricket scores")
    data = json.loads(mm.MEMORY_PATH.read_text(encoding="utf-8"))
    assert data["identity"]["city"]["value"] == "Pune" and "cricket_scores" in data["monitors"] and not list(stores.glob("*.tmp"))


# ── volume, mute and brightness say what really happened ───────────────────
class Endpoint:
    def __init__(self, level=0.5, muted=False, stuck=False):
        self.level, self.muted, self.stuck = level, muted, stuck

    def GetMasterVolumeLevelScalar(self):
        return self.level

    def SetMasterVolumeLevelScalar(self, v, _ctx):
        if not self.stuck:
            self.level = v

    def GetMute(self):
        return int(self.muted)

    def SetMute(self, v, _ctx):
        self.muted = bool(v)


@pytest.fixture
def settings(monkeypatch):
    from actions import computer_settings as cs
    from core import undo
    undo.clear()
    ep = Endpoint()
    monkeypatch.setattr(cs, "_OS", "Windows")
    monkeypatch.setattr(cs, "_endpoint_volume", lambda: ep)
    monkeypatch.setattr(cs.time, "sleep", lambda s: None)
    return cs, ep


def test_volume_set_reads_the_level_back(settings):
    cs, ep = settings
    out = cs.computer_settings({"action": "volume_set", "value": "40"})
    assert out == "Volume set to 40% (read back from Windows)." and round(ep.level, 2) == 0.40
    from core import undo
    undo.undo_last()
    assert round(ep.level, 2) == 0.50


def test_volume_that_did_not_change_is_not_called_set(settings):
    cs, ep = settings
    ep.stuck = True
    assert cs.computer_settings({"action": "volume_set", "value": "90"}).startswith("NOT VERIFIED")


def test_no_volume_control_is_an_honest_failure(monkeypatch):
    from actions import computer_settings as cs
    monkeypatch.setattr(cs, "_OS", "Windows")
    monkeypatch.setattr(cs, "_endpoint_volume", mock.Mock(side_effect=OSError("no device")))
    presses = mock.MagicMock()
    monkeypatch.setattr(cs, "pyautogui", presses, raising=False)
    out = cs.computer_settings({"action": "volume_set", "value": "30"})
    assert out.startswith("Could not set volume") and not presses.press.called       # the old code pressed mute twice and said "set"


@pytest.mark.parametrize("bump,start,expect", [(0.1, 0.5, "Volume is now 60% (was 50%)."), (0.0, 0.5, "NOT VERIFIED"), (0.0, 1.0, "already at 100%")])
def test_volume_up_reports_the_real_level(settings, bump, start, expect):
    cs, ep = settings
    ep.level = start
    with mock.patch.dict(cs.ACTION_MAP, {"volume_up": lambda: setattr(ep, "level", min(1.0, ep.level + bump))}):
        assert expect in cs.computer_settings({"action": "volume_up"})


def test_mute_on_a_muted_pc_stays_muted(settings):
    cs, ep = settings
    ep.muted = True
    assert "now muted" in cs.computer_settings({"action": "mute"}) and ep.muted is True
    assert "now on" in cs.computer_settings({"action": "unmute"}) and ep.muted is False


def test_brightness_that_cannot_be_read_is_not_called_done(settings, monkeypatch):
    cs, _ep = settings
    monkeypatch.setattr(cs, "brightness_get", lambda: None)
    with mock.patch.dict(cs.ACTION_MAP, {"brightness_up": lambda: None}):
        assert cs.computer_settings({"action": "brightness_up"}).startswith("NOT VERIFIED")


def test_brightness_change_is_read_back(settings, monkeypatch):
    cs, _ep = settings
    level = [50]
    monkeypatch.setattr(cs, "brightness_get", lambda: level[0])
    with mock.patch.dict(cs.ACTION_MAP, {"brightness_up": lambda: level.__setitem__(0, 60)}):
        assert cs.computer_settings({"action": "brightness_up"}) == "Brightness is now 60% (was 50%)."


@pytest.mark.parametrize("new_shape", [True, False])
def test_both_shapes_of_the_audio_library_work(monkeypatch, new_shape):
    from actions import computer_settings as cs
    ep = Endpoint(0.3)
    device = SimpleNamespace(EndpointVolume=ep) if new_shape else SimpleNamespace(Activate=lambda *a: ep)
    fake = types.ModuleType("pycaw.pycaw")
    fake.AudioUtilities = SimpleNamespace(GetSpeakers=lambda: device)
    fake.IAudioEndpointVolume = SimpleNamespace(_iid_="iid")
    monkeypatch.setitem(sys.modules, "pycaw", types.ModuleType("pycaw"))
    monkeypatch.setitem(sys.modules, "pycaw.pycaw", fake)
    monkeypatch.setattr(cs, "_OS", "Windows")
    if not new_shape:
        # Do not initialize the real COM library while its ctypes primitives are mocked.
        monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(CLSCTX_ALL=23, CoInitialize=lambda: None))
        import ctypes
        monkeypatch.setattr(ctypes, "cast", lambda obj, _t: obj)
        monkeypatch.setattr(ctypes, "POINTER", lambda t: t)
    assert cs.volume_get() == 30


# ── weather ────────────────────────────────────────────────────────────────
GEO = {"results": [{"name": "Pune", "admin1": "Maharashtra", "country": "India", "latitude": 18.5, "longitude": 73.8}]}
WX = {"current": {"temperature_2m": 29.3, "apparent_temperature": 28.7, "relative_humidity_2m": 26, "weather_code": 61, "wind_speed_10m": 9.6},
      "daily": {"weather_code": [61, 2, 0], "temperature_2m_max": [30.6, 31.1, 32.0], "temperature_2m_min": [18.9, 18.8, 19.0], "precipitation_probability_max": [80, 10, 0]}}


def _reply(data, status=200):
    return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None, status_code=status, content=b"")


def test_weather_returns_real_conditions_not_a_browser_page():
    from actions import weather_report as w
    with mock.patch.object(w.requests, "get", side_effect=[_reply(GEO), _reply(WX)]), mock.patch.object(w.webbrowser, "open") as browser:
        out = w.weather_action({"city": "Pune"})
    assert out.startswith("Weather in Pune, Maharashtra, India right now: 29°C") and "light rain" in out and "80% chance of rain" in out and not browser.called


def test_weather_for_tomorrow_leads_with_tomorrow():
    from actions import weather_report as w
    with mock.patch.object(w.requests, "get", side_effect=[_reply(GEO), _reply(WX)]):
        assert w.weather_action({"city": "Pune", "time": "tomorrow"}).startswith("Tomorrow: partly cloudy, 19 to 31°C, 10% chance of rain.")


def test_weather_service_down_is_said_plainly():
    from actions import weather_report as w
    with mock.patch.object(w.requests, "get", side_effect=OSError("offline")), mock.patch.object(w.webbrowser, "open", return_value=True) as browser:
        out = w.weather_action({"city": "Pune"})
    assert out.startswith("Could not get live weather data") and browser.called


@pytest.mark.parametrize("params,word", [({}, "specify the city"), ({"city": "  "}, "specify the city"), ({"city": 7}, "specify the city")])
def test_weather_needs_a_city(params, word):
    from actions import weather_report as w
    assert word in w.weather_action(params)


def test_weather_unknown_city():
    from actions import weather_report as w
    with mock.patch.object(w.requests, "get", return_value=_reply({"results": []})):
        assert w.weather_action({"city": "Zzqx"}).startswith("Could not find a place")


# ── web search fallbacks ───────────────────────────────────────────────────
@pytest.fixture
def ws():
    from actions import web_search as w
    w._grounded_ok.clear()
    w._grounded_rest.clear()
    return w


def _fake_genai(fail_models):
    calls = []

    class Models:
        def generate_content(self, model, contents, config):
            calls.append(model)
            if model in fail_models:
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            part = SimpleNamespace(text="Canberra is the capital.")
            return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])

    return calls, lambda **kw: SimpleNamespace(models=Models())


def test_grounded_search_moves_to_a_model_with_quota_and_remembers_it(ws):
    from core import llm_router as router
    from google import genai
    calls, client = _fake_genai({"a", "b"})
    with mock.patch.object(genai, "Client", client), mock.patch.object(router, "pick_models", return_value=["a", "b", "c"]), mock.patch.object(ws, "_get_api_key", return_value="k"):
        assert "Canberra" in ws._gemini_search("capital of Australia")
        assert calls == ["a", "b", "c"]
        calls.clear()
        ws._gemini_search("again")
        assert calls == ["c"]                               # the one that worked goes first; the two that refused are rested


def test_grounded_search_failing_everywhere_raises(ws):
    from core import llm_router as router
    from google import genai
    _calls, client = _fake_genai({"a", "gemini-2.5-flash", "gemini-flash-latest"})
    with mock.patch.object(genai, "Client", client), mock.patch.object(router, "pick_models", return_value=["a"]), mock.patch.object(ws, "_get_api_key", return_value="k"):
        with pytest.raises(RuntimeError):
            ws._gemini_search("x")


def test_quick_search_falls_back_after_its_budget_and_skips_cooling_models(ws, monkeypatch):
    from core import llm_router
    from google import genai

    clock = [100.0]
    calls = []
    monkeypatch.setattr(ws, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ws, "_get_api_key", lambda: "k")
    monkeypatch.setattr(llm_router, "pick_models", lambda *a, **k: ["a", "b", "c"])

    def client(*, api_key, http_options):
        def generate_content(*, model, **kw):
            calls.append(model)
            clock[0] += http_options.timeout / 1000
            raise RuntimeError("quota")
        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    monkeypatch.setattr(genai, "Client", client)
    fallback = mock.Mock(return_value=[{"title": "Relevant result", "url": "https://example.com"}])
    monkeypatch.setattr(ws, "_ddg_search", fallback)
    ws._grounded_rest["a"] = 200.0
    assert "Relevant result" in ws.web_search({"query": "query"})
    assert calls == ["b", "c"] and clock[0] == 108.0
    fallback.assert_called_once_with("query")


def _fake_ddgs(text=None, news=None):
    class DDGS:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def text(self, q, max_results=6):
            if isinstance(text, Exception):
                raise text
            return text or []

        def news(self, q, max_results=8):
            if isinstance(news, Exception):
                raise news
            return news or []
    m = types.ModuleType("ddgs")
    m.DDGS = DDGS
    return m


def test_unrelated_results_are_dropped_and_wikipedia_answers(ws, monkeypatch):
    junk = [{"title": "YouTube", "body": "Enjoy the videos and music you love", "href": "https://www.youtube.com"}]
    monkeypatch.setitem(sys.modules, "ddgs", _fake_ddgs(text=junk))
    wiki = [{"title": "Canberra", "snippet": "Canberra is the capital city of Australia", "url": "https://en.wikipedia.org/wiki/Canberra"}]
    with mock.patch.object(ws, "_wikipedia_search", return_value=wiki):
        out = ws._ddg_search("What is the capital of Australia?")
    assert [r["title"] for r in out] == ["Canberra"]


def test_search_engine_error_does_not_crash_the_search(ws, monkeypatch):
    monkeypatch.setitem(sys.modules, "ddgs", _fake_ddgs(text=RuntimeError("202 Ratelimit")))
    with mock.patch.object(ws, "_wikipedia_search", side_effect=OSError("offline")):
        assert ws._ddg_search("anything at all") == []


RSS = b"""<rss><channel><item><title>Rocket reaches orbit - Example News</title><link>https://n.example/1</link><source>Example News</source></item>
<item><title>Second headline</title><link>https://n.example/2</link></item></channel></rss>"""


def test_news_falls_back_to_the_google_news_feed(ws, monkeypatch):
    monkeypatch.setitem(sys.modules, "ddgs", _fake_ddgs(news=RuntimeError("403 Ratelimit")))
    with mock.patch.object(ws.requests, "get", return_value=SimpleNamespace(content=RSS, raise_for_status=lambda: None)):
        out = ws._ddg_news("space", 5)
    assert out[0] == {"title": "Rocket reaches orbit", "snippet": "", "url": "https://n.example/1", "source": "Example News"} and len(out) == 2


def test_search_with_every_source_down_says_so(ws, monkeypatch):
    monkeypatch.setitem(sys.modules, "ddgs", _fake_ddgs(text=RuntimeError("down")))
    with mock.patch.object(ws, "_gemini_search", side_effect=RuntimeError("quota")), mock.patch.object(ws, "_wikipedia_search", side_effect=OSError("offline")):
        assert ws.web_search({"query": "capital of Australia"}).startswith("No results found")
    assert ws.web_search({"query": "  "}) == "Please provide a search query."


# ── AI-written code never runs unseen ──────────────────────────────────────
@pytest.mark.parametrize("code,word", [
    ("import os", "import"),
    ("x = ().__class__", "internals"),
    ("getattr(print, '__globals__')", "internals"),
    ("Path('a').unlink()", "delete"),
    ("def f(:\n  pass", "not valid Python"),
])
def test_dangerous_generated_steps_are_refused_without_asking(gate, code, word):
    from actions import desktop
    with mock.patch.object(desktop, "_execute_generated_code") as ex:
        out = desktop.run_generated_steps("tidy up", code)
    assert word in out and "Nothing was changed" in out and not gate and not ex.called


@pytest.mark.cards
def test_generated_steps_wait_for_the_person(gate):
    from actions import desktop
    with mock.patch.object(desktop, "_execute_generated_code", return_value="Done.") as ex:
        out = desktop.run_generated_steps("list my desktop", "print(len(list(Path('.').iterdir())))")
        assert "[CONFIRMATION_PENDING]" in out and not ex.called and "print(len(" in gate[0][1]
        confirm.resolve(True)
        assert wait(lambda: ex.called)


@pytest.mark.cards
def test_generated_steps_cancelled_never_run(gate):
    from actions import desktop
    with mock.patch.object(desktop, "_execute_generated_code") as ex:
        desktop.run_generated_steps("x", "print(1)")
        confirm.resolve(False)
        time.sleep(0.1)
        assert not ex.called


@pytest.mark.parametrize("code,expect", [("UNSAFE", "cannot be performed safely"), ("", "cannot be performed safely"), ("ERROR: quota exceeded", "Could not prepare that desktop action: quota exceeded")])
def test_no_usable_steps(gate, code, expect):
    from actions import desktop
    assert expect in desktop.run_generated_steps("x", code) and not gate


@pytest.mark.cards
def test_desktop_task_goes_through_the_gate(gate):
    from actions import desktop
    with mock.patch.object(desktop, "_ask_gemini_for_desktop_action", return_value="print('hi')"), mock.patch.object(desktop, "_execute_generated_code") as ex:
        out = desktop.desktop_control({"action": "task", "task": "say hi"})
    assert "[CONFIRMATION_PENDING]" in out and not ex.called


def test_organising_the_desktop_can_be_undone(tmp_path, monkeypatch):
    from actions import desktop
    from core import undo
    undo.clear()
    monkeypatch.setattr(desktop, "_get_desktop", lambda: tmp_path)
    (tmp_path / "a.pdf").write_text("x", encoding="utf-8")
    (tmp_path / "b.png").write_text("y", encoding="utf-8")
    desktop.organize_desktop()
    assert not (tmp_path / "a.pdf").exists()
    assert "2 of 2 files are back" in undo.undo_last() and (tmp_path / "a.pdf").exists() and (tmp_path / "b.png").exists()
    desktop.clean_desktop()
    assert not (tmp_path / "a.pdf").exists()
    undo.undo_last()
    assert (tmp_path / "a.pdf").exists()


@pytest.fixture
def helper(tmp_path):
    from actions import code_helper as ch
    ch._run_ok.clear()
    f = tmp_path / "prog.py"
    f.write_text("print('hello')", encoding="utf-8")
    return ch, f


@pytest.mark.cards
def test_running_a_program_needs_a_yes(helper, gate):
    ch, f = helper
    with mock.patch.object(ch.subprocess, "run") as run:
        t = answer_when_asked(False)
        out = ch._run_file(f, [], 5)
        t.join(2)
    assert out.startswith("Not run") and not run.called and "prog.py" in gate[0][0]


@pytest.mark.cards
def test_a_yes_lasts_for_the_next_run_of_the_same_file(helper, gate):
    ch, f = helper
    done = SimpleNamespace(stdout="hello", stderr="", returncode=0)
    with mock.patch.object(ch.subprocess, "run", return_value=done) as run:
        t = answer_when_asked(True)
        assert "hello" in ch._run_file(f, [], 5)
        t.join(2)
        assert "hello" in ch._run_file(f, [], 5)
    assert run.call_count == 2 and len(gate) == 1


@pytest.mark.cards
@pytest.mark.parametrize("action", ["run", "auto", "build"])
def test_every_route_to_running_code_is_gated(helper, gate, action):
    ch, f = helper
    with mock.patch.object(ch.subprocess, "run") as run, mock.patch.object(ch, "_detect_intent", return_value="run"), \
            mock.patch.object(ch, "_write", return_value=("print(1)", f)):
        t = answer_when_asked(False)
        out = ch.code_helper({"action": action, "file_path": str(f), "description": "make it"})
        t.join(2)
    assert not run.called and ("Not run" in out or "NOT VERIFIED" in out)


def test_build_that_was_never_run_or_never_finished_is_not_called_working(helper):
    ch, f = helper
    for run_result in ("Not run: nobody allowed it on the confirmation card.", "Timed out after 30s."):
        with mock.patch.object(ch, "_write", return_value=("print(1)", f)), mock.patch.object(ch, "_run_file", return_value=run_result):
            out = ch._build("a tool", "python", "", [], 30)
        assert out.startswith("NOT VERIFIED") and "working" not in out


def test_saving_over_a_file_keeps_the_old_version(helper):
    ch, f = helper
    assert "previous version is kept as" in ch._save_file(f, "print('new')")
    backups = list(f.parent.glob("prog.py.bak-*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "print('hello')" and f.read_text(encoding="utf-8") == "print('new')"
    assert "previous version" not in ch._save_file(f, "print('new')")            # nothing changed: no extra copy


def test_a_cut_off_model_reply_does_not_replace_the_file(tmp_path):
    from actions import code_helper as ch
    f = tmp_path / "big.py"
    original = "def a():\n    return 1\n" * 40
    f.write_text(original, encoding="utf-8")
    with mock.patch.object(ch, "_get_gemini", return_value=SimpleNamespace(generate_content=lambda p: SimpleNamespace(text="def a():"))):
        out = ch._edit_action(str(f), "rename a to b", None)
    assert out.startswith("Could not edit the file safely") and f.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("tool,args,level,runtime_gate", [
    ("code_helper", {"action": "auto"}, 3, False), ("code_helper", {}, 3, False), ("code_helper", {"action": "explain"}, 1, False),
    ("desktop_control", {"action": "task"}, 3, False), ("desktop_control", {"action": "make it pretty"}, 3, False),
    ("desktop_control", {"action": "list"}, 1, False), ("desktop_control", {"action": "organize"}, 2, False),
])
def test_levels_for_tools_that_can_run_code(tool, args, level, runtime_gate):
    assert int(permissions.classify(tool, args)[0]) == level and permissions.needs_runtime_gate(tool, args) is runtime_gate


# ── files ──────────────────────────────────────────────────────────────────
@pytest.fixture
def files(tmp_path, monkeypatch):
    from actions import file_controller as fc
    from core import undo
    undo.clear()
    trash = tmp_path / "_trash"
    trash.mkdir()

    def fake_trash(target: Path) -> str:
        target.rename(trash / target.name)
        return f"Moved to Trash: {target.name}"
    monkeypatch.setattr(fc, "_safe_trash", fake_trash)
    monkeypatch.setattr(fc, "_restore_from_trash", lambda p: ((trash / p.name).rename(p), f"'{p.name}' restored.")[1])
    return fc, tmp_path


@pytest.mark.parametrize("target", ["E:\\", "C:\\", str(Path.home()), str(Path.home() / "Desktop"), r"C:\Windows\System32"])
def test_whole_drives_and_personal_folders_are_never_deleted(files, monkeypatch, target):
    fc, _tmp = files
    touched = mock.Mock(side_effect=AssertionError("must never be reached"))
    monkeypatch.setattr(fc, "_safe_trash", touched)
    out = fc.file_controller({"action": "delete", "path": target})
    assert ("Access denied" in out or "Protected" in out) and not touched.called


def test_nothing_is_written_into_windows(files, monkeypatch):
    fc, _tmp = files
    monkeypatch.setattr(Path, "write_text", mock.Mock(side_effect=AssertionError("must never be reached")))
    assert "Access denied" in fc.file_controller({"action": "create_file", "path": r"C:\Windows", "name": "x.txt", "content": "x"})


def test_create_file_without_a_name_asks_for_one(files):
    fc, tmp = files
    assert "Please specify a file name" in fc.file_controller({"action": "create_file", "path": str(tmp)})


def test_file_round_trip_with_undo(files):
    fc, tmp = files
    do = lambda **kw: fc.file_controller(kw)
    assert "verified" in do(action="create_file", path=str(tmp), name="n.txt", content="alpha")
    assert do(action="read", path=str(tmp), name="n.txt") == "alpha"
    do(action="write", path=str(tmp), name="n.txt", content=" beta", append=True)
    assert "alpha beta" in do(action="read", path=str(tmp), name="n.txt")
    assert "verified" in do(action="rename", path=str(tmp), name="n.txt", new_name="m.txt") and (tmp / "m.txt").exists()
    (tmp / "sub").mkdir()
    assert "verified" in do(action="move", path=str(tmp), name="m.txt", destination=str(tmp / "sub")) and (tmp / "sub" / "m.txt").exists()
    assert "Deleted and verified" in do(action="delete", path=str(tmp / "sub"), name="m.txt") and not (tmp / "sub" / "m.txt").exists()
    from core import undo
    assert "restored" in undo.undo_last() and (tmp / "sub" / "m.txt").exists()
    assert "Not found" in do(action="delete", path=str(tmp), name="ghost.txt")
    assert "Unknown action" in do(action="explode", path=str(tmp))


# ── reminders ──────────────────────────────────────────────────────────────
@pytest.fixture
def reminders(tmp_path, monkeypatch):
    from actions import reminder as rm
    folder = tmp_path / "Tom & Jerry's PC"
    folder.mkdir()
    monkeypatch.setattr(rm, "_scripts_dir", lambda: folder)
    monkeypatch.setattr(rm, "_get_os", lambda: "windows")
    log = {"cmds": [], "xml": [], "query_code": 0}

    def fake_run(cmd, **kw):
        log["cmds"].append(cmd)
        if "/Create" in cmd:
            log["xml"].append(Path(cmd[cmd.index("/XML") + 1]).read_text(encoding="utf-16"))
            return SimpleNamespace(returncode=0, stdout="SUCCESS", stderr="")
        return SimpleNamespace(returncode=log["query_code"], stdout="", stderr="")
    monkeypatch.setattr(rm.subprocess, "run", fake_run)
    return rm, log


FUTURE = {"date": "2099-01-01", "time": "09:00", "message": "Call mum"}


def test_reminder_is_confirmed_with_the_scheduler_before_saying_set(reminders):
    rm, log = reminders
    assert rm.reminder(dict(FUTURE)).startswith("Reminder set for January 01")
    assert any("/Query" in c for c in log["cmds"])
    task = ET.fromstring(log["xml"][0])                      # the folder name contains & and ', and the file is still valid
    assert "Tom & Jerry's PC" in "".join(task.itertext())


def test_reminder_the_scheduler_cannot_find_is_not_called_set(reminders):
    rm, log = reminders
    log["query_code"] = 1
    assert rm.reminder(dict(FUTURE)) == "I couldn't register the reminder with the system scheduler."


def test_two_reminders_for_the_same_minute_do_not_replace_each_other(reminders):
    rm, log = reminders
    rm.reminder(dict(FUTURE))
    rm.reminder({**FUTURE, "message": "Pay rent"})
    names = [c[c.index("/TN") + 1] for c in log["cmds"] if "/Create" in c]
    assert len(set(names)) == 2


@pytest.mark.parametrize("params,word", [({"date": "2099-01-01"}, "both a date and a time"), ({"date": "tomorrow", "time": "9am"}, "couldn't parse"),
                                         ({"date": "2001-01-01", "time": "09:00"}, "already passed"), ({}, "both a date and a time"), (None, "both a date and a time")])
def test_reminder_bad_input(reminders, params, word):
    rm, log = reminders
    assert word in rm.reminder(params) and not log["cmds"]


# ── phone dashboard ────────────────────────────────────────────────────────
@pytest.fixture
def dash(monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from dashboard import server as ds
    monkeypatch.setattr(ds, "_local_ip", lambda: "127.0.0.1")
    d = ds.DashboardServer()
    return ds, d, TestClient(d.app)


def test_dashboard_needs_a_token_everywhere(dash):
    _ds, _d, cl = dash
    assert cl.post("/api/command", json={"text": "open notepad"}).status_code == 401
    assert cl.get("/api/files").status_code == 401 and cl.post("/api/wake").status_code == 401
    assert cl.get("/uploads/a.txt?token=nope").status_code == 401


def test_pairing_key_works_once_and_cannot_escape_the_uploads_folder(dash):
    _ds, d, cl = dash
    key = d.new_key()
    tok = cl.post("/login", json={"pin": key}).json()["token"]
    assert cl.post("/login", json={"pin": key}).status_code == 401
    h = {"Authorization": f"Bearer {tok}"}
    assert cl.post("/api/command", json={"text": "hello"}, headers=h).status_code == 200 and d._command_queue.qsize() == 1
    assert cl.get(f"/uploads/..%5C..%5Cconfig%5Capi_keys.json?token={tok}").status_code == 404
    assert cl.post("/login", json={"pin": d.new_key(expiry_secs=-1)}).status_code == 401


def test_wrong_pairing_keys_are_limited(dash, monkeypatch):
    ds, d, cl = dash
    codes = [cl.post("/login", json={"pin": f"WRONG{i}"}).status_code for i in range(ds.MAX_BAD_KEYS + 3)]
    assert codes[: ds.MAX_BAD_KEYS] == [401] * ds.MAX_BAD_KEYS and set(codes[ds.MAX_BAD_KEYS:]) == {429}
    assert cl.post("/login", json={"pin": d.new_key()}).status_code == 429          # even a right key waits out the lock
    monkeypatch.setattr(ds, "BAD_KEY_WINDOW_SECS", 0.0)
    assert cl.post("/login", json={"pin": d.new_key()}).status_code == 200


def test_login_with_a_broken_body_is_refused_not_crashed(dash):
    _ds, _d, cl = dash
    assert cl.post("/login", content=b"not json", headers={"Content-Type": "application/json"}).status_code == 401
    assert cl.post("/login", json=["a", "list"]).status_code == 401


# ── secrets in the log ─────────────────────────────────────────────────────
@pytest.mark.parametrize("line,secret", [
    ("openai 401: Incorrect API key provided: sk-proj-abcdefghijklmnop1234567890", "abcdefghijklmnop"),
    ("using key AIzaSyA1234567890abcdefghijklmnopqrstuv", "AIzaSyA1234567890"),
    ("Authorization: Bearer abcdefgh12345678", "abcdefgh12345678"),
    ("GET https://x.example/v1?key=supersecretvalue123&x=1", "supersecretvalue123"),
    ('api_key = "deepseek-live-key-0001"', "deepseek-live-key-0001"),
])
def test_keys_never_reach_the_log(line, secret):
    from core.diag_log import redact
    assert secret not in redact(line)


def test_ordinary_lines_are_logged_unchanged():
    from core.diag_log import redact
    line = "[JARVIS] tool open_app finished in 1.2s; task-id sk-1 done"
    assert redact(line) == line


def test_runtime_data_is_kept_out_of_git():
    text = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
    for needed in ("config/api_keys.json", "backups/", "memory/conversation_history.json", "memory/long_term.json", "config/*.bak", "logs/", "memory/tasks/"):
        assert needed in text


# ── models ─────────────────────────────────────────────────────────────────
def test_key_check_keeps_its_client_alive():
    from core import llm_router as router
    from google import genai

    class Models:
        def __init__(self, owner):
            self.owner = weakref.ref(owner)

        def list(self):
            if self.owner() is None:
                raise RuntimeError("Cannot send a request, as the client has been closed.")
            yield SimpleNamespace(name="models/x")

    class Client:
        def __init__(self, api_key):
            self.models = Models(self)

    with mock.patch.object(genai, "Client", Client):
        assert router.check_key("gemini", "AIzaFAKEFAKEFAKEFAKEFAKE1234") == (True, "ok")
    assert router.check_key("gemini", "") == (False, "empty")


# ── PDFs ───────────────────────────────────────────────────────────────────
def test_pdf_reader_output_is_normalised():
    from core import winrt_bridge as wb
    with mock.patch.object(wb, "_WIN", True), mock.patch.object(wb, "_run", return_value='\ufeff{"pages":"only page","count":1}'):
        assert wb.pdf_text("x.pdf") == {"pages": ["only page"], "count": 1, "error": ""}
    with mock.patch.object(wb, "_WIN", True), mock.patch.object(wb, "_run", return_value="garbage"):
        assert wb.pdf_text("x.pdf")["pages"] == []
    with mock.patch.object(wb, "_WIN", True), mock.patch.object(wb, "_run", side_effect=wb.subprocess.TimeoutExpired("ps", 1)):
        assert "too long" in wb.pdf_text("x.pdf")["error"]
    with mock.patch.object(wb, "_WIN", False):
        assert wb.pdf_text("x.pdf")["error"]


def test_pdf_is_read_by_windows_when_no_pdf_library_is_installed(tmp_path):
    from actions import file_processor as fp
    from core import winrt_bridge as wb
    pdf = tmp_path / "notes.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    blocked = {name: None for name in ("pdfplumber", "pypdf", "PyPDF2")}        # as on a PC with none of them
    with mock.patch.dict(sys.modules, blocked), mock.patch.object(wb, "pdf_text", return_value={"pages": ["Chapter 1", "Chapter 2"], "count": 9, "error": ""}):
        out = fp._process_pdf(pdf, "extract_text", {})
    assert "Text extracted" in out and "Read by OCR, first 2 of 9 pages" in out
    assert "Chapter 2" in (tmp_path / "notes_text.txt").read_text(encoding="utf-8")


def test_unreadable_pdf_says_why(tmp_path):
    from actions import file_processor as fp
    from core import winrt_bridge as wb
    pdf = tmp_path / "bad.pdf"
    pdf.write_bytes(b"nope")
    blocked = {name: None for name in ("pdfplumber", "pypdf", "PyPDF2")}
    with mock.patch.dict(sys.modules, blocked), mock.patch.object(wb, "pdf_text", return_value={"pages": [], "count": 0, "error": "it is not a valid PDF"}):
        out = fp._process_pdf(pdf, "summarize", {})
    assert out.startswith("Could not read any text in this PDF") and "not a valid PDF" in out


# ── smaller pieces that had no tests ───────────────────────────────────────
def test_system_status_reports_numbers():
    from actions.system_monitor import get_system_status
    s = get_system_status()
    assert 0 <= s["cpu_percent"] <= 100 and 0 <= s["ram_percent"] <= 100 and s["process_count"] > 0 and s["ram_total_gb"] > 0


def test_undo_stack_order_depth_and_failures():
    from core import undo
    undo.clear()
    assert undo.undo_last().startswith("There is nothing to undo")
    for i in range(undo.MAX_DEPTH + 3):
        undo.push_undo(f"op{i}", lambda i=i: f"r{i}")
    undo.push_undo("ignored", None)
    assert len(undo.history()) == undo.MAX_DEPTH and undo.peek() == f"op{undo.MAX_DEPTH + 2}"
    assert undo.undo_last() == f"Undone: op{undo.MAX_DEPTH + 2}. r{undo.MAX_DEPTH + 2}"
    undo.push_undo("bad", lambda: 1 / 0)
    assert undo.undo_last().startswith("Could not undo 'bad'") and undo.can_undo()
    undo.clear()
    assert not undo.can_undo()


def test_plugins_good_broken_clashing_and_crashing(tmp_path, monkeypatch):
    from core import plugin_loader as pl
    monkeypatch.setattr(pl, "get_plugin_enabled", lambda name: name != "qa_off")
    (tmp_path / "good.py").write_text('PLUGIN = {"name": "qa_echo", "description": "echo", "parameters": {"type": "OBJECT", "properties": {}}}\ndef run(parameters, player=None):\n    return "echo " + parameters.get("t", "")\n', encoding="utf-8")
    (tmp_path / "off.py").write_text('PLUGIN = {"name": "qa_off", "description": "x"}\ndef run(parameters):\n    return "x"\n', encoding="utf-8")
    (tmp_path / "broken.py").write_text("def run(:\n", encoding="utf-8")
    (tmp_path / "clash.py").write_text('PLUGIN = {"name": "open_app", "description": "x"}\ndef run(parameters):\n    return "x"\n', encoding="utf-8")
    (tmp_path / "crash.py").write_text('PLUGIN = {"name": "qa_crash", "description": "x"}\ndef run(parameters):\n    raise ValueError("boom")\n', encoding="utf-8")
    (tmp_path / "_helper.py").write_text("raise SystemExit", encoding="utf-8")
    reg = pl.discover_plugins(tmp_path, {"open_app"}, logger=lambda m: None)
    rows = {r["file"]: r["valid"] for r in reg.list_for_ui()}
    assert rows == {"broken.py": False, "clash.py": False, "crash.py": True, "good.py": True, "off.py": True}
    assert reg.run("qa_echo", {"t": "hi"}) == "echo hi" and "boom" in reg.run("qa_crash", {})
    assert "disabled" in reg.run("qa_off", {}) and "not available" in reg.run("nope", {})
    assert [d["name"] for d in reg.get_tool_declarations()] == ["qa_crash", "qa_echo"]


# ── windows ────────────────────────────────────────────────────────────────
def test_switching_to_a_minimized_window_uses_the_stronger_method():
    from actions import windows_control as wc
    from core import app_driver
    win = SimpleNamespace(hwnd=5, title="Calculator")
    with mock.patch.object(wc.computer_observer, "find_window", return_value=win), mock.patch.object(wc.computer_observer, "activate_window", return_value=False), \
            mock.patch.object(app_driver, "front", return_value=True) as front:
        assert wc.switch_window("calculator") == "Switched to 'Calculator'." and front.call_args[0] == (5,)
    with mock.patch.object(wc.computer_observer, "find_window", return_value=win), mock.patch.object(wc.computer_observer, "activate_window", return_value=False), \
            mock.patch.object(app_driver, "front", return_value=False):
        assert "could not bring to foreground" in wc.switch_window("calculator")
    with mock.patch.object(wc.computer_observer, "find_window", return_value=None):
        assert "not found" in wc.switch_window("nothing")


@pytest.mark.parametrize("action,real_state,expect", [("minimize", 2, "Minimized 'Calc'."), ("minimize", 1, "NOT VERIFIED"), ("maximize", 3, "Maximized 'Calc'."),
                                                      ("maximize", 1, "NOT VERIFIED"), ("restore", 1, "Restored 'Calc' to normal size."), ("explode", 1, "Unknown window state action")])
def test_window_state_is_read_back(monkeypatch, action, real_state, expect):
    import win32gui
    from actions import windows_control as wc
    monkeypatch.setattr(wc.computer_observer, "find_window", lambda t: SimpleNamespace(hwnd=5, title="Calc"))
    monkeypatch.setattr(wc.computer_observer, "activate_window", lambda h: True)
    monkeypatch.setattr(win32gui, "ShowWindow", lambda h, c: None)
    monkeypatch.setattr(win32gui, "GetWindowPlacement", lambda h: (0, real_state, (0, 0), (0, 0), (0, 0, 1, 1)))
    monkeypatch.setattr(wc.time, "sleep", lambda s: None)
    assert expect in wc.set_window_state(action, "Calc")


# ── every tool, checked the same way ───────────────────────────────────────
@pytest.fixture(scope="module")
def all_tools():
    import ast
    from core.action_loader import discover_actions
    root = Path(__file__).resolve().parent.parent
    reg = discover_actions(root / "actions", set(), logger=lambda m: None)
    tree = ast.parse((root / "main.py").read_text(encoding="utf-8"))
    inline = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "TOOL_DECLARATIONS" for t in n.targets))
    return reg, inline


def test_every_tool_has_a_stated_permission_level(all_tools):
    reg, inline = all_tools
    names = set(reg.names()) | {d["name"] for d in inline}
    missing = sorted(n for n in names if n not in permissions._TOOL_LEVEL and n != "email_control")
    assert not missing, f"new tools must be given a level in core/permissions.py: {missing}"
    assert len(names) >= 59


def test_a_call_with_missing_required_values_never_reaches_any_tool(all_tools):
    """For all tools that need something: an empty call, and one with only spaces, stop before the tool's own code."""
    reg, _inline = all_tools
    checked = 0
    for name, rec in reg._actions.items():
        required = rec.parameters.get("required") or []
        needed = [k for k in required if not (name == "send_message" and k == "platform")]
        if not needed:
            continue
        reached = []
        with mock.patch.object(rec, "handler", lambda *a, **k: reached.append(1) or "ran"):
            for args in ({}, {k: "   " for k in needed}):
                res = reg.execute(name, args)
                assert res.status.value == "failed" and res.error_kind.value == "validation", name
        assert not reached, name
        checked += 1
    assert checked >= 28


def test_every_tool_description_and_schema_is_usable(all_tools):
    reg, inline = all_tools
    decls = reg.get_tool_declarations() + inline
    names = [d["name"] for d in decls]
    assert len(names) == len(set(names))
    for d in decls:
        p = d.get("parameters") or {}
        assert len(d.get("description", "")) >= 15, d["name"]
        assert p.get("type") == "OBJECT" and set(p.get("required") or []) <= set(p.get("properties") or {}), d["name"]


# ── started without a console ──────────────────────────────────────────────
def test_log_mirror_answers_like_a_stream_when_there_is_no_console(tmp_path):
    from core import diag_log
    fh = open(tmp_path / "j.log", "a", encoding="utf-8")
    tee = diag_log._Tee(None, fh, threading.Lock())
    assert tee.isatty() is False and tee.writable() and tee.encoding == "utf-8" and tee.closed is False
    assert tee.write("hello sk-abcdefghijklmnopqrstuv\n") == len("hello sk-abcdefghijklmnopqrstuv\n")
    tee.flush()
    fh.close()
    logged = (tmp_path / "j.log").read_text(encoding="utf-8")
    assert "hello" in logged and "abcdefghijklmnop" not in logged


def test_dashboard_web_server_can_be_set_up_without_a_console(tmp_path, monkeypatch):
    """The exact failure from the log: uvicorn asks sys.stderr.isatty() while configuring; with no console that raised."""
    uvicorn = pytest.importorskip("uvicorn")
    from core import diag_log
    fh = open(tmp_path / "j.log", "a", encoding="utf-8")
    lock = threading.Lock()
    monkeypatch.setattr(sys, "stdout", diag_log._Tee(None, fh, lock))
    monkeypatch.setattr(sys, "stderr", diag_log._Tee(None, fh, lock))
    try:
        cfg = uvicorn.Config(app=lambda scope, receive, send: None, host="127.0.0.1", port=0, log_level="warning")
        assert cfg.log_level == "warning"
    finally:
        monkeypatch.undo()
        fh.close()


# ── file processor ─────────────────────────────────────────────────────────
@pytest.fixture
def fproc(tmp_path):
    from actions import code_helper as ch, file_processor as fp
    ch._run_ok.clear()
    return fp, tmp_path


def test_text_in_a_picture_is_read_on_this_pc_without_any_model(fproc):
    from PIL import Image
    from core import screen_reader
    fp, tmp = fproc
    pic = tmp / "scan.png"
    Image.new("RGB", (60, 30), "white").save(pic)
    lines = [SimpleNamespace(text="Invoice total 4521"), SimpleNamespace(text="Thank you")]
    with mock.patch.object(screen_reader, "ocr_image", return_value=lines), mock.patch.object(fp, "_gemini_client", side_effect=AssertionError("no model needed")):
        assert fp.file_processor({"file_path": str(pic), "action": "ocr"}) == "Invoice total 4521\nThank you"


def test_describing_a_picture_follows_the_provider_order(fproc):
    from PIL import Image
    from core import llm_router as router
    fp, tmp = fproc
    pic = tmp / "cat.png"
    Image.new("RGB", (60, 30), "white").save(pic)
    with mock.patch.object(router, "ask", return_value="A white rectangle.") as ask:
        assert fp.file_processor({"file_path": str(pic), "action": "describe"}) == "A white rectangle."
    data, mime = ask.call_args.kwargs["images"][0]
    assert mime == "image/png" and data[:4] == b"\x89PNG"


def test_csv_works_without_pandas(fproc):
    fp, tmp = fproc
    f = tmp / "t.csv"
    f.write_text("name,score\nAsha,91\nRavi,78\nMeera,84\n", encoding="utf-8")
    with mock.patch.dict(sys.modules, {"pandas": None}):
        stats = fp.file_processor({"file_path": str(f), "action": "stats"})
        info = fp.file_processor({"file_path": str(f), "action": "info"})
        other = fp.file_processor({"file_path": str(f), "action": "convert"})
    assert "score: count 3, min 78, max 91, mean 84.33" in stats and "name: 3 values, 3 different" in stats
    assert "Rows: 3, Columns: 2" in info and "needs pandas" in other


@pytest.mark.cards
def test_file_processor_cannot_run_a_program_without_a_yes(fproc, gate):
    fp, tmp = fproc
    f = tmp / "p.py"
    f.write_text("print(1)", encoding="utf-8")
    with mock.patch.object(fp.subprocess, "run") as run:
        t = answer_when_asked(False)
        out = fp.file_processor({"file_path": str(f), "action": "run"})
        t.join(2)
    assert out.startswith("Not run") and not run.called
    assert int(permissions.classify("file_processor", {"action": "run"})[0]) == 3 and not permissions.needs_runtime_gate("file_processor", {"action": "run"})


def test_word_count_counts_lines(fproc):
    fp, tmp = fproc
    f = tmp / "n.txt"
    f.write_text("one two\nthree", encoding="utf-8")
    assert fp.file_processor({"file_path": str(f), "action": "word_count"}) == "Word count: 3 words, 13 characters, 2 lines."
    assert "File not found" in fp.file_processor({"file_path": str(tmp / "none.txt"), "action": "summarize"})
    assert fp.file_processor({}) == "No file path provided."


# ── YouTube ────────────────────────────────────────────────────────────────
def test_transcripts_work_with_the_new_shape_of_the_library():
    from actions import youtube_video as yt

    class NewApi:                                           # youtube-transcript-api 1.x: an object with fetch / list
        def fetch(self, video_id, languages=None):
            return [SimpleNamespace(text="hello"), SimpleNamespace(text="world")]

        def list(self, video_id):
            return []

    with mock.patch.object(yt, "_TRANSCRIPT_OK", True), mock.patch.object(yt, "YouTubeTranscriptApi", NewApi, create=True):
        assert yt._get_transcript("abc") == "hello world"


def test_transcripts_fall_back_to_any_language_and_still_work_with_the_old_shape():
    from actions import youtube_video as yt

    class NewApiNoPreferred:
        def fetch(self, video_id, languages=None):
            raise RuntimeError("no transcript in those languages")

        def list(self, video_id):
            return [SimpleNamespace(fetch=lambda: [{"text": "namaste"}])]

    with mock.patch.object(yt, "_TRANSCRIPT_OK", True), mock.patch.object(yt, "YouTubeTranscriptApi", NewApiNoPreferred, create=True):
        assert yt._get_transcript("abc") == "namaste"

    listing = mock.MagicMock()
    listing.find_manually_created_transcript.return_value = SimpleNamespace(fetch=lambda: [{"text": "old"}, {"text": "api"}])
    OldApi = SimpleNamespace(list_transcripts=lambda vid: listing)
    with mock.patch.object(yt, "_TRANSCRIPT_OK", True), mock.patch.object(yt, "YouTubeTranscriptApi", OldApi, create=True):
        assert yt._get_transcript("abc") == "old api"


def test_summarize_uses_the_link_it_was_given_and_never_opens_a_window():
    from actions import youtube_video as yt
    with mock.patch.object(yt, "_TRANSCRIPT_OK", True), mock.patch.object(yt, "_ask_for_url", side_effect=AssertionError("no pop-up")), \
            mock.patch.object(yt, "_get_transcript", return_value="words " * 50), mock.patch.object(yt, "_summarize_with_gemini", return_value="A summary."):
        assert yt.youtube_video({"action": "summarize", "url": "https://youtu.be/dQw4w9WgXcQ"}) == "A summary."
        assert "[ASK_USER]" in yt.youtube_video({"action": "summarize"})
        assert "[ASK_USER]" in yt.youtube_video({"action": "get_info"})
        with mock.patch.object(yt, "_scrape_first_video_url", return_value="https://www.youtube.com/watch?v=dQw4w9WgXcQ") as find:
            assert yt.youtube_video({"action": "summarize", "query": "that famous song"}) == "A summary."
            assert find.call_args[0] == ("that famous song",)


def test_video_with_no_transcript_is_said_plainly():
    from actions import youtube_video as yt
    with mock.patch.object(yt, "_TRANSCRIPT_OK", True), mock.patch.object(yt, "_get_transcript", return_value=None):
        assert "couldn't retrieve a transcript" in yt.youtube_video({"action": "summarize", "url": "https://youtu.be/dQw4w9WgXcQ"})
    assert "Unknown YouTube action" in yt.youtube_video({"action": "explode"})


def test_csv_reads_when_pandas_is_installed(fproc):
    pytest.importorskip("pandas")
    fp, tmp = fproc
    f = tmp / "t.csv"
    f.write_text("name,score\nAsha,91\nRavi,78\n", encoding="utf-8")
    assert "Rows: 2, Columns: 2" in fp.file_processor({"file_path": str(f), "action": "info"})
    assert "score" in fp.file_processor({"file_path": str(f), "action": "stats"})
