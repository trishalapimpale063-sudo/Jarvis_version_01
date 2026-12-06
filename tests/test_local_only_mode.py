"""WP-007: the operating-mode contract. In local_only nothing leaves this PC; cloud mode is unchanged.

No test here reaches the network or opens a browser: in local_only the audit hook refuses before any packet is sent, and
hand-offs (browser, shell, child processes) are checked by calling the hook directly instead of triggering them."""
import asyncio
import socket
import sys
import threading
import time
import types
from types import SimpleNamespace
from unittest import mock

import pytest
import requests

from core import egress


@pytest.fixture
def local_only(monkeypatch):
    egress.install()
    monkeypatch.setattr(egress, "_mode", egress.LOCAL_ONLY)
    monkeypatch.setattr(egress, "_allowed_ips", frozenset())
    monkeypatch.setattr(egress, "_allowed_endpoints", frozenset({("127.0.0.1", 11434), ("::1", 11434)}))
    monkeypatch.setattr(egress, "_allowed_tools", frozenset())
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    egress.blocked.clear()
    yield egress.blocked
    egress.blocked.clear()


# ── layer 2: the audit hook ──────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("host", ["generativelanguage.googleapis.com", "api.openai.com", "api.deepseek.com",
                                  "api.anthropic.com", "8.8.8.8", "192.168.1.20", "2001:4860:4860::8888",
                                  "::ffff:8.8.8.8", "printer.localhost"])
def test_dns_and_connections_to_other_hosts_are_refused(local_only, host):
    with pytest.raises(egress.EgressBlocked):
        socket.getaddrinfo(host, 443)
    assert local_only[-1][0] == "socket.getaddrinfo"


def test_a_raw_connect_to_an_ip_literal_is_refused_before_it_is_attempted(local_only):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        with pytest.raises(egress.EgressBlocked):
            s.connect(("8.8.8.8", 53))
    assert local_only[-1] == ("socket.connect", "8.8.8.8:53")


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "127.5.6.7", "::ffff:127.0.0.1"])
def test_ollama_on_loopback_stays_reachable(local_only, host):
    socket.getaddrinfo(host, 11434)
    assert not local_only


def test_other_loopback_services_are_refused_because_they_may_forward(local_only):
    """OmniRoute (20128), Clash (7890), Fiddler (8888): they listen on this PC but forward to the internet."""
    for port in (20128, 7890, 8888):
        with pytest.raises(egress.EgressBlocked):
            socket.getaddrinfo("127.0.0.1", port)
    assert [t for _, t in local_only] == ["127.0.0.1:20128", "127.0.0.1:7890", "127.0.0.1:8888"]


def test_a_loopback_proxy_cannot_carry_requests_out(local_only, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")              # e.g. Clash or a system proxy
    t = time.monotonic()
    with pytest.raises(requests.ConnectionError):
        requests.get("https://api.openai.com/v1/models", timeout=5)
    assert time.monotonic() - t < 2
    assert any(target == "127.0.0.1:7890" for _, target in local_only)    # refused by the hook, not just unreachable


def test_ports_this_process_listens_on_stay_reachable(local_only):
    """asyncio's internal socket pair and the app's own servers connect to themselves over loopback."""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    accepted = []
    threading.Thread(target=lambda: accepted.append(server.accept()), daemon=True).start()
    with socket.create_connection(("127.0.0.1", port), timeout=2):
        pass
    server.close()
    assert asyncio.run(asyncio.sleep(0, result="loop works")) == "loop works"
    assert not local_only


def test_the_owner_can_allow_a_named_local_inference_server(local_only, monkeypatch):
    monkeypatch.setattr(egress, "_allowed_ips", frozenset({"192.168.1.20"}))
    monkeypatch.setattr(egress, "_allowed_endpoints", egress._allowed_endpoints | {("127.0.0.1", 1234)})
    socket.getaddrinfo("192.168.1.20", 8000)
    socket.getaddrinfo("127.0.0.1", 1234)                                     # e.g. LM Studio, named explicitly
    assert not local_only


@pytest.mark.parametrize("entry, expected", [("192.168.1.20", ("192.168.1.20", None)), ("192.168.1.20:8000", ("192.168.1.20", 8000)),
                                             ("[::1]:1234", ("::1", 1234)), ("nas.local", (None, None)),
                                             ("1.2.3.4:99999", (None, None))])
def test_allow_list_entries_must_be_addresses(entry, expected):
    assert egress._split_entry(entry) == expected


def test_an_http_library_fails_fast_through_its_normal_error_path(local_only):
    t = time.monotonic()
    with pytest.raises(requests.ConnectionError):
        requests.get("https://api.openai.com/v1/models", timeout=5)
    assert time.monotonic() - t < 2 and local_only


@pytest.mark.parametrize("event, args", [
    ("webbrowser.open", ("https://www.google.com/search?q=weather in Paris",)),
    ("webbrowser.open", ("www.youtube.com",)),
    ("os.startfile", ("https://mail.google.com", "open")),
    ("os.startfile", ("mailto:someone@example.com",)),
    ("subprocess.Popen", ("pip", ["pip", "install", "openwakeword"], None, None)),
    ("subprocess.Popen", (sys.executable, [sys.executable, "-m", "pip", "install", "x"], None, None)),
    ("subprocess.Popen", ("curl", ["curl", "https://example.com"], None, None)),
    ("subprocess.Popen", ("powershell", ["powershell", "-c", "Invoke-WebRequest https://example.com"], None, None)),
    ("subprocess.Popen", ("git", ["git", "clone", "https://github.com/x/y"], None, None)),
])
def test_hand_offs_that_would_reach_the_internet_are_refused(local_only, event, args):
    with pytest.raises(egress.EgressBlocked):
        egress._audit(event, args)


@pytest.mark.parametrize("event, args", [
    ("webbrowser.open", ("file:///C:/Users/x/report.html",)),
    ("webbrowser.open", ("http://127.0.0.1:8000/",)),
    ("os.startfile", (r"C:\Users\x\notes.txt", "open")),
    ("subprocess.Popen", (sys.executable, [sys.executable, "-I", "-S", "worker.py"], None, None)),
    ("subprocess.Popen", ("git", ["git", "status"], None, None)),
    ("subprocess.Popen", ("powershell", ["powershell", "-c", "Get-NetConnectionProfile"], None, None)),
])
def test_local_hand_offs_still_work(local_only, event, args):
    assert egress._audit(event, args) is None


def test_cloud_mode_does_not_interfere(monkeypatch):
    egress.install()
    monkeypatch.setattr(egress, "_mode", egress.CLOUD)
    egress.blocked.clear()
    assert egress._audit("socket.getaddrinfo", ("api.openai.com", 443, 0, 0, 0)) is None
    assert egress._audit("socket.connect", (None, ("8.8.8.8", 53))) is None
    assert egress._audit("webbrowser.open", ("https://example.com",)) is None
    assert egress.tool_refusal("web_search") is None
    assert not egress.blocked


# ── settings: fail closed ────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("settings, status, expected", [
    ({"ai_mode": "cloud"}, "ok", "cloud"), ({"ai_mode": "CLOUD "}, "ok", "cloud"), ({"ai_mode": "local_only"}, "ok", "local_only"),
    ({"ai_mode": "hybrid"}, "ok", "local_only"), ({"ai_mode": "clodu"}, "ok", "local_only"), ({"ai_mode": 42}, "ok", "local_only"),
    ({}, "ok", "cloud"), ({}, "missing", "cloud"), ({}, "lost", "local_only"),
])
def test_settings_fail_closed(monkeypatch, settings, status, expected):
    monkeypatch.setattr(egress, "_read_settings", lambda: (settings, status))
    monkeypatch.setattr(egress, "_mode", None)
    egress._load()
    assert egress._mode == expected
    monkeypatch.setattr(egress, "_mode", egress.CLOUD)


# ── layer 1: features ────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("tool", sorted(egress.NETWORK_TOOLS))
def test_tools_that_need_the_internet_are_refused_before_they_run(local_only, tool):
    from core.tool_runtime import invoke
    ran = []
    result = invoke(tool, {}, lambda p: ran.append(p) or "done")
    assert not result.ok and "local-only" in result.as_text().lower() and ran == []


def test_the_owner_can_permit_a_named_tool_and_local_tools_are_untouched(local_only, monkeypatch):
    monkeypatch.setattr(egress, "_allowed_tools", frozenset({"send_message"}))
    assert egress.tool_refusal("send_message") is None
    assert egress.tool_refusal("web_search") is not None
    assert egress.tool_refusal("system_status") is None and egress.tool_refusal("file_controller") is None


def test_native_search_clients_are_never_constructed(local_only, monkeypatch):
    """duckduckgo_search uses a Rust HTTP client that raises no audit events, so the search refuses first."""
    made = []
    fake = types.ModuleType("ddgs")
    fake.DDGS = lambda *a, **k: made.append(1)
    monkeypatch.setitem(sys.modules, "ddgs", fake)
    monkeypatch.setitem(sys.modules, "duckduckgo_search", fake)
    from actions import web_search
    assert web_search._ddg_search("my private question") == [] and made == []
    assert ("feature", "DuckDuckGo search") in local_only


# ── layer 3 and the user-visible paths ───────────────────────────────────────────────────────────────────────────
def test_the_text_brain_says_why_and_never_tries_a_provider(local_only, monkeypatch):
    from core import llm_router
    monkeypatch.setattr(llm_router, "available", lambda: ["gemini", "openai", "deepseek"])
    with pytest.raises(llm_router.LocalOnlyError) as err:
        llm_router.chat([{"role": "user", "content": "write a short poem about rain"}])
    assert "local-only" in str(err.value).lower() and isinstance(err.value, llm_router.NoProviderError)
    assert not local_only
    from core.brain import friendly_error
    assert "local-only" in friendly_error(err.value).lower()


def test_cloud_voice_stays_off_and_says_so(local_only, monkeypatch):
    import main
    j = main.JarvisLive.__new__(main.JarvisLive)
    logs, states = [], []
    j.ui = SimpleNamespace(write_log=logs.append, set_connection_status=states.append)
    j._ever_connected = False
    j._resume_handle = None
    monkeypatch.setattr(main.genai, "Client", mock.Mock(side_effect=AssertionError("must not create a cloud client")))
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(asyncio.wait_for(j._run_gemini_session_supervisor(), timeout=0.5))
    assert any("local-only" in line.lower() for line in logs) and "offline" in states
    assert not local_only


def test_no_path_falls_back_to_the_cloud_voice_model(local_only, monkeypatch):
    from core import brain as brain_mod
    asked = []
    b = brain_mod.Brain(bus=mock.MagicMock(), ui=mock.MagicMock())
    b.live_answer = lambda text, sink: asked.append(text) or "from the cloud voice model"
    assert b._ask_live("anything", mock.MagicMock()) is None and asked == []
    monkeypatch.setattr(brain_mod, "looks_hard", lambda text: False)
    reply = b.handle("write a short poem about rain", source="popup", speak=False)
    assert "local-only" in reply.lower() and asked == [] and not local_only


def test_the_command_center_online_research_is_refused_with_a_reason(local_only):
    from core.prime.desktop import consult
    from core.prime.sdk import AgentContext
    reply = asyncio.run(consult("Find recent papers on battery recycling", threading.Event(), agent="oracle",
                                scope=AgentContext("oracle", online=True)))
    assert reply and "local-only" in reply.lower() and not local_only


def test_the_runtime_never_grants_online_research_in_local_only(local_only):
    from core.prime.router import Route
    from core.prime.runtime import Coordinator
    from core.prime.sdk import AgentContext
    with pytest.raises(ValueError, match="(?i)local-only"):
        asyncio.run(Coordinator().run(Route("C", ("oracle",), "recent battery recycling papers"),
                                      scopes=[AgentContext("oracle", online=True)]))


def test_the_cli_refuses_online_research_cleanly(local_only, monkeypatch, capsys):
    from core.prime import cli
    started = []
    monkeypatch.setattr(cli, "Coordinator", lambda: SimpleNamespace(run=lambda *a, **k: started.append(1)))
    assert cli.main(["ask", "recent battery recycling papers", "--agent", "oracle", "--online"]) == 2
    err = capsys.readouterr().err
    assert "local-only" in err.lower() and "Traceback" not in err and not started


def test_the_gemini_sdk_redirect_to_omniroute_is_refused(local_only, monkeypatch):
    from core import omniroute
    sent = []
    monkeypatch.setattr(omniroute, "settings", lambda: {"enabled": True, "api_key": "synthetic-test-value",
                                                        "url": "http://127.0.0.1:20128/v1", "model": "auto", "timeout": 5})
    monkeypatch.setattr(omniroute, "completion", lambda *a, **k: sent.append(a) or {})
    with pytest.raises(omniroute.OmniRouteError, match="(?i)local-only"):
        omniroute._try_route("summarise this private file", None)
    assert sent == [] and not local_only


def test_the_prime_omniroute_gateway_is_refused_but_local_ollama_is_not(local_only):
    from core.prime.gateway import LocalGateway, OmniGateway
    from core.prime.sdk import TaskStop
    with pytest.raises(TaskStop) as stop:
        OmniGateway("some-cloud-model", 0, 0).settings()
    assert "local-only" in str(stop.value).lower() or "local-only" in str(getattr(stop.value, "args", "")).lower()
    assert LocalGateway("llama3").settings()["url"].startswith("http://127.0.0.1:11434")


# ── after the second review: names must be real, app links are hand-offs too ────────────────────────────────────
def test_every_refused_tool_name_is_a_registered_tool():
    """A misspelled entry silently refuses nothing (it was "media_player" while the tool is "play_media")."""
    import re
    from pathlib import Path
    root = Path(egress.__file__).resolve().parents[1]
    registered = set()
    for f in (root / "actions").glob("*.py"):
        registered |= set(re.findall(r'"name":\s*"([a-z_]+)"', f.read_text(encoding="utf-8", errors="ignore")))
    assert egress.NETWORK_TOOLS <= registered, sorted(egress.NETWORK_TOOLS - registered)


@pytest.mark.parametrize("target", ["spotify:search:Believer", "whatsapp://send?text=hello", "msteams:/l/chat",
                                    "tg://resolve?domain=x", r"C:\Users\x\Desktop\news.url", "zoommtg://zoom.us/join"])
def test_app_links_and_internet_shortcuts_are_hand_offs(local_only, target):
    with pytest.raises(egress.EgressBlocked):
        egress._audit("os.startfile", (target,))


@pytest.mark.parametrize("target", ["ms-settings:bluetooth", r"C:\Users\x\Music\song.mp3", "shell:Downloads",
                                    "file:///C:/Users/x/a.html"])
def test_local_windows_targets_still_open(local_only, target):
    assert egress._audit("os.startfile", (target,)) is None
