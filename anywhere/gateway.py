"""Windows outbound client. One task at a time; the outbox only retries delivery."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import requests

from .desktop import Desktop

PROFILE = "jarvis-anywhere"
OUTBOX = "jarvis-anywhere-outbox"


def server_url(value, local=False):
    url = urlsplit(value)
    if url.path not in {"", "/"} or url.query or url.fragment or not url.hostname or url.username or url.password:
        raise ValueError("Enter the base address of the relay.")
    if url.scheme != "https" and not (local and url.scheme == "http" and url.hostname == "127.0.0.1"):
        raise ValueError("The relay must use HTTPS. HTTP is available only for local tests on 127.0.0.1.")
    return url.geturl().rstrip("/")


class Client:
    def __init__(self, server, *, local=False, session=None):
        self.server = server_url(server, local)
        self.session = session if session is not None else requests.Session()

    def request(self, path, body=None, headers=None):
        response = self.session.request("GET" if body is None else "POST", self.server + path,
                                        json=body, headers=headers, timeout=(4, 12), allow_redirects=False)
        if 300 <= response.status_code < 400:
            raise requests.RequestException("Redirected relay request.")
        response.raise_for_status()
        return response.json()

    def agent(self, profile, operation, body=None, *, token=None):
        return self.request(f"/api/agent/{profile['id']}/{operation}", body,
                            {"Authorization": "Device " + (token if token is not None else profile["token"])})


_relay_state = "Not paired in this running session."


def relay_status():
    return _relay_state


class Gateway:
    def __init__(self, client, profile, vault, desktop, *, local_busy=lambda: False):
        self.client, self.profile, self.vault, self.desktop = client, profile, vault, desktop
        self.local_busy = local_busy

    def flush(self):
        pending = self.vault.get(OUTBOX)
        if not pending:
            return
        if pending["device"] != self.profile["id"]:
            self.vault.delete(OUTBOX)
            return
        try:
            self.client.agent(self.profile, "finish", pending["payload"])
        except requests.HTTPError as exc:
            if exc.response.status_code not in (404, 409):
                raise
            # Revoked, expired or superseded lease. A result is never a new execution.
        self.vault.delete(OUTBOX)

    def poll(self, ready=True):
        state = self.desktop.status()
        busy = not ready or self.desktop.running.locked() or self.local_busy()
        return self.client.agent(self.profile, "poll", {"availability": "busy" if busy and state == "online" else state,
                                                        "ready": not busy})["task"]

    def execute(self, task, stop):
        # The separate worker lets the relay keep showing the laptop's real status during model or tool calls.
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(self.desktop.process, task)
            while not future.done() and not stop.is_set():
                try:
                    future.exception(timeout=5)
                except TimeoutError:
                    try:
                        self.poll(ready=False)
                    except (requests.RequestException, ValueError):
                        pass
            try:
                result = future.result()
            except Exception as exc:
                print(f"[Anywhere] Task failed ({type(exc).__name__}).")
                result = self.desktop.result("failed", "Jarvis could not process this request.", "execution_failed")
        payload = {"task_id": task["id"], "claim": task["claim"], **result}
        self.vault.put(OUTBOX, {"device": self.profile["id"], "payload": payload})
        self.flush()

    def run(self, stop):
        global _relay_state
        _relay_state = "Paired · connecting to relay"
        backoff = 2
        while not stop.is_set():
            try:
                self.flush()
                task = self.poll()
                mode = "local demo relay" if self.profile.get("local") else "private relay"
                _relay_state = f"Connected to the {mode} · last check succeeded"
                backoff = 2
                if task:
                    self.execute(task, stop)
                else:
                    stop.wait(3)
            except (requests.RequestException, ValueError) as exc:
                _relay_state = "Relay unavailable · retrying connection"
                if isinstance(exc, requests.HTTPError) and exc.response.status_code in (401, 403, 409):
                    _relay_state = "Pairing inactive, expired, or revoked"
                    print("[Anywhere] Pairing is inactive, expired or revoked.")
                    return
                stop.wait(backoff)
                backoff = min(10, backoff * 2)


# Set when the pairing changes (approved or disconnected in Ultimate → Anywhere), so the
# running gateway stops and re-reads the protected profile without restarting Jarvis.
_restart = threading.Event()


def request_restart():
    _restart.set()


async def run_in_jarvis(brain):
    """Keep the outbound gateway running for as long as this laptop has an approved pairing.
    Without one it only re-reads the local protected profile every few seconds: no network traffic."""
    from integrations.credential_vault import VAULT

    from . import private

    global _relay_state
    try:
        while True:
            _restart.clear()
            # Private Tailscale mode: the relay itself runs inside Jarvis on 127.0.0.1.
            if private.settings(VAULT).get("enabled"):
                if not private.RELAY.running():
                    await asyncio.to_thread(private.RELAY.start, VAULT)
                    await asyncio.sleep(0.5)
            elif private.RELAY.thread is not None:
                await asyncio.to_thread(private.RELAY.stop)
            profile = VAULT.get(PROFILE)
            if not profile or not profile.get("active"):
                _relay_state = ("Pairing in progress · approve the phone in Ultimate → Anywhere" if profile
                                else "Not paired in this running session.")
                await asyncio.to_thread(_restart.wait, 5)
                continue
            client = Client(profile["server"], local=profile.get("local", False))
            gateway = Gateway(client, profile, VAULT, Desktop(brain, profile), local_busy=brain.bus.busy_with_voice_tool)
            print("[Anywhere] Outbound gateway started.")
            await asyncio.to_thread(gateway.run, _restart)
            if not _restart.is_set():
                # Revoked or expired on the relay: check again later or as soon as the pairing changes.
                await asyncio.to_thread(_restart.wait, 60)
    finally:
        _restart.set()                # lets a thread still waiting above finish at shutdown
