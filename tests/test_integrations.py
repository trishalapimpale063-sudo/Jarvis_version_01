"""
Universal Integration Manager (integrations/) and the Claude provider (core/providers/anthropic_provider.py).

Every outside service is mocked: no real account, message, e-mail or API call. Connector unit tests use an ephemeral
encryption shim. Native DPAPI is tested separately and explicitly skipped when unavailable. The loopback OAuth redirect
on 127.0.0.1 and the tiny MCP server started from tests/fixtures are real.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from integrations import base_connector as bc
from integrations import oauth_manager as oauth
from integrations.credential_vault import CredentialVault, redact
from integrations.integration_registry import IntegrationRegistry

FIX = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(autouse=True)
def isolated_encryption(request, monkeypatch):
    if request.node.name == "test_vault_encrypts_and_redacts":
        return
    from cryptography.fernet import Fernet
    from integrations import credential_vault
    cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr(credential_vault, "_protect", cipher.encrypt)
    monkeypatch.setattr(credential_vault, "_unprotect", cipher.decrypt)


class Resp:
    def __init__(self, status=200, body=None, headers=None, lines=None):
        self.status_code, self._body = status, body if body is not None else {}
        self.headers = {"content-type": "application/json", "Content-Type": "application/json", **(headers or {})}
        self.text = json.dumps(self._body)
        self._lines = lines

    def json(self):
        return self._body

    def iter_lines(self, decode_unicode=True):
        return iter(self._lines or [])


@pytest.fixture
def reg(tmp_path):
    from integrations.connectors import github, gmail, outlook, telegram, whatsapp_business, whatsapp_desktop
    classes = [gmail.GmailConnector, outlook.OutlookDesktopConnector, outlook.OutlookGraphConnector, telegram.TelegramBotConnector,
               github.GitHubConnector, whatsapp_business.WhatsAppBusinessConnector, whatsapp_desktop.WhatsAppDesktopConnector]
    return IntegrationRegistry(tmp_path / "integrations.json", CredentialVault(tmp_path / "vault"), connector_classes=classes,
                               reserved=lambda: {"send_message", "search_email", "send_email"}, log=lambda m: None)


@pytest.fixture
def cards(monkeypatch):
    """Bind the confirmation card to a fake screen. Returns the list of shown cards."""
    from core import confirm
    shown = []
    monkeypatch.setattr(confirm, "asks", lambda: False)                 # the user's "no cards" setting stays as it is
    confirm.bind(lambda t, d: shown.append((t, d)), lambda: None)
    yield shown
    confirm.bind(None, None)
    confirm._pending = None
    confirm._waiting.clear()


# ═════════════════════════════════════════════════════════════════════════════
#  Vault, OAuth
# ═════════════════════════════════════════════════════════════════════════════
def test_vault_encrypts_and_redacts(tmp_path):
    from integrations import credential_vault
    try:
        blob = credential_vault._protect(b"test-only DPAPI probe")
    except Exception as exc:
        pytest.skip(f"Native Windows DPAPI unavailable in this test environment: {type(exc).__name__}")
    assert credential_vault._unprotect(blob) == b"test-only DPAPI probe"
    v = CredentialVault(tmp_path / "v")
    v.put("gmail", {"refresh_token": "1//super-secret-refresh-token", "client_secret": "GOCSPX-abcdefgh"})
    raw = (tmp_path / "v" / "gmail.bin").read_bytes()
    assert b"super-secret" not in raw and b"GOCSPX" not in raw                     # really encrypted
    assert CredentialVault(tmp_path / "v").get("gmail")["client_secret"] == "GOCSPX-abcdefgh"
    import integrations.credential_vault as cvmod
    cvmod.VAULT._known["x"] = {"t": "1//super-secret-refresh-token"}
    assert "super-secret" not in redact("token 1//super-secret-refresh-token failed")
    assert "ghp_" not in redact("ghp_abcdefghijklmnopqrstuvwxyz0123")
    assert v.delete("gmail") and v.get("gmail") == {}
    with pytest.raises(Exception):
        v.put("../evil", {})


class _ForeignKey(Exception):
    """Shaped like pywintypes.error for DPAPI NTE_BAD_KEY_STATE (file from another PC or Windows account)."""
    winerror = -2146893813

    def __init__(self):
        super().__init__(-2146893813, "CryptUnprotectData", "Key not valid for use in specified state.")


def test_secrets_from_another_pc_are_set_aside_so_the_connector_can_reconnect(tmp_path, monkeypatch):
    from integrations import credential_vault
    v = CredentialVault(tmp_path / "v")
    v.put("jarvis-anywhere", {"id": "old-laptop", "token": "old-laptop-token-123"})
    original = (tmp_path / "v" / "jarvis-anywhere.bin").read_bytes()

    def foreign(_blob):
        raise _ForeignKey()
    monkeypatch.setattr(credential_vault, "_unprotect", foreign)
    assert v.get("jarvis-anywhere") == {}                                    # not connected, instead of an endless error
    assert not (tmp_path / "v" / "jarvis-anywhere.bin").exists()
    kept = list((tmp_path / "v").glob("jarvis-anywhere.bin.unreadable-*"))
    assert len(kept) == 1 and kept[0].read_bytes() == original              # moved aside, never deleted
    assert v.get("jarvis-anywhere") == {}                                    # stays quiet afterwards
    v.put("jarvis-anywhere", {"id": "new-laptop"})                           # and a fresh pairing can be saved
    assert (tmp_path / "v" / "jarvis-anywhere.bin").exists()


def test_other_decryption_failures_still_raise_and_keep_the_file(tmp_path, monkeypatch):
    from integrations import credential_vault
    from integrations.credential_vault import VaultError
    v = CredentialVault(tmp_path / "v")
    v.put("gmail", {"refresh_token": "1//keep-me-please"})

    def damaged(_blob):
        raise ValueError("damaged data")
    monkeypatch.setattr(credential_vault, "_unprotect", damaged)
    with pytest.raises(VaultError):
        v.get("gmail")
    assert (tmp_path / "v" / "gmail.bin").exists()
    assert not list((tmp_path / "v").glob("*.unreadable-*"))


def test_encryption_failure_never_writes_plaintext(tmp_path, monkeypatch):
    from integrations import credential_vault
    def unavailable(data):
        raise RuntimeError("DPAPI unavailable")
    monkeypatch.setattr(credential_vault, "_protect", unavailable)
    vault = CredentialVault(tmp_path / "vault")
    with pytest.raises(RuntimeError, match="DPAPI unavailable"):
        vault.put("gmail", {"refresh_token": "test-only-secret"})
    assert not vault.dir.exists()


def _browser_redirect(state_override=None):
    def open_browser(url):
        q = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&"))
        redirect = urllib.request.unquote(q["redirect_uri"])
        state = state_override or q["state"]
        assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) >= 43
        threading.Timer(0.2, lambda: urllib.request.urlopen(f"{redirect}?state={state}&code=AUTHCODE", timeout=5)).start()
    return open_browser


def test_oauth_pkce_state_and_token_exchange(monkeypatch):
    sent = {}

    def post(url, data=None, timeout=None):
        sent.update(data)
        return Resp(200, {"access_token": "ya29.access", "refresh_token": "1//refresh", "expires_in": 3599,
                          "scope": "https://www.googleapis.com/auth/gmail.readonly"})
    monkeypatch.setattr(oauth.requests, "post", post)
    tok = oauth.authorize(oauth.GOOGLE, "cid", ["https://www.googleapis.com/auth/gmail.readonly"], client_secret="sec",
                          open_browser=_browser_redirect(), timeout=10)
    assert tok["access_token"] == "ya29.access" and tok["refresh_token"] == "1//refresh"
    assert sent["code"] == "AUTHCODE" and sent["code_verifier"] and sent["grant_type"] == "authorization_code"
    with pytest.raises(oauth.OAuthError, match="state"):                         # a forged redirect is refused
        oauth.authorize(oauth.GOOGLE, "cid", ["s"], open_browser=_browser_redirect("forged"), timeout=10)


def test_oauth_refresh_before_expiry(monkeypatch):
    monkeypatch.setattr(oauth.requests, "post", lambda url, data=None, timeout=None: Resp(200, {"access_token": "new", "expires_in": 3600}))
    saved = []
    old = {"access_token": "old", "refresh_token": "1//r", "expires_at": time.time() + 10, "scope": "a"}
    new = oauth.fresh(oauth.GOOGLE, "cid", old, save=saved.append)
    assert new["access_token"] == "new" and new["refresh_token"] == "1//r" and saved
    still = {"access_token": "ok", "expires_at": time.time() + 3000}
    assert oauth.fresh(oauth.GOOGLE, "cid", still) is still


# ═════════════════════════════════════════════════════════════════════════════
#  Registry: honest status, only live tools reach the models
# ═════════════════════════════════════════════════════════════════════════════
def test_nothing_is_connected_or_offered_until_tested(reg):
    assert reg.get_tool_declarations() == []
    rows = {r["id"]: r for r in reg.list_for_ui()}
    assert rows["gmail"]["status"] == bc.NOT_CONFIGURED and rows["github"]["status"] == bc.NOT_CONFIGURED
    assert {"gmail", "outlook_graph", "telegram_bot", "github", "whatsapp_business", "whatsapp_desktop", "outlook_desktop"} <= set(rows)
    assert all(r["category"] in bc.CATEGORIES for r in rows.values())


def test_github_connect_tools_and_disconnect(reg, monkeypatch, cards):
    import integrations.connectors.github as gh
    calls = []

    def request(method, url, headers=None, timeout=None, **kw):
        calls.append((method, url))
        if url.endswith("/user"):
            return Resp(200 if headers["Authorization"] == "Bearer ghp_goodtokengoodtokengoodtoken12" else 401,
                        {"login": "octo"} if "good" in headers["Authorization"] else {"message": "Bad credentials"})
        if url.endswith("/issues") and method == "GET":
            return Resp(200, [{"number": 7, "title": "Bug", "state": "open"}])
        if url.endswith("/issues") and method == "POST":
            return Resp(201, {"number": 8, "html_url": "https://github.com/o/r/issues/8"})
        return Resp(404)
    monkeypatch.setattr(gh.requests, "request", request)
    ok, msg = reg.connect("github", {"token": "ghp_badtokenbadtokenbadtokenbad12"})
    assert not ok and "401" in msg and reg.get_tool_declarations() == []                # a wrong token never shows CONNECTED
    assert "ghp_bad" not in msg
    ok, msg = reg.connect("github", {"token": "ghp_goodtokengoodtokengoodtoken12"})
    assert ok and "octo" in msg and reg.status("github") == bc.CONNECTED
    names = {d["name"] for d in reg.get_tool_declarations()}
    assert {"github_list_issues", "github_create_issue"} <= names
    assert "Bug" in reg.run("github_list_issues", {"repo": "o/r"})
    out = reg.run("github_create_issue", {"repo": "o/r", "title": "New"})
    assert "[CONFIRMATION_PENDING]" in out and cards and not any(m == "POST" for m, _ in calls)   # waits for the user
    assert "Disconnected" in reg.disconnect("github").title() or "disconnected" in reg.disconnect("github")
    assert reg.get_tool_declarations() == [] and reg.vault.get("github") == {}


def test_gmail_readonly_first_then_send_needs_scope_and_confirmation(reg, monkeypatch, cards):
    import integrations.connectors.gmail as gm
    monkeypatch.setattr(oauth, "authorize", lambda prov, cid, scopes, **kw: {
        "access_token": "ya29.x", "refresh_token": "1//r", "expires_at": time.time() + 3600, "scope": " ".join(scopes)})
    asked = []
    real_auth = oauth.authorize
    monkeypatch.setattr(oauth, "authorize", lambda prov, cid, scopes, **kw: asked.append(list(scopes)) or real_auth(prov, cid, scopes, **kw))
    sent = []

    def request(method, url, headers=None, timeout=None, **kw):
        if url.endswith("/profile"):
            return Resp(200, {"emailAddress": "someone@gmail.com", "messagesTotal": 42})
        if url.endswith("/messages") and method == "GET":
            return Resp(200, {"messages": [{"id": "m1"}]})
        if "/messages/m1" in url:
            return Resp(200, {"id": "m1", "payload": {"headers": [{"name": "From", "value": "a@b.c"}, {"name": "Subject", "value": "Hi"}]}})
        if url.endswith("/messages/send"):
            sent.append(kw.get("json"))
            return Resp(200, {"id": "s1"})
        if url.endswith("/drafts"):
            return Resp(200, {"id": "d1"})
        return Resp(404)
    monkeypatch.setattr(gm.requests, "request", request)
    ok, msg = reg.connect("gmail", {"client_id": "cid.apps.googleusercontent.com", "client_secret": "GOCSPX-x"})
    assert ok and "so…@gmail.com" in msg and asked == [[gm.SCOPE_READ]]                 # read-only at first
    names = {d["name"] for d in reg.get_tool_declarations()}
    assert "gmail_search" in names and "gmail_send" not in names and "gmail_trash" not in names
    assert "Hi" in reg.run("gmail_search", {"query": "is:unread"})
    ok, _ = reg.connectors["gmail"].enable_feature("send")
    assert ok and gm.SCOPE_COMPOSE in asked[-1]                                         # write scope asked separately
    assert "gmail_send" in reg.names()
    out = reg.run("gmail_send", {"to": "x@example.com", "subject": "s", "body": "b"})
    assert "[CONFIRMATION_PENDING]" in out and sent == [] and cards                    # never sent without a yes


def test_outlook_graph_and_com_detection(reg, monkeypatch):
    import integrations.connectors.outlook as ol
    monkeypatch.setattr(oauth, "authorize", lambda prov, cid, scopes, **kw: {
        "access_token": "eyJ.x", "refresh_token": "r", "expires_at": time.time() + 3600, "scope": " ".join(scopes)})
    monkeypatch.setattr(ol.requests, "request", lambda m, url, headers=None, timeout=None, **kw: Resp(
        200, {"userPrincipalName": "me@contoso.com"} if url.endswith("/me") else {"value": [{"id": "1", "subject": "Report",
                                                                                              "from": {"emailAddress": {"address": "boss@x.com"}}}]}))
    ok, msg = reg.connect("outlook_graph", {"client_id": "11111111-2222-3333-4444-555555555555"})
    assert ok and "me…@contoso.com" in msg
    assert "Report" in reg.run("outlook_mail_search", {"query": "report"})
    assert "outlook_mail_send" not in reg.names()
    com = reg.connectors["outlook_desktop"]
    monkeypatch.setattr(com, "_registered", lambda: False)
    ok, msg = reg.test("outlook_desktop")
    assert not ok and "not installed" in msg and reg.status("outlook_desktop") == bc.ERROR
    monkeypatch.setattr(com, "_registered", lambda: True)
    monkeypatch.setattr(com, "_profile", lambda: "me@contoso.com")
    ok, msg = reg.test("outlook_desktop")
    assert ok and "search_email" in msg and com.native_tools                         # reuses the existing tools


def test_whatsapp_desktop_is_honest_and_separate_from_business(reg, monkeypatch):
    wa = reg.connectors["whatsapp_desktop"]
    monkeypatch.setattr(wa, "_installed", lambda: False)
    monkeypatch.setattr(wa, "_window", lambda: None)
    assert reg.test("whatsapp_desktop") == (False, "WhatsApp desktop is not installed on this PC (install it from the Microsoft Store).")
    win = SimpleNamespace(hwnd=1, is_minimized=False)
    monkeypatch.setattr(wa, "_installed", lambda: True)
    monkeypatch.setattr(wa, "_window", lambda: win)
    monkeypatch.setattr(wa, "_screen_text", lambda w: "Use WhatsApp on your computer. Scan the QR code")
    ok, msg = reg.test("whatsapp_desktop")
    assert not ok and "sign-in" in msg
    monkeypatch.setattr(wa, "_screen_text", lambda w: "Chats  Search or start a new chat  Suresh M")
    ok, msg = reg.test("whatsapp_desktop")
    assert ok and "signed in: yes" in msg and "send_message" in msg
    assert "send_message" not in {d["name"] for d in reg.get_tool_declarations()}       # the existing tool is not duplicated
    biz = reg.connectors["whatsapp_business"]
    assert {f.key for f in biz.fields} >= {"access_token", "phone_number_id", "business_account_id"}
    assert wa.fields == []                                                             # no business credentials asked here


def test_whatsapp_never_checks_another_windows_pixels(reg, monkeypatch):
    from core import computer_observer, screen_reader
    wa = reg.connectors["whatsapp_desktop"]
    window = SimpleNamespace(hwnd=7, is_minimized=False)
    monkeypatch.setattr(wa, "_window", lambda: window)
    monkeypatch.setattr(computer_observer, "get_active_window", lambda: SimpleNamespace(hwnd=9))
    monkeypatch.setattr(screen_reader, "window_controls", lambda hwnd: [])
    monkeypatch.setattr(screen_reader, "perceive", lambda *a, **kw: pytest.fail("foreground belongs to another app"))
    assert wa.signed_in()[0] == "unknown"


def test_whatsapp_business_and_telegram_tests(reg, monkeypatch):
    import integrations.connectors.telegram as tg
    import integrations.connectors.whatsapp_business as wb
    monkeypatch.setattr(wb.requests, "get", lambda url, headers=None, timeout=None, **kw: Resp(
        200, {"display_phone_number": "+1 555 0100", "verified_name": "Shop"}))
    ok, msg = reg.connect("whatsapp_business", {"access_token": "EAAtoken", "phone_number_id": "123", "business_account_id": "456"})
    assert ok and "+1 555 0100" in msg
    monkeypatch.setattr(tg.requests, "post", lambda url, json=None, timeout=None: Resp(401, {"ok": False, "description": "Unauthorized"}))
    ok, msg = reg.connect("telegram_bot", {"bot_token": "123456:ABCdefGHIjklMNOpqrSTUvwxYZ0123456789"})
    assert not ok and "Unauthorized" in msg and "ABCdef" not in msg


def test_name_collisions_are_refused(tmp_path):
    class Clash(bc.BaseConnector):
        id, name, auth_kind = "clash", "Clash", "app"

        def configured(self):
            return True

        def test_connection(self):
            return True, "ok"

        def _tools(self):
            return [bc.ToolSpec("send_message", "x", bc.params({}), lambda a: "x"), bc.ToolSpec("clash_ok", "ok", bc.params({}), lambda a: "ok")]
    r = IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"), connector_classes=[Clash],
                            reserved=lambda: {"send_message"}, log=lambda m: None)
    r.connect("clash")
    assert [d["name"] for d in r.get_tool_declarations()] == ["clash_ok"] and any("send_message" in x for x in r.rejected)


def test_tool_bus_permissions_and_runtime_see_connector_tools(reg, monkeypatch):
    import integrations.integration_registry as ir
    from core import permissions, tool_runtime
    from core.tool_bus import BUS
    import integrations.connectors.github as gh
    monkeypatch.setattr(gh.requests, "request", lambda m, url, headers=None, timeout=None, **kw: Resp(
        200, {"login": "octo"} if url.endswith("/user") else [{"full_name": "o/r"}]))
    reg.connect("github", {"token": "ghp_goodtokengoodtokengoodtoken12"})
    monkeypatch.setattr(ir, "_REG", reg)
    monkeypatch.setattr(BUS, "integration_registry", reg)
    assert "github_list_repos" in BUS.names()
    assert "o/r" in BUS.run("github_list_repos", {})
    assert permissions.classify("github_create_issue", {})[0] == permissions.Level.EXTERNAL
    assert not permissions.needs_runtime_gate("github_create_issue", {})               # it asks the user itself
    assert permissions.classify("github_list_repos", {})[0] == permissions.Level.LOW
    assert permissions.classify("send_message", {})[0] == permissions.Level.EXTERNAL   # built-ins unchanged
    assert tool_runtime.timeout_for("github_list_repos") == 60.0
    reg.set_enabled("github", False)
    assert "github_list_repos" not in BUS.names()                                      # disabled = not offered


def test_health_monitor_turns_a_broken_connection_into_error(reg, monkeypatch):
    from integrations.health_monitor import HealthMonitor
    import integrations.connectors.github as gh
    state = {"ok": True}
    monkeypatch.setattr(gh.requests, "request", lambda m, url, headers=None, timeout=None, **kw: Resp(
        200 if state["ok"] else 401, {"login": "octo"} if state["ok"] else {"message": "Bad credentials"}))
    reg.connect("github", {"token": "ghp_goodtokengoodtokengoodtoken12"})
    state["ok"] = False
    HealthMonitor(reg).check_once()
    assert reg.status("github") == bc.ERROR and reg.get_tool_declarations() == []
    assert reg.state_of("github")["last_ok"] < reg.state_of("github")["last_check"] + 1


# ═════════════════════════════════════════════════════════════════════════════
#  MCP
# ═════════════════════════════════════════════════════════════════════════════
def test_mcp_stdio_server_needs_approval_then_works(reg, cards):
    from integrations import mcp_client
    sid = mcp_client.add_server(reg, "Fake Tools", transport="stdio", command=sys.executable,
                                args=f'"{FIX / "fake_mcp_server.py"}"')
    cid = f"mcp_{sid}"
    ok, msg = reg.connect(cid)
    assert not ok and "approved" in msg and reg.get_tool_declarations() == []         # never started before approval
    mcp_client.approve_server(reg, sid, True)
    ok, msg = reg.connect(cid)
    try:
        assert ok and "2 tools" in msg, msg                                            # both pages of tools/list
        names = {d["name"] for d in reg.get_tool_declarations()}
        assert names == {f"mcp_{sid}_add", f"mcp_{sid}_write_note"}
        decl = next(d for d in reg.get_tool_declarations() if d["name"].endswith("_add"))
        assert decl["parameters"]["type"] == "OBJECT" and decl["parameters"]["properties"]["a"]["type"] == "INTEGER"
        assert reg.run(f"mcp_{sid}_add", {"a": "2", "b": 3}) == "5"                    # read-only: runs at once
        assert "required" in reg.run(f"mcp_{sid}_add", {"a": 1}) or "needs b" in reg.run(f"mcp_{sid}_add", {"a": 1})
        out = reg.run(f"mcp_{sid}_write_note", {"text": "hi"})
        assert "[CONFIRMATION_PENDING]" in out and cards                               # not read-only: asks first
    finally:
        reg.disconnect(cid)
    mcp_client.approve_server(reg, sid, False)
    assert reg.get_tool_declarations() == []


def test_mcp_http_transport_parses_json_and_sse(monkeypatch):
    from integrations import mcp_client
    with pytest.raises(mcp_client.MCPError):
        mcp_client.HttpTransport("http://example.com/mcp")                             # remote servers must use https
    t = mcp_client.HttpTransport("https://example.com/mcp", {"Authorization": "Bearer x"})
    replies = [Resp(200, {"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "web"}}}, {"Mcp-Session-Id": "abc"}),
               Resp(202, {}),
               Resp(200, None, {"Content-Type": "text/event-stream"}, lines=[
                   'data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"ping","inputSchema":{"type":"object"}}]}}', ""])]
    seen = []
    monkeypatch.setattr(mcp_client.requests, "post", lambda url, json=None, headers=None, timeout=None, stream=None: (
        seen.append(dict(headers)), replies.pop(0))[1])
    c = mcp_client.MCPClient(t)
    c.connect()
    assert c.server_info["name"] == "web" and [x["name"] for x in c.tools] == ["ping"]
    assert seen[-1].get("Mcp-Session-Id") == "abc"


# ═════════════════════════════════════════════════════════════════════════════
#  Claude (Anthropic) provider
# ═════════════════════════════════════════════════════════════════════════════
def test_anthropic_messages_tools_and_images_are_converted():
    from core.providers import anthropic_provider as ap
    msgs = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "look", "images": [(b"\x89PNG", "image/png")]},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "open_app", "args": {"app_name": "X"}}]},
            {"role": "tool", "tool_call_id": "t1", "name": "open_app", "content": "Opened."},
            {"role": "tool", "tool_call_id": "t2", "name": "x", "content": "ok"}]
    system, out = ap.to_messages(msgs)
    assert system == "be brief" and [m["role"] for m in out] == ["user", "assistant", "user"]
    assert out[0]["content"][0]["type"] == "image" and out[0]["content"][0]["source"]["media_type"] == "image/png"
    assert out[1]["content"][0] == {"type": "tool_use", "id": "t1", "name": "open_app", "input": {"app_name": "X"}}
    assert [b["tool_use_id"] for b in out[2]["content"]] == ["t1", "t2"]               # results share one user turn
    tools = ap.to_tools([{"name": "open_app", "description": "d", "parameters": {"type": "OBJECT", "properties": {
        "app_name": {"type": "STRING"}}, "required": ["app_name"]}}])
    assert tools[0]["input_schema"] == {"type": "object", "properties": {"app_name": {"type": "string"}}, "required": ["app_name"]}
    req = ap.build_request("claude-opus-5-5", msgs, None, True, "smart")
    assert req["output_config"]["effort"] == "high" and "thinking" not in req and req["extra_body"] == {"fallbacks": "default"}
    assert ap.build_request("claude-haiku-5-5", msgs, None, False, "fast")["output_config"]["effort"] == "low"


def test_anthropic_chat_streams_calls_tools_and_maps_errors(monkeypatch):
    import anthropic
    import httpx2
    from core import llm_router as router
    from core.providers import anthropic_provider as ap
    monkeypatch.setattr(ap, "_key", lambda: "sk-ant-test")
    final = SimpleNamespace(stop_reason="tool_use", content=[
        SimpleNamespace(type="text", text="Opening it.", model_dump=lambda **k: {"type": "text", "text": "Opening it."}),
        SimpleNamespace(type="tool_use", id="tu1", name="open_app", input={"app_name": "Notepad"},
                        model_dump=lambda **k: {"type": "tool_use", "id": "tu1", "name": "open_app", "input": {"app_name": "Notepad"}})])

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            yield SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text="Opening it."))

        def get_final_message(self):
            return final

    seen = {}

    class Messages:
        def stream(self, **req):
            seen.update(req)
            return Stream()

        def create(self, **req):
            raise anthropic.RateLimitError("slow down", response=httpx2.Response(429, request=httpx2.Request("POST", "https://x")), body=None)

    monkeypatch.setattr(ap, "_client", lambda key, timeout: SimpleNamespace(messages=Messages()))
    chunks = []
    res = ap.chat("claude-opus-5-5", [{"role": "user", "content": "open notepad"}], tools=[{"name": "open_app", "parameters": {"type": "OBJECT", "properties": {}}}],
                  stream_cb=chunks.append, tier="smart", hard=True)
    assert chunks == ["Opening it."] and res.tool_calls == [{"id": "tu1", "name": "open_app", "args": {"app_name": "Notepad"}}]
    assert res.replay["anthropic_content"][1]["type"] == "tool_use" and seen["tools"][0]["name"] == "open_app"
    with pytest.raises(router.LLMError) as e:
        ap.chat("claude-haiku-5-5", [{"role": "user", "content": "hi"}])
    assert e.value.kind == "quota"
    final.stop_reason = "refusal"
    with pytest.raises(router.LLMError) as e:
        ap.chat("claude-opus-5-5", [{"role": "user", "content": "x"}], stream_cb=lambda c: None)
    assert e.value.kind == "refusal"


def test_router_keeps_openai_first_and_falls_back_past_claude(monkeypatch):
    from core import llm_router as router
    assert router.DEFAULT_ORDER[0] == "openai" and "anthropic" in router.KNOWN
    monkeypatch.setattr(router, "available", lambda: ["openai", "anthropic", "gemini"])
    monkeypatch.setattr(router.cfg, "get_brain_priority", lambda: [])
    assert router.provider_order() == ["openai", "gemini", "anthropic"]
    monkeypatch.setattr(router.cfg, "get_brain_priority", lambda: ["anthropic", "openai"])
    assert router.provider_order()[0] == "anthropic"                                   # the user's own choice wins
    monkeypatch.setattr(router.cfg, "get_brain_priority", lambda: [])
    monkeypatch.setattr(router, "available", lambda: ["anthropic", "gemini"])
    monkeypatch.setattr(router, "_is_cooling", lambda p: False)
    monkeypatch.setattr(router, "_model_cooling", lambda p, m: False)
    monkeypatch.setattr(router, "pick_models", lambda p, t="fast": ["claude-haiku-5-5"] if p == "anthropic" else ["g1"])
    tried = []

    def call(prov, model, *a, **k):
        tried.append(prov)
        if prov == "anthropic":
            raise router.LLMError("anthropic: no credit", "quota", 400, "anthropic")
        return router.LLMResult(text="from gemini", provider=prov, model=model)
    monkeypatch.setattr(router, "_call", call)
    monkeypatch.setattr(router, "_sticky", {})
    assert router.chat([{"role": "user", "content": "hi"}], prefer=["anthropic"]).text == "from gemini"
    assert tried == ["anthropic", "gemini"]


def test_anthropic_key_shape_and_settings_field():
    from core import llm_router as router
    ok, msg = router.verify_saved_key("anthropic", "sk-proj-notAnAnthropicKeyAtAll1234567890")
    assert not ok and "sk-ant-" in msg
    from memory.config_manager import PROVIDER_KEY_FIELDS
    assert PROVIDER_KEY_FIELDS["anthropic"] == "anthropic_api_key"
    import ui
    assert any(f[0] == "anthropic" for f in ui.SetupOverlay._FIELDS)


def test_integrations_page_builds_headless(reg):
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from integrations.ui import IntegrationsPage
    page = IntegrationsPage(reg)
    from PyQt6.QtWidgets import QLabel
    texts = " ".join(w.text() for w in page.findChildren(QLabel))
    for title in ("Communication", "Email and Productivity", "Developer Tools", "Custom Integrations", "AI Providers",
                  "Advanced Developer Tools", "Gmail", "WhatsApp Business"):
        assert title in texts, title
    assert "● Connected" not in texts                                                  # nothing claims a connection unasked
    page.deleteLater()
    app.processEvents()


def test_provider_check_survives_restart_and_expires_on_key_change(reg, monkeypatch):
    from core import llm_router
    from memory import config_manager
    key = "first-test-credential"
    monkeypatch.setattr(config_manager, "get_api_key", lambda name: key)
    monkeypatch.setattr(llm_router, "verify_saved_key", lambda name, value: (True, "Verified"))
    assert reg.test_provider("gemini")[0]
    reloaded = IntegrationRegistry(reg.path, reg.vault, connector_classes=[], reserved=lambda: set())
    assert reloaded.provider_check("gemini")["ok"]
    assert key not in reg.path.read_text()
    key = "replacement-test-credential"
    assert reloaded.provider_check("gemini") == {}


def test_picture_order_keeps_the_users_choice_and_adds_claude_only_by_default(monkeypatch):
    from core import llm_router as router
    monkeypatch.setattr(router, "available", lambda: ["openai", "gemini", "deepseek", "anthropic"])
    monkeypatch.setattr(router.cfg, "get_brain_priority", lambda: ["openai", "deepseek", "gemini"])
    assert router.provider_order(need_vision=True) == ["openai", "gemini"]
    monkeypatch.setattr(router.cfg, "get_brain_priority", lambda: [])
    assert router.provider_order(need_vision=True) == ["openai", "gemini", "anthropic"]


# ═════════════════════════════════════════════════════════════════════════════
#  Instagram (16 Nov): personal account via the web, Business/Creator via Meta's API — kept separate
# ═════════════════════════════════════════════════════════════════════════════
@pytest.fixture
def ig_reg(tmp_path):
    from integrations.connectors import instagram
    return IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"),
                               connector_classes=[instagram.InstagramWebConnector, instagram.InstagramGraphConnector],
                               reserved=lambda: {"send_message"}, log=lambda m: None)


def test_bulk_check_discovers_a_new_desktop_session_and_respects_disconnect(ig_reg, monkeypatch):
    from integrations.connection_manager import check_available

    web = ig_reg.connectors["instagram_web"]
    monkeypatch.setattr(web, "signed_in", lambda: ("yes", "account navigation visible"))
    assert ig_reg.status(web.id) == bc.DISCONNECTED
    assert "1 connected" in check_available(ig_reg)
    assert ig_reg.status(web.id) == bc.CONNECTED
    assert ig_reg.status("instagram_graph") == bc.NOT_CONFIGURED
    ig_reg.disconnect(web.id)
    assert "No available integrations" in check_available(ig_reg)
    assert not ig_reg.has("instagram_web_status")


def test_instagram_needs_the_site_address_and_account_navigation(ig_reg, monkeypatch):
    from core import screen_reader

    web = ig_reg.connectors["instagram_web"]
    monkeypatch.setattr(web, "_window", lambda: SimpleNamespace(hwnd=1, is_minimized=False))
    address = SimpleNamespace(role="Edit", name="Address and search bar", value="https://instagram.com.example.org")
    controls = [address, SimpleNamespace(role="Button", name="Messages"), SimpleNamespace(role="Button", name="Notifications")]
    monkeypatch.setattr(screen_reader, "window_controls", lambda hwnd: controls)
    assert web.signed_in()[0] == "unknown"
    address.value = "https://www.instagram.com/"
    assert web.signed_in()[0] == "yes"
    controls[1:] = [SimpleNamespace(role="Button", name="Profile")]
    assert web.signed_in()[0] == "unknown"


def test_instagram_web_reports_sign_in_honestly(ig_reg, monkeypatch):
    web = ig_reg.connectors["instagram_web"]
    assert web.fields == []                                                           # no password, no token
    monkeypatch.setattr(web, "_window", lambda: None)
    ok, msg = ig_reg.test("instagram_web")
    assert ok and "signed in unknown" in msg and "send_message" in msg
    monkeypatch.setattr(web, "_window", lambda: SimpleNamespace(hwnd=1, is_minimized=False))
    monkeypatch.setattr(web, "_screen_text", lambda w: "Phone number, username, or email  Password  Log in  Sign up")
    ok, msg = ig_reg.test("instagram_web")
    assert not ok and "log-in page" in msg and "never handles your password" in msg
    monkeypatch.setattr(web, "_screen_text", lambda w: "Home Search Explore Reels Messages Notifications Create Profile")
    assert ig_reg.test("instagram_web")[0]
    assert "send_message" not in ig_reg.names()


def test_instagram_business_api_checks_account_type_and_asks_before_acting(ig_reg, monkeypatch, cards):
    import integrations.connectors.instagram as ig
    state = {"type": "PERSONAL"}
    posted = []

    def get(url, params=None, timeout=None):
        if url.endswith("/me"):
            return Resp(200, {"user_id": "17841", "username": "myshop", "account_type": state["type"], "media_count": 12})
        if url.endswith("/me/media"):
            return Resp(200, {"data": [{"id": "m1", "caption": "New drop", "media_type": "IMAGE", "like_count": 5, "comments_count": 2}]})
        return Resp(404, {"error": {"message": "nope"}})
    monkeypatch.setattr(ig.requests, "get", get)
    monkeypatch.setattr(ig.requests, "post", lambda url, data=None, json=None, headers=None, timeout=None: posted.append(url) or Resp(200, {"id": "c1"}))
    ok, msg = ig_reg.connect("instagram_graph", {"access_token": "IGAAtokentokentokentoken"})
    assert not ok and "personal account" in msg and ig_reg.names() == set()          # personal accounts cannot use the API
    state["type"] = "BUSINESS"
    ok, msg = ig_reg.connect("instagram_graph", {})
    assert ok and "@myshop" in msg
    assert {"instagram_profile", "instagram_list_media", "instagram_read_comments"} <= ig_reg.names()
    assert "instagram_publish_photo" not in ig_reg.names()                            # off until you allow it
    assert "New drop" in ig_reg.run("instagram_list_media", {})
    ig_reg.connectors["instagram_graph"].enable_feature("publish")
    out = ig_reg.run("instagram_publish_photo", {"image_url": "https://example.com/p.jpg", "caption": "hi"})
    assert "[CONFIRMATION_PENDING]" in out and posted == [] and cards                 # nothing published without a yes
