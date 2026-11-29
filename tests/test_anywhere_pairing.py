"""In-app pairing (Ultimate → Anywhere): enroll, QR link, phone claim, laptop approval, disconnect,
and the gateway picking a new pairing up without restarting Jarvis."""
import asyncio
import os
import secrets
import time
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from anywhere import gateway as gw, pairing
from anywhere.gateway import OUTBOX, PROFILE, Client
from anywhere.queue import PAIR_TTL, Queue
from anywhere.relay import create_app
from anywhere.store import MemoryStore


class Vault:
    def __init__(self):
        self.entries = {}

    def get(self, key):
        return self.entries.get(key, {})

    def put(self, key, value):
        self.entries[key] = value

    def delete(self, key):
        self.entries.pop(key, None)


@pytest.fixture
def h(monkeypatch):
    clock = [time.time()]

    def verify(token):
        if token not in {"alice", "bob"}:
            raise ValueError("invalid claims")
        return {"uid": token, "email": f"{token}@example.test", "auth_time": clock[0]}

    secret = secrets.token_urlsafe(32)
    app = create_app(Queue(MemoryStore(), clock=lambda: clock[0]), verify, secret, {}, local=True)
    with TestClient(app, base_url="https://testserver") as http:
        class HTTP:
            def request(self, method, url, **kw):
                kw["follow_redirects"] = kw.pop("allow_redirects")
                kw.pop("timeout")
                return http.request(method, url, **kw)

        monkeypatch.setattr(pairing, "Client", lambda server, local=False: Client(server, local=local, session=HTTP()))
        yield SimpleNamespace(http=http, secret=secret, clock=clock, vault=Vault())


def claim(h, url, uid="alice"):
    frag = parse_qs(url.split("#", 1)[1])
    device, code = frag["pair"][0], frag["code"][0]
    return h.http.post(f"/api/devices/{device}/pair", headers={"Authorization": "Bearer " + uid}, json={"code": code})


def test_panel_pairing_enrolls_claims_and_approves_the_exact_account(h):
    gw._restart.clear()
    url = pairing.start(h.vault, "https://testserver", h.secret, "Test laptop")
    record = h.vault.get(PROFILE)
    assert url.startswith("https://testserver/#pair=") and record["active"] is False
    assert 0 < pairing.seconds_left(record) <= PAIR_TTL
    assert pairing.check(h.vault)["candidate"] is None

    assert claim(h, url).status_code == 200
    assert pairing.check(h.vault)["candidate"]["uid"] == "alice"
    with pytest.raises(Exception):
        pairing.approve(h.vault, "bob")                     # only the account that claimed the link
    assert h.vault.get(PROFILE)["active"] is False

    pairing.approve(h.vault, "alice")
    record = h.vault.get(PROFILE)
    assert record["active"] is True and "pair_code" not in record
    assert gw._restart.is_set()                             # running gateway re-reads the pairing
    devices = h.http.get("/api/devices", headers={"Authorization": "Bearer alice"}).json()
    assert [d["id"] for d in devices] == [record["id"]]


def test_wrong_secret_or_bad_input_stores_nothing(h):
    with pytest.raises(Exception):
        pairing.start(h.vault, "https://testserver", "x" * 40, "Test laptop")
    with pytest.raises(ValueError):
        pairing.start(h.vault, "https://testserver", "short", "Test laptop")
    with pytest.raises(ValueError):
        pairing.start(h.vault, "http://example.com", h.secret, "Test laptop")      # HTTPS only off loopback
    with pytest.raises(ValueError):
        pairing.start(h.vault, "https://testserver", h.secret, "  ")
    assert not h.vault.get(PROFILE)


def test_second_pairing_refused_and_disconnect_clears_everything(h):
    pairing.start(h.vault, "https://testserver", h.secret, "Test laptop")
    with pytest.raises(ValueError):
        pairing.start(h.vault, "https://testserver", h.secret, "Other")
    h.vault.put(OUTBOX, {"device": "x", "payload": {}})
    gw._restart.clear()
    pairing.disconnect(h.vault)
    assert not h.vault.get(PROFILE) and not h.vault.get(OUTBOX) and gw._restart.is_set()
    with pytest.raises(ValueError):
        pairing.check(h.vault)


def test_expired_link_cannot_be_claimed(h):
    url = pairing.start(h.vault, "https://testserver", h.secret, "Test laptop")
    h.clock[0] += PAIR_TTL + 1
    assert claim(h, url).status_code == 404


def test_gateway_waits_for_a_pairing_and_stops_when_it_is_removed(monkeypatch):
    import integrations.credential_vault as cv

    vault = Vault()
    monkeypatch.setattr(cv, "VAULT", vault)
    started = []

    class FakeGateway:
        def __init__(self, client, profile, *a, **kw):
            started.append(profile["id"])

        def run(self, stop):
            gw._relay_state = "Connected (test)"
            stop.wait(5)

    monkeypatch.setattr(gw, "Gateway", FakeGateway)
    monkeypatch.setattr(gw, "Desktop", lambda brain, profile: None)
    brain = SimpleNamespace(bus=SimpleNamespace(busy_with_voice_tool=lambda: False))

    async def scenario():
        task = asyncio.create_task(gw.run_in_jarvis(brain))
        await asyncio.sleep(0.2)
        assert gw.relay_status().startswith("Not paired") and not started
        vault.put(PROFILE, {"server": "https://relay.example", "id": "dev1", "token": "t", "active": False})
        gw.request_restart()
        await asyncio.sleep(0.2)
        assert gw.relay_status().startswith("Pairing in progress") and not started
        vault.entries[PROFILE]["active"] = True
        gw.request_restart()
        await asyncio.sleep(0.3)
        assert started == ["dev1"] and gw.relay_status() == "Connected (test)"
        vault.delete(PROFILE)
        gw.request_restart()
        await asyncio.sleep(0.3)
        assert gw.relay_status().startswith("Not paired")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_ultimate_anywhere_panel_shows_each_state(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    import integrations.credential_vault as cv

    app = QApplication.instance() or QApplication([])
    vault = Vault()
    monkeypatch.setattr(cv, "VAULT", vault)
    from ultimate.mobile import Mobile

    dlg = Mobile(None)
    monkeypatch.setattr(dlg, "_run", lambda *a, **kw: None)          # no network from this test
    dlg.refresh()
    assert not dlg.start_box.isHidden() and dlg.pair_box.isHidden() and dlg.paired_box.isHidden()
    assert dlg.secret.echoMode() == dlg.secret.EchoMode.Password

    vault.put(PROFILE, {"server": "https://relay.example", "id": "dev1", "token": "t", "active": False,
                        "pair_code": "abc", "pair_started": time.time()})
    dlg.refresh()
    assert dlg.start_box.isHidden() and not dlg.pair_box.isHidden()
    assert dlg.link.text() == "https://relay.example/#pair=dev1&code=abc"
    assert dlg.qr.pixmap() is not None and not dlg.qr.pixmap().isNull()
    assert not dlg.approve_btn.isEnabled()                            # nothing to approve until a phone claims it
    dlg._candidate = {"uid": "alice", "email": "alice@example.test"}
    dlg.refresh()
    assert dlg.approve_btn.isEnabled() and "alice@example.test" in dlg.detail.text()

    vault.put(PROFILE, {"server": "https://relay.example", "id": "dev1", "token": "t", "active": True})
    dlg.refresh()
    assert not dlg.paired_box.isHidden() and dlg.pair_box.isHidden() and "dev1" in dlg.detail.text()
    dlg.close()
    app.processEvents()
