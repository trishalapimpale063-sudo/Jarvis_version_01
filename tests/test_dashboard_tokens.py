"""WP-002a: dashboard token revocation and download containment (no change to how a phone pairs or connects).

Runs the real FastAPI app in-process through Starlette's TestClient: no socket is opened and no firewall is touched."""
import asyncio
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from dashboard import server


@pytest.fixture
def dash(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_local_ip", lambda: "192.0.2.1")
    d = server.DashboardServer()
    d._uploads_dir = tmp_path / "uploads"
    d._uploads_dir.mkdir()
    return d


def _pair_typed(client, dash):
    key = dash.new_key()
    r = client.post("/login", json={"pin": key})
    assert r.status_code == 200
    return r.json()["token"]


def _pair_qr(client, dash):
    """QR pairing issues a bearer token and a persistent device token (both written into the page)."""
    key = dash.new_key()
    page = client.get(f"/auto-login?key={key}").text
    token = page.split("sessionStorage.setItem('jarvis_token','")[1].split("'")[0]
    device = page.split("localStorage.setItem('jarvis_device_token','")[1].split("'")[0]
    return token, device


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_revoke_also_ends_every_other_bearer_token(dash):
    client = TestClient(dash.app)
    admin = _pair_typed(client, dash)
    phone, device = _pair_qr(client, dash)
    assert client.get("/api/files", headers=_auth(phone)).status_code == 200

    r = client.post("/api/revoke-devices", headers=_auth(admin))
    assert r.status_code == 200 and r.json()["revoked"] == 1

    assert client.get("/api/files", headers=_auth(phone)).status_code == 401          # was still valid before WP-002a
    assert client.post("/api/command", headers=_auth(phone), json={"text": "x"}).status_code == 401
    assert client.post("/api/device-login", json={"device_token": device}).status_code == 401
    assert client.get("/api/files", headers=_auth(admin)).status_code == 200          # the person revoking stays in


def test_revoked_token_cannot_send_commands_on_an_open_websocket(dash):
    client = TestClient(dash.app)
    admin = _pair_typed(client, dash)
    phone, _ = _pair_qr(client, dash)
    with client.websocket_connect(f"/ws?token={phone}") as ws:
        ws.send_json({"type": "command", "text": "before revoke"})
        _wait(lambda: dash._command_queue.qsize() == 1)          # proves this socket can queue commands
        assert dash._command_queue.get_nowait() == "before revoke"
        client.post("/api/revoke-devices", headers=_auth(admin))
        ws.send_json({"type": "command", "text": "delete everything"})
        _wait(lambda: dash._command_queue.qsize() > 0, seconds=1.5)   # never blocks: polls with a deadline
    assert dash._command_queue.empty()


def _wait(condition, seconds=3.0):
    import time
    end = time.monotonic() + seconds
    while time.monotonic() < end and not condition():
        time.sleep(0.02)


def test_download_stays_inside_the_uploads_folder(dash, monkeypatch, tmp_path):
    import shutil, tempfile
    # pytest's temp folder sits inside the test workspace (same drive as the working folder); the system temp folder
    # is usually on the other drive, which is the case this test needs. Removed again afterwards.
    dash._uploads_dir = Path(tempfile.mkdtemp(prefix="jarvis-wp002a-uploads-"))
    try:
        _check_containment(dash, monkeypatch, tmp_path)
    finally:
        shutil.rmtree(dash._uploads_dir, ignore_errors=True)


def _check_containment(dash, monkeypatch, tmp_path_outside):
    client = TestClient(dash.app)
    token = _pair_typed(client, dash)
    (dash._uploads_dir / "notes.txt").write_text("shared on purpose", encoding="utf-8")
    ok = client.get(f"/uploads/notes.txt?token={token}")
    assert ok.status_code == 200 and ok.text == "shared on purpose"

    # A drive-relative name ("D:secret.txt") used to escape the folder when uploads live on another drive:
    # Path("C:/.../uploads") / "D:secret.txt" == Path("D:secret.txt"), i.e. relative to the current folder on D:.
    outside = tmp_path_outside                        # pytest's temp folder: removed by pytest, never the repo
    drive = outside.drive
    if not drive or drive == dash._uploads_dir.drive:
        pytest.skip("needs the uploads folder and the working folder on different drives")
    (outside / "secret.txt").write_text("must not leave this PC", encoding="utf-8")
    monkeypatch.chdir(outside)
    leak = client.get(f"/uploads/{drive}secret.txt?token={token}")
    assert leak.status_code == 404 and "must not leave" not in leak.text

    # The client normalises "/uploads/.." to "/" (the public index page), so the property checked is "no file is served".
    for name in ("..", "...", "%2e%2e", f"{drive}..%5Csecret.txt", "C%3A%5CWindows%5Cwin.ini"):
        r = client.get(f"/uploads/{name}?token={token}")
        assert "content-disposition" not in r.headers and "must not leave" not in r.text, name


def test_download_without_a_valid_token_is_refused(dash):
    client = TestClient(dash.app)
    (dash._uploads_dir / "notes.txt").write_text("x", encoding="utf-8")
    assert client.get("/uploads/notes.txt").status_code == 401
    assert client.get("/uploads/notes.txt?token=guess").status_code == 401


class _Socket:
    """Stands in for an open phone WebSocket. Holding a real test-server socket open while the server closes it made a
    later Qt window test abort (0xc0000409) in 4 of 5 full runs and 0 of 6 without (engineering/DECISIONS.md ADR-008),
    so the socket-side properties are checked with this stand-in; the HTTP revoke route is still exercised for real."""
    def __init__(self):
        self.sent, self.closed = [], None

    async def send_json(self, msg):
        self.sent.append(msg)

    async def close(self, code=1000):
        self.closed = code


def test_revoke_closes_every_open_socket_of_a_revoked_token(dash):
    client = TestClient(dash.app)
    admin = _pair_typed(client, dash)
    phone, _ = _pair_qr(client, dash)
    feed, mic, own = _Socket(), _Socket(), _Socket()         # phone chat feed, phone microphone, the admin's own feed
    dash._clients.update({feed, own})
    dash._socket_tokens.update({feed: phone, mic: phone, own: admin})
    asyncio.run(dash.broadcast({"type": "log", "text": "visible before revoke"}))
    assert feed.sent[-1]["text"] == "visible before revoke"

    assert client.post("/api/revoke-devices", headers=_auth(admin)).status_code == 200
    assert feed.closed == 4001 and mic.closed == 4001 and own.closed is None
    asyncio.run(dash.broadcast({"type": "log", "text": "private reply after revoke"}))
    assert all(m["text"] != "private reply after revoke" for m in feed.sent)
    assert own.sent[-1]["text"] == "private reply after revoke"


def test_broadcast_never_reaches_a_socket_whose_token_is_gone(dash):
    stale, live = _Socket(), _Socket()
    dash._tokens.add("still-valid")
    dash._clients.update({stale, live})
    dash._socket_tokens.update({stale: "revoked-elsewhere", live: "still-valid"})
    asyncio.run(dash.broadcast({"type": "log", "text": "private"}))
    assert stale.sent == [] and stale not in dash._clients
    assert live.sent and live.sent[-1]["text"] == "private"


def test_revoke_also_cancels_pairing_codes_still_on_screen(dash):
    client = TestClient(dash.app)
    admin = _pair_typed(client, dash)
    waiting_code = dash.new_key()
    assert client.post("/api/revoke-devices", headers=_auth(admin)).status_code == 200
    assert client.post("/login", json={"pin": waiting_code}).status_code == 401
