"""Private relay on this laptop, shared only with your own devices through Tailscale.

No cloud account, card or public port: the relay listens on 127.0.0.1 inside Jarvis, and
`tailscale serve` (not Funnel) publishes it over HTTPS to devices signed in to *your* tailnet.
Tailscale attaches the signed-in user to every request it proxies (and strips any copy a client
sent), so the phone needs no password; pairing still has to be approved on the laptop.

Relay state (laptop record, token hashes, task history) is kept in the Windows-protected
credential vault, so pairing survives restarts.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from copy import deepcopy

from .queue import Queue, require
from .store import MemoryStore

SETTINGS = "jarvis-anywhere-private"      # {"enabled": bool, "port": int, "session_key": str}
STATE = "jarvis-anywhere-relay-state"     # persisted relay records
DEFAULT_PORT = 8767
SESSION_TTL = 12 * 3600
_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


# ── settings ─────────────────────────────────────────────────────────────────
def settings(vault):
    return dict(vault.get(SETTINGS) or {})


def enable(vault, port=DEFAULT_PORT):
    current = settings(vault)
    current.update(enabled=True, port=int(current.get("port") or port))
    current.setdefault("session_key", secrets.token_urlsafe(32))
    vault.put(SETTINGS, current)
    return current


def disable(vault):
    current = settings(vault)
    if current:
        current["enabled"] = False
        vault.put(SETTINGS, current)


def local_url(port):
    return f"http://127.0.0.1:{int(port)}"


# ── persisted store ──────────────────────────────────────────────────────────
class VaultStore(MemoryStore):
    """MemoryStore whose records are saved to the protected vault after every change."""

    VOLATILE = ("seen", "availability")      # heartbeat fields: saved at most once a minute

    def __init__(self, vault, key=STATE, clock=time.monotonic):
        super().__init__()
        self.vault, self.key, self.clock = vault, key, clock
        saved = vault.get(key) or {}
        self.records = deepcopy(saved.get("records", {})) if isinstance(saved, dict) else {}
        self._saved_at = clock()

    def _stable(self, records):
        return {k: {f: v for f, v in r.items() if f not in self.VOLATILE} for k, r in records.items()}

    def change(self, key, update):
        with self.lock:
            before = deepcopy(self.records)
            answer = super().change(key, update)
            if self.records != before and (self._stable(self.records) != self._stable(before)
                                           or self.clock() - self._saved_at > 60):
                self.vault.put(self.key, {"records": self.records})
                self._saved_at = self.clock()
            return answer


# ── phone sessions from the Tailscale identity ──────────────────────────────
def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Sessions:
    def __init__(self, key, clock=time.time):
        self.key, self.clock = key, clock

    def _sign(self, payload):
        return hmac.new(self.key.encode(), payload, hashlib.sha256).hexdigest()

    def issue(self, request):
        login = request.headers.get("Tailscale-User-Login", "").strip()
        require(0 < len(login) <= 254 and login.isprintable() and " " not in login, 401, "tailnet_auth",
                "Open this page through Tailscale on your own device.")
        now = int(self.clock())
        payload = json.dumps({"u": login, "i": now, "e": now + SESSION_TTL}, separators=(",", ":")).encode()
        return {"token": _b64(payload) + "." + self._sign(payload), "email": login, "expires": now + SESSION_TTL}

    def verify(self, token):
        body, _, sig = token.partition(".")
        payload = _unb64(body)
        if not hmac.compare_digest(self._sign(payload), sig):
            return None
        data = json.loads(payload)
        if data["e"] <= self.clock():
            return None
        return {"uid": data["u"], "email": data["u"], "auth_time": data["i"]}

    def revoke_all(self, _uid=None):
        self.key = secrets.token_urlsafe(32)


def tailnet_app(vault, enroll_secret, *, clock=time.time):
    from .relay import create_app

    conf = enable(vault) if not settings(vault).get("session_key") else settings(vault)
    sessions = Sessions(conf["session_key"], clock)

    def revoke(uid):
        sessions.revoke_all(uid)
        current = settings(vault)
        current["session_key"] = sessions.key
        vault.put(SETTINGS, current)

    return create_app(Queue(VaultStore(vault), clock=clock), sessions.verify, enroll_secret, {},
                      revoke_sessions=revoke, session_issuer=sessions.issue)


# ── the relay inside Jarvis ─────────────────────────────────────────────────
class PrivateRelay:
    def __init__(self):
        self.server = self.thread = None
        self.port = None
        self.enroll_secret = secrets.token_urlsafe(32)   # in memory only; only this process enrolls
        self.error = ""

    def running(self):
        return self.thread is not None and self.thread.is_alive() and self.server is not None and self.server.started

    def start(self, vault):
        if self.thread is not None and self.thread.is_alive():
            return
        import uvicorn

        port = int(settings(vault).get("port") or DEFAULT_PORT)
        app = tailnet_app(vault, self.enroll_secret)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False,
                                proxy_headers=False, server_header=False)
        self.server, self.port, self.error = uvicorn.Server(config), port, ""

        def serve():
            try:
                self.server.run()
            except BaseException as exc:                 # a busy port must not take Jarvis down
                self.error = f"{type(exc).__name__}: {exc}"

        self.thread = threading.Thread(target=serve, name="anywhere-private-relay", daemon=True)
        self.thread.start()

    def stop(self):
        if self.server is not None:
            self.server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.server = self.thread = None


RELAY = PrivateRelay()


# ── Tailscale on this PC ────────────────────────────────────────────────────
def tailscale_exe():
    found = shutil.which("tailscale")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
        path = os.path.join(base, "Tailscale", "tailscale.exe") if base else ""
        if path and os.path.isfile(path):
            return path
    return None


def _ts(*args, timeout=8):
    exe = tailscale_exe()
    if not exe:
        return None
    try:
        out = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, **_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out


def tailscale_state():
    """{'installed', 'running', 'dns', 'https', 'login'} for the checklist in Ultimate → Anywhere."""
    state = {"installed": tailscale_exe() is not None, "running": False, "dns": "", "https": False, "login": ""}
    out = _ts("status", "--json")
    if out is None or out.returncode != 0:
        return state
    try:
        data = json.loads(out.stdout)
    except ValueError:
        return state
    me = data.get("Self") or {}
    state["running"] = data.get("BackendState") == "Running"
    state["dns"] = (me.get("DNSName") or "").rstrip(".")
    state["https"] = bool(data.get("CertDomains"))
    user = (data.get("User") or {}).get(str(me.get("UserID")), {})
    state["login"] = user.get("LoginName", "")
    return state


def public_url(state=None):
    state = state or tailscale_state()
    return f"https://{state['dns']}" if state.get("dns") else ""


def serve_target(port):
    return local_url(port)


def _share_status(port):
    """Classify the existing HTTPS listener before claiming it for Anywhere."""
    out = _ts("serve", "status", "--json")
    if out is None or out.returncode != 0:
        return "unknown"
    try:
        data = json.loads(out.stdout)
    except ValueError:
        return "unknown"
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return "unknown"
    if any(enabled and host.endswith(":443") for host, enabled in (data.get("AllowFunnel") or {}).items()):
        return "public"
    listener = (data.get("TCP") or {}).get("443")
    sites = [web for host, web in (data.get("Web") or {}).items() if host.endswith(":443")]
    if not sites and listener is None:
        return "available"
    if (listener or {}).get("HTTPS") and len(sites) == 1:
        root = (sites[0].get("Handlers") or {}).get("/") or {}
        if (root.get("Proxy") or "").rstrip("/") == serve_target(port):
            return "ready"
    return "occupied"


def serving(port):
    return _share_status(port) == "ready"


def share(port):
    """Publish the relay to this tailnet only (HTTPS 443 → 127.0.0.1:port). Never uses Funnel."""
    status = _share_status(port)
    if status == "ready":
        return "Anywhere is already shared on your private network."
    if status == "public":
        raise RuntimeError("Tailscale Funnel is public on port 443. Disable Funnel before sharing Anywhere.")
    if status == "occupied":
        raise RuntimeError("Port 443 already serves another application. Review Tailscale Serve before sharing Anywhere.")
    if status != "available":
        raise RuntimeError("Could not verify Tailscale Serve settings. Check Tailscale and try again.")
    out = _ts("serve", "--bg", "--yes", "--https=443", serve_target(port), timeout=30)
    if out is None:
        raise RuntimeError("Tailscale is not installed.")
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout or "tailscale serve failed").strip()[:400])
    return out.stdout.strip()


def unshare():
    out = _ts("serve", "--yes", "--https=443", "off", timeout=20)
    return out is not None and out.returncode == 0
