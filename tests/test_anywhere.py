"""Controlled phone → relay → desktop integration. No real external actions or cloud credentials."""
import json
import secrets
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests
from fastapi.testclient import TestClient

from anywhere.desktop import Desktop
from anywhere.gateway import Client, Gateway, OUTBOX
from anywhere.queue import LEASE_TTL, ONLINE_TTL, PAIR_TTL, TASK_TTL, Queue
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


class Phone:
    def __init__(self, http, uid):
        self.http, self.headers = http, {"Authorization": "Bearer " + uid}

    def get(self, path):
        return self.http.get(path, headers=self.headers)

    def post(self, path, payload):
        return self.http.post(path, headers=self.headers, json=payload)


@pytest.fixture
def h():
    current = [time.time()]
    revoked_sessions = set()

    def verify(token):
        if token not in {"alice", "bob"} or token in revoked_sessions:
            raise ValueError("invalid claims")
        return {"uid": token, "email": f"{token}@example.test", "auth_time": current[0]}

    store = MemoryStore()
    queue = Queue(store, clock=lambda: current[0])
    secret = secrets.token_urlsafe(32)
    app = create_app(queue, verify, secret, {}, revoke_sessions=revoked_sessions.add, local=True)
    with TestClient(app) as http:
        yield SimpleNamespace(queue=queue, store=store, app=app, http=http, clock=current, secret=secret,
                              alice=Phone(http, "alice"), bob=Phone(http, "bob"))


def enroll(h):
    code, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    reply = h.http.post("/api/enroll", headers={"X-Enroll-Key": h.secret}, json={
        "name": "Test laptop", "code": code, "token": token,
    })
    assert reply.status_code == 200
    key = reply.json()["id"]
    return SimpleNamespace(id=key, code=code, token=token, user="/api/devices/" + key, agent="/api/agent/" + key,
                           profile={"id": key, "token": token}, headers={"Authorization": "Device " + token})


def approve(h, device):
    assert h.alice.post(device.user + "/pair", {"code": device.code}).status_code == 200
    assert h.http.get(device.agent + "/pair", headers=device.headers).json()["candidate"]["uid"] == "alice"
    assert h.http.post(device.agent + "/approve", headers=device.headers, json={"uid": "alice"}).status_code == 200
    return device


def submit(h, device, text="Jarvis, check whether my laptop is online."):
    body = {"request_id": str(uuid4()), "issued": int(h.clock[0]), "text": text}
    response = h.alice.post(device.user + "/tasks", body)
    assert response.status_code == 200, response.text
    return body


def poll(h, device, state="online", ready=True):
    res = h.http.post(device.agent + "/poll", headers=device.headers, json={"availability": state, "ready": ready})
    assert res.status_code == 200, res.text
    return res.json()["task"]


def test_pair_requires_laptop_approval_and_authentication(h):
    device = enroll(h)
    assert h.http.get("/api/devices").status_code == 401
    assert Phone(h.http, "invalid").get("/api/devices").status_code == 401
    assert h.alice.post(device.user + "/pair", {"code": secrets.token_urlsafe(32)}).status_code == 404
    assert h.alice.post(device.user + "/pair", {"code": device.code}).status_code == 200
    assert h.bob.post(device.user + "/pair", {"code": device.code}).status_code == 404
    assert h.alice.get("/api/devices").json() == []
    assert h.http.post(device.agent + "/poll", headers=device.headers, json={"availability": "online", "ready": True}).status_code == 409
    assert h.http.post(device.agent + "/approve", headers=device.headers, json={"uid": "bob"}).status_code == 404
    assert h.http.post(device.agent + "/approve", headers=device.headers, json={"uid": "alice"}).status_code == 200
    assert h.alice.get("/api/devices").json()[0]["id"] == device.id


def test_expired_pairing_and_revoked_phone_session(h):
    device = enroll(h)
    h.clock[0] += PAIR_TTL + 1
    assert h.alice.post(device.user + "/pair", {"code": device.code}).status_code == 404
    assert h.alice.post("/api/sessions/revoke", {}).status_code == 200
    assert h.alice.get("/api/devices").status_code == 401
    assert h.bob.get("/api/devices").status_code == 200


def test_task_ownership_validation_duplicate_and_rate_limit(h):
    device = approve(h, enroll(h))
    body = submit(h, device)
    assert h.bob.get(device.user + "/tasks").status_code == 404
    assert h.bob.post(device.user + "/tasks", body).status_code == 404
    assert h.bob.post(device.user + "/revoke", {}).status_code == 404
    assert h.alice.post(device.user + "/tasks", {**body, "tool": "shell"}).status_code == 422
    assert h.alice.post(device.user + "/tasks", {**body, "text": " "}).status_code == 422
    assert h.alice.post(device.user + "/tasks", body).json()["id"] == body["request_id"]
    assert h.alice.post(device.user + "/tasks", {**body, "text": "different"}).status_code == 409
    for _ in range(7):
        submit(h, device)
    assert h.alice.post(device.user + "/tasks", {**body, "request_id": str(uuid4())}).status_code == 429
    assert len(h.alice.get(device.user + "/tasks").json()) == 8


def test_json_limits_handle_proxy_streams_without_a_length_header(h):
    device = approve(h, enroll(h))
    headers = {**h.alice.headers, "Content-Type": "application/json"}
    body = json.dumps({"request_id": str(uuid4()), "issued": int(h.clock[0]), "text": "Laptop status"}).encode()
    path = device.user + "/tasks"
    assert h.http.post(path, headers=headers, content=iter((body[:10], body[10:]))).status_code == 200
    assert h.http.post(path, headers=headers, content=iter((b"a" * 24000, b"b" * 25000))).status_code == 413


def test_cancellation_expiration_and_one_lease_per_laptop(h):
    device = approve(h, enroll(h))
    cancelled = submit(h, device)
    assert h.alice.post(device.user + "/tasks/" + cancelled["request_id"], {"approve": False}).json()["status"] == "cancelled"
    pending = submit(h, device)
    assert poll(h, device)["id"] == pending["request_id"]
    submit(h, device)
    assert poll(h, device) is None
    assert h.alice.post(device.user + "/tasks/" + pending["request_id"], {"approve": False}).status_code == 409
    h.clock[0] += TASK_TTL + 1
    assert poll(h, device) is None
    statuses = {item["status"] for item in h.alice.get(device.user + "/tasks").json()}
    assert statuses == {"expired", "uncertain", "cancelled"}


def test_heartbeat_offline_and_device_revocation(h):
    device = approve(h, enroll(h))
    status = lambda: h.alice.get("/api/devices").json()[0]["status"]
    assert status() == "offline"
    assert poll(h, device, "locked", ready=False) is None and status() == "locked"
    h.clock[0] += ONLINE_TTL + 1
    assert status() == "offline"
    submit(h, device)
    assert h.alice.post(device.user + "/revoke", {}).status_code == 200
    assert h.alice.get(device.user + "/tasks").json()[0]["status"] == "cancelled"
    assert h.http.get(device.agent + "/pair", headers=device.headers).status_code == 401
    assert status() == "revoked"


def test_credential_rotation_invalidates_old_token(h):
    device = approve(h, enroll(h))
    new = secrets.token_urlsafe(32)
    assert h.http.post(device.agent + "/rotate", headers=device.headers, json={"replacement": new}).status_code == 200
    assert h.http.get(device.agent + "/pair", headers=device.headers).status_code == 401
    assert h.http.get(device.agent + "/pair", headers={"Authorization": "Device " + new}).json()["active"]


def real_brain(monitor):
    from core.brain import Brain
    from core.tool_bus import ToolBus

    bus = ToolBus()
    bus.configure(inline_decls=[{"name": "system_status"}], inline_handler=lambda name, args: str(monitor()))
    return Brain(bus=bus)


def gateway(h, device, desktop, vault=None):
    class HTTP:
        def request(self, method, url, **kw):
            kw["follow_redirects"] = kw.pop("allow_redirects")
            kw.pop("timeout")
            return h.http.request(method, url, **kw)

    return Gateway(Client("https://testserver", session=HTTP()), device.profile, vault or Vault(), desktop)


def test_phone_status_through_real_brain_engine_and_runtime(h):
    # The real system monitor is safe and read-only. No Gemini account or desktop changes are needed.
    from actions.system_monitor import get_system_status

    device = approve(h, enroll(h))
    submit(h, device)
    connection = gateway(h, device, Desktop(real_brain(get_system_status), {}, status=lambda: "online"))
    connection.execute(connection.poll(), threading.Event())
    task = h.alice.get(device.user + "/tasks").json()[0]
    assert task["status"] == "completed"
    assert "CPU:" in task["result"] and "RAM:" in task["result"]
    assert "plan" not in task and "claim" not in task


def test_confirmation_and_locked_windows_do_not_launch(h, monkeypatch):
    launched = []
    monkeypatch.setattr("actions.open_app.open_windows_builtin", lambda alias: launched.append(alias) or "Opened Notepad.")
    device = approve(h, enroll(h))
    availability = ["online"]
    desk = Desktop(real_brain(lambda: {}), device.profile, status=lambda: availability[0], verify_app=lambda alias: True)
    connection = gateway(h, device, desk)
    submit(h, device, "Jarvis, open Notepad.")
    connection.execute(connection.poll(), threading.Event())
    task = h.alice.get(device.user + "/tasks").json()[0]
    assert task["status"] == "awaiting_confirmation" and "Notepad" in task["preview"]
    assert not launched and connection.poll() is None
    path = device.user + "/tasks/" + task["id"]
    assert h.bob.post(path, {"approve": True}).status_code == 404
    assert h.alice.post(path, {"approve": True}).status_code == 200
    availability[0] = "locked"
    connection.execute(connection.poll(), threading.Event())
    task = h.alice.get(device.user + "/tasks").json()[0]
    assert task["status"] == "failed" and task["error"] == "desktop_locked" and not launched
    availability[0] = "online"
    second = submit(h, device, "Open Notepad")["request_id"]
    connection.execute(connection.poll(), threading.Event())
    assert h.alice.post(device.user + "/tasks/" + second, {"approve": True}).status_code == 200
    connection.execute(connection.poll(), threading.Event())
    tasks = {task["id"]: task for task in h.alice.get(device.user + "/tasks").json()}
    assert launched == ["notepad"] and tasks[second]["status"] == "completed"


@pytest.mark.parametrize("plan", [
    {"type": "send_email", "value": "alice"},
    {"type": "open_app", "value": "powershell.exe"},
    {"type": "open_app", "value": "Notepad", "extra": "bypass"},
    {"type": "document_summary", "value": "../private.txt"},
    {"type": "search_files", "value": r"C:\Users"},
])
def test_model_cannot_expand_permissions(plan):
    brain = SimpleNamespace(remote_intent=lambda *a: plan)
    result = Desktop(brain, {}).process({"text": "model-generated action"})
    assert result["status"] == "failed" and result["error"] == "unsupported"


def test_plain_language_uses_existing_model_router_without_tool_access(monkeypatch):
    from core import llm_router

    calls = []

    def infer(messages, **kwargs):
        calls.append((messages, kwargs))
        return SimpleNamespace(text='{"type":"status","value":""}')

    monkeypatch.setattr(llm_router, "race", infer)
    desktop = Desktop(real_brain(lambda: {"ram_percent": 32}), {}, status=lambda: "online")
    result = desktop.process({"id": str(uuid4()), "text": "How busy is the computer back home?",
                              "expires": time.time() + 60, "lease_until": time.time() + 60})
    assert result["status"] == "completed" and "RAM: 32%" in result["result"]
    assert len(calls) == 1 and len(calls[0][0]) == 2 and "tools" not in calls[0][1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_windows_protected_profile_contains_no_plaintext_token(tmp_path):
    from integrations.credential_vault import CredentialVault
    from anywhere.gateway import PROFILE

    secret = secrets.token_urlsafe(32)
    vault = CredentialVault(tmp_path)
    vault.put(PROFILE, {"token": secret})
    assert secret.encode() not in (tmp_path / (PROFILE + ".bin")).read_bytes()
    assert CredentialVault(tmp_path).get(PROFILE)["token"] == secret


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path policy")
def test_file_results_cannot_escape_the_locally_approved_folder(tmp_path, monkeypatch):
    from core.file_index import INDEX

    approved = tmp_path / "approved"
    approved.mkdir()
    inside, outside = approved / "Physics.pdf", tmp_path / "Private.pdf"
    for path in (inside, outside):
        path.touch()
    monkeypatch.setattr(INDEX, "search", lambda *a, **k: {
        "hits": [SimpleNamespace(path=str(path)) for path in (inside, outside)],
    })
    desktop = Desktop(None, {"search_roots": [{"alias": "study", "path": str(approved.resolve())}]})
    assert desktop._search("PDF") == "study/Physics.pdf"


def test_approval_cannot_be_reused_after_local_doc_target_changes(monkeypatch):
    original = "C:/approved/original.txt"
    profile = {"token": "local protected token", "documents": {"notes": {"path": original}}}
    desktop = Desktop(real_brain(lambda: {}), profile)
    monkeypatch.setattr(desktop, "_run", lambda *args: pytest.fail("A changed target must not be read."))
    task = {"id": str(uuid4()), "text": "Summarize notes"}
    request = desktop.process(task)
    assert request["status"] == "awaiting_confirmation"
    profile["documents"]["notes"]["path"] = "C:/approved/replacement.txt"
    assert desktop.process({**task, "plan": request["plan"], "approved": True})["error"] == "approval_changed"


def test_retry_result_after_connection_loss_never_reexecutes(h, monkeypatch):
    device = approve(h, enroll(h))
    submit(h, device)
    desk = Desktop(real_brain(lambda: {"cpu_percent": 25}), {}, status=lambda: "online")
    seen = []
    execute = desk.process

    def capture(task):
        seen.append(task["id"])
        return execute(task)

    monkeypatch.setattr(desk, "process", capture)
    vault = Vault()
    connection = gateway(h, device, desk, vault)
    task = connection.poll()
    assert poll(h, device) is None
    send = connection.client.agent

    def network_drop(profile, operation, body):
        if operation == "finish":
            send(profile, operation, body)
            raise requests.ConnectionError("response lost")
        return send(profile, operation, body)

    monkeypatch.setattr(connection.client, "agent", network_drop)
    with pytest.raises(requests.ConnectionError):
        connection.execute(task, threading.Event())
    assert vault.get(OUTBOX)
    recovered = gateway(h, device, desk, vault)
    recovered.flush()
    assert not vault.get(OUTBOX) and recovered.poll() is None and seen == [task["id"]]
    assert h.alice.get(device.user + "/tasks").json()[0]["status"] == "completed"


def test_dropped_lease_becomes_uncertain_without_replaying(h):
    device = approve(h, enroll(h))
    submit(h, device)
    task = poll(h, device)
    h.clock[0] += LEASE_TTL + 1
    assert poll(h, device) is None
    result = h.alice.get(device.user + "/tasks").json()[0]
    assert result["id"] == task["id"] and result["status"] == "uncertain"


def test_production_delegates_signature_expiration_and_revocation_to_firebase(monkeypatch):
    from anywhere import relay

    calls = []

    def verify(token, *, app, check_revoked):
        calls.append((token, app, check_revoked))
        if token == "expired":
            raise ValueError("expired token")
        return {"uid": "alice"}

    admin = SimpleNamespace(initialize_app=lambda options: options["projectId"],
                            auth=SimpleNamespace(verify_id_token=verify),
                            firestore=SimpleNamespace(client=lambda app: None))
    monkeypatch.setitem(sys.modules, "firebase_admin", admin)
    monkeypatch.setattr(relay, "FirestoreStore", lambda client: MemoryStore())
    monkeypatch.delenv("FIREBASE_AUTH_EMULATOR_HOST", raising=False)
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "project")
    monkeypatch.setenv("FIREBASE_WEB_CONFIG_JSON", json.dumps({"projectId": "project", "apiKey": "public"}))
    monkeypatch.setenv("JARVIS_ENROLL_SECRET", "z" * 40)
    monkeypatch.setenv("JARVIS_ALLOWED_UID", "alice")
    with TestClient(relay.production()) as http:
        assert Phone(http, "work").get("/api/devices").status_code == 200
        assert Phone(http, "expired").get("/api/devices").status_code == 401
    assert calls == [("work", "project", True), ("expired", "project", True)]


def test_mobile_assets_are_served_without_caching_private_data(h):
    page = h.http.get("/")
    assert page.status_code == 200 and "JARVIS Anywhere" in page.text
    assert page.headers["cache-control"] == "no-store"
    for name in ("manifest.webmanifest", "app.js", "style.css", "icon-192.png", "icon-512.png"):
        assert h.http.get("/assets/" + name).status_code == 200
    assert h.http.get("/sw.js").status_code == 200
    assert h.http.get("/assets/arbitrary.txt").status_code == 404


def test_mobile_chromium_can_submit_and_read_a_laptop_task(h, monkeypatch):
    import os
    import socket
    import uvicorn
    from playwright.sync_api import Error, sync_playwright

    if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        pytest.skip("Install the test Chromium browser first.")
    device = approve(h, enroll(h))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(h.app, access_log=False, log_level="warning", lifespan="off"))
        worker = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        worker.start()
        try:
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch()
                except Error as failure:
                    if "Executable doesn't exist" in str(failure):
                        pytest.skip("The configured Chromium browser is not installed.")
                    raise
                with browser:
                    page = browser.new_page(viewport={"width": 393, "height": 852}, is_mobile=True, has_touch=True)
                    page.add_init_script("""
                        window.SpeechRecognition = class {
                          start() { window.microphoneStarts = (window.microphoneStarts || 0) + 1; }
                          stop() {
                            this.onresult({results: [[{transcript: "Open Notepad"}]]});
                            this.onend();
                          }
                          abort() { this.onend(); }
                        };
                    """)
                    for _ in range(100):
                        if server.started:
                            break
                        time.sleep(0.02)
                    page.goto(url)
                    page.get_by_label("Local demo token").fill("alice")
                    page.get_by_role("button", name="Sign in").click()
                    page.get_by_role("combobox", name="Laptop").wait_for()
                    page.get_by_label("Command for Jarvis").fill("Check my laptop status")
                    page.get_by_role("button", name="Run command", exact=True).click()
                    page.get_by_text("Queued", exact=True).wait_for()
                    real = Gateway(Client(url, local=True), device.profile, Vault(),
                                   Desktop(real_brain(lambda: {"cpu_percent": 25}), {}, status=lambda: "online"))
                    real.execute(real.poll(), threading.Event())
                    page.get_by_text("Completed", exact=True).wait_for(timeout=12000)
                    assert page.get_by_text("CPU: 25%", exact=False).is_visible()
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                    assert page.evaluate("window.microphoneStarts || 0") == 0
                    page.get_by_role("button", name="Speak", exact=True).click()
                    page.get_by_role("button", name="Stop listening", exact=True).click()
                    assert page.get_by_label("Command for Jarvis").input_value() == "Open Notepad"
                    assert page.evaluate("window.microphoneStarts") == 1
                    assert len(h.alice.get(device.user + "/tasks").json()) == 1
                    question = "How does a rainbow form?"
                    answer = "Sunlight refracts and reflects inside water droplets."
                    def answer_only(messages, **options):
                        assert [message["role"] for message in messages] == ["system", "user"]
                        assert messages[-1]["content"] == question
                        return SimpleNamespace(text=answer)
                    monkeypatch.setattr("core.llm_router.race", answer_only)
                    page.get_by_label("Question or command for Jarvis").fill(question)
                    page.get_by_role("button", name="Ask", exact=True).click()
                    page.get_by_text("Queued", exact=True).wait_for()
                    real.execute(real.poll(), threading.Event())
                    page.get_by_text(answer, exact=True).wait_for(timeout=12000)
                    page.get_by_label("Question context").select_option(label=question)
                    followup = "Explain that in one sentence."
                    def answer_followup(messages, **options):
                        assert messages[1:] == [{"role": "user", "content": question},
                                                {"role": "assistant", "content": answer},
                                                {"role": "user", "content": followup}]
                        return SimpleNamespace(text="Water droplets separate sunlight into colors.")
                    monkeypatch.setattr("core.llm_router.race", answer_followup)
                    page.get_by_label("Question or command for Jarvis").fill(followup)
                    page.get_by_role("button", name="Ask", exact=True).click()
                    page.get_by_text("Queued", exact=True).wait_for()
                    real.execute(real.poll(), threading.Event())
                    page.get_by_text("Water droplets separate sunlight into colors.", exact=True).wait_for(timeout=12000)
        finally:
            server.should_exit = True
            worker.join(5)


def test_question_retry_cannot_turn_into_a_command(h, monkeypatch):
    device = approve(h, enroll(h))
    body = {"request_id": str(uuid4()), "issued": int(h.clock[0]), "text": "Open Notepad", "mode": "question"}
    path = device.user + "/tasks"
    assert h.alice.post(path, body).status_code == 200
    assert h.alice.post(path, body).status_code == 200
    assert h.alice.post(path, {**body, "mode": "command"}).status_code == 409
    from core.llm_router import LLMError
    def unavailable(*args, **kwargs):
        raise LLMError("No model available.", "slow")
    monkeypatch.setattr("core.llm_router.race", unavailable)
    connection = gateway(h, device, Desktop(None, {}, status=lambda: "online"))
    connection.execute(connection.poll(), threading.Event())
    task, = h.alice.get(path).json()
    assert (task["status"], task["error"]) == ("failed", "answer_unavailable")


def test_follow_up_scope_and_deletion(h):
    device, other = approve(h, enroll(h)), approve(h, enroll(h))
    path = device.user + "/tasks"
    body = {"request_id": str(uuid4()), "issued": int(h.clock[0]), "mode": "question", "text": "Explain stars"}
    parent = h.alice.post(path, body).json()["id"]
    child = {**body, "request_id": str(uuid4()), "reply_to": parent, "text": "How hot are they?"}
    assert h.alice.post(path, child).status_code == 409
    claimed = poll(h, device)
    assert h.http.post(device.agent + "/finish", headers=device.headers, json={
        "task_id": parent, "claim": claimed["claim"], "status": "completed", "result": "Balls of hot plasma."}).is_success
    assert h.bob.post(path, child).status_code == 404
    assert h.alice.post(other.user + "/tasks", child).status_code == 409
    assert h.alice.post(path, {**child, "mode": "command"}).status_code == 422
    assert h.alice.post(path, child).is_success
    assert h.alice.post(path, {**child, "reply_to": None}).status_code == 409
    assert h.alice.post(device.user + "/history/clear", {}).is_success
    assert poll(h, device) is None
    remaining, = h.alice.get(path).json()
    assert remaining["error"] == "answer_unavailable"


def test_clear_finished_history_keeps_active_tasks_and_checks_owner(h):
    device = approve(h, enroll(h))
    submit(h, device)
    task = poll(h, device)
    done = h.http.post(device.agent + "/finish", headers=device.headers,
                       json={"task_id": task["id"], "claim": task["claim"], "status": "completed", "result": "ok"})
    assert done.status_code == 200, done.text
    submit(h, device, "Jarvis, open Notepad.")                  # still queued
    assert h.bob.post(device.user + "/history/clear", {}).status_code == 404
    cleared = h.alice.post(device.user + "/history/clear", {})
    assert cleared.status_code == 200 and cleared.json() == {"removed": 1}
    assert [t["status"] for t in h.alice.get(device.user + "/tasks").json()] == ["queued"]
    assert h.alice.post(device.user + "/history/clear", {}).json() == {"removed": 0}
