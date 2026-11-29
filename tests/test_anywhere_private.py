"""Private Tailscale mode: the relay runs inside Jarvis on 127.0.0.1, phones are identified by the
Tailscale identity header, and pairing survives restarts through the protected vault."""
import secrets
import socket
import time
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
import requests
from fastapi.testclient import TestClient

from anywhere import pairing, private
from anywhere.gateway import PROFILE, Client
from anywhere.queue import Queue


class Vault:
    def __init__(self):
        self.entries, self.writes = {}, 0

    def get(self, key):
        return self.entries.get(key, {})

    def put(self, key, value):
        self.writes += 1
        self.entries[key] = value

    def delete(self, key):
        self.entries.pop(key, None)


TS = {"Tailscale-User-Login": "owner@example.test", "Tailscale-User-Name": "Owner"}


@pytest.fixture
def h(monkeypatch):
    vault = Vault()
    enroll = secrets.token_urlsafe(32)
    app = private.tailnet_app(vault, enroll)
    with TestClient(app, base_url="http://127.0.0.1:8767") as http:
        class HTTP:
            def request(self, method, url, **kw):
                kw["follow_redirects"] = kw.pop("allow_redirects")
                kw.pop("timeout")
                return http.request(method, url, **kw)

        monkeypatch.setattr(pairing, "Client", lambda server, local=False: Client(server, local=local, session=HTTP()))
        monkeypatch.setattr(private, "RELAY", SimpleNamespace(running=lambda: True, port=8767, enroll_secret=enroll))
        yield SimpleNamespace(http=http, vault=vault, enroll=enroll)


def session(h, headers=TS):
    return h.http.post("/api/session", headers=headers, json={})


def test_config_advertises_private_mode_and_session_needs_the_tailscale_identity(h):
    assert h.http.get("/api/config").json()["tailnet"] is True
    assert session(h, {}).status_code == 401                                  # not through Tailscale
    assert session(h, {"Tailscale-User-Login": "two words"}).status_code == 401
    assert h.http.post("/api/session", headers=TS, data="x",
                       ).status_code == 415                                    # JSON only: no form-post tricks
    good = session(h)
    assert good.status_code == 200 and good.json()["email"] == "owner@example.test"
    token = good.json()["token"]
    assert h.http.get("/api/devices", headers={"Authorization": "Bearer " + token}).status_code == 200
    forged = token[:-2] + ("00" if token[-2:] != "00" else "11")
    assert h.http.get("/api/devices", headers={"Authorization": "Bearer " + forged}).status_code == 401


def test_session_tokens_expire_and_revocation_rotates_the_key():
    now = [1_000_000.0]
    s = private.Sessions("k" * 43, clock=lambda: now[0])
    tok = s.issue(SimpleNamespace(headers={"Tailscale-User-Login": "a@b.test"}))["token"]
    assert s.verify(tok)["uid"] == "a@b.test"
    now[0] += private.SESSION_TTL + 1
    assert s.verify(tok) is None
    now[0] -= private.SESSION_TTL
    s.revoke_all()
    assert s.verify(tok) is None


def test_private_pairing_link_uses_the_tailnet_name_and_completes(h):
    url = pairing.start_private(h.vault, "Test laptop", "https://laptop.tail1234.ts.net")
    assert url.startswith("https://laptop.tail1234.ts.net/#pair=")
    record = h.vault.get(PROFILE)
    assert record["server"] == "http://127.0.0.1:8767" and record["local"] is True

    token = session(h).json()["token"]
    frag = parse_qs(url.split("#", 1)[1])
    claimed = h.http.post(f"/api/devices/{frag['pair'][0]}/pair", headers={"Authorization": "Bearer " + token},
                          json={"code": frag["code"][0]})
    assert claimed.status_code == 200
    assert pairing.check(h.vault)["candidate"]["uid"] == "owner@example.test"
    pairing.approve(h.vault, "owner@example.test")
    devices = h.http.get("/api/devices", headers={"Authorization": "Bearer " + token}).json()
    assert [d["id"] for d in devices] == [record["id"]]

    # Pairing survives a Jarvis restart: a fresh relay over the same vault still knows the laptop.
    again = Queue(private.VaultStore(h.vault))
    assert again.devices("owner@example.test")[0]["id"] == record["id"]


def test_private_pairing_refuses_without_https_name_or_relay(h, monkeypatch):
    with pytest.raises(ValueError):
        pairing.start_private(h.vault, "Test laptop", "")
    monkeypatch.setattr(private, "RELAY", SimpleNamespace(running=lambda: False, port=8767, enroll_secret="x"))
    with pytest.raises(ValueError):
        pairing.start_private(h.vault, "Test laptop", "https://laptop.tail1234.ts.net")
    assert not h.vault.get(PROFILE)


def test_heartbeats_are_not_written_to_disk_every_poll():
    vault, clock = Vault(), [0.0]
    store = private.VaultStore(vault, clock=lambda: clock[0])
    store.change("d", lambda r: r.update(name="laptop", seen=1))
    writes = vault.writes
    for i in range(10):
        store.change("d", lambda r, i=i: r.update(seen=2 + i, availability="online"))
    assert vault.writes == writes                       # heartbeat only
    clock[0] += 61
    store.change("d", lambda r: r.update(seen=99))
    assert vault.writes == writes + 1                   # but saved at least once a minute
    store.change("d", lambda r: r.update(owner="me"))
    assert vault.writes == writes + 2                   # real changes saved at once


def test_real_server_listens_on_loopback_only_and_stops(monkeypatch):
    vault = Vault()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    private.enable(vault, port=port)
    relay = private.PrivateRelay()
    relay.start(vault)
    try:
        for _ in range(100):
            if relay.running():
                break
            time.sleep(0.05)
        assert relay.running(), relay.error
        cfg = requests.get(f"http://127.0.0.1:{port}/api/config", timeout=5).json()
        assert cfg["tailnet"] is True
        assert relay.server.config.host == "127.0.0.1"
    finally:
        relay.stop()
    with pytest.raises(requests.RequestException):
        requests.get(f"http://127.0.0.1:{port}/api/config", timeout=2)


def _task(text):
    import uuid
    return {"id": str(uuid.uuid4()), "text": text, "expires": time.time() + 60, "lease_until": time.time() + 60}


def test_greeting_gets_help_without_a_model_call():
    from anywhere.desktop import Desktop

    def no_model(*a):
        raise AssertionError("greetings must not call the model")

    d = Desktop(SimpleNamespace(remote_intent=no_model), {}, status=lambda: "online")
    for text in ("Hii", "hello jarvis", "Jarvis, help", "what can you do?"):
        r = d.process(_task(text))
        assert r["status"] == "completed" and "Check my laptop status" in r["result"], text


def test_model_failure_reports_unsupported_with_help_not_a_crash():
    from anywhere.desktop import Desktop
    from core.llm_router import LLMError

    def quota(*a):
        raise LLMError("No model answered in time.", "slow")

    d = Desktop(SimpleNamespace(remote_intent=quota), {}, status=lambda: "online")
    r = d.process(_task("tell me a joke"))
    assert r["status"] == "failed" and r["error"] == "unsupported"
    assert "interpreter is unavailable" in r["result"] and "Open Notepad" in r["result"]
    # exact commands still work without the model
    assert d._interpret("check my laptop status") == {"type": "status", "value": ""}
