"""Pairing steps shared by the Ultimate → Anywhere panel (and usable from the CLI).

The flow is the same as `python -m anywhere pair`: the laptop enrolls with the relay's
enrollment secret, the phone claims the five-minute private link, and the laptop owner
approves the exact account that claimed it. Nothing here runs a task or opens a port.
"""
import secrets
import time

from .gateway import OUTBOX, PROFILE, Client, request_restart
from .queue import PAIR_TTL


def profile(vault):
    return vault.get(PROFILE) or None


def link(record):
    """The private pairing link the phone opens (also encoded in the QR code). In private
    Tailscale mode the laptop talks to 127.0.0.1 while the phone uses the tailnet HTTPS name."""
    return f"{record.get('public') or record['server']}/#pair={record['id']}&code={record['pair_code']}"


def start_private(vault, name, public):
    """Pair through the relay running inside Jarvis (Tailscale mode). No secret to type:
    only this Jarvis process knows the enrollment secret."""
    from . import private

    if not private.RELAY.running():
        raise ValueError("The private relay is not running yet. Keep Jarvis open and try again in a moment.")
    if not (public or "").startswith("https://"):
        raise ValueError("Tailscale has no HTTPS name for this laptop yet.")
    start(vault, private.local_url(private.RELAY.port), private.RELAY.enroll_secret, name, local=True)
    record = vault.get(PROFILE)
    record["public"] = public.rstrip("/")
    vault.put(PROFILE, record)
    return link(record)


def seconds_left(record):
    started = record.get("pair_started")
    return None if started is None else max(0, int(started + PAIR_TTL - time.time()))


def start(vault, server, enroll_secret, name, *, local=False):
    """Enroll this laptop and return the pairing link. The secret is used once and not stored."""
    if vault.get(PROFILE):
        raise ValueError("This laptop already has a pairing. Disconnect it first.")
    name = (name or "").strip()[:60]
    if not name or not name.isprintable():
        raise ValueError("Enter a laptop name.")
    if len(enroll_secret or "") < 32:
        raise ValueError("The enrollment secret is at least 32 characters.")
    client = Client(server, local=local)
    code, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    reply = client.request("/api/enroll", {"name": name, "code": code, "token": token},
                           {"X-Enroll-Key": enroll_secret})
    record = {"server": client.server, "local": local, "id": reply["id"], "token": token,
              "active": False, "pair_code": code, "pair_started": time.time()}
    vault.put(PROFILE, record)
    return link(record)


def check(vault):
    """Ask the relay whether a phone has claimed the link: {'candidate': {...}|None, 'active': bool}."""
    record = vault.get(PROFILE)
    if not record or record.get("active"):
        raise ValueError("No pending pairing.")
    return Client(record["server"], local=record.get("local", False)).agent(record, "pair")


def approve(vault, uid):
    """Approve the account shown on the laptop. Only that exact account becomes the owner."""
    record = vault.get(PROFILE)
    if not record or record.get("active"):
        raise ValueError("No pending pairing.")
    Client(record["server"], local=record.get("local", False)).agent(record, "approve", {"uid": uid})
    record.pop("pair_code", None)
    record.pop("pair_started", None)
    record["active"] = True
    vault.put(PROFILE, record)
    request_restart()                 # the running gateway picks the new pairing up without restarting Jarvis


def disconnect(vault):
    """Forget this laptop's pairing locally and stop the running gateway. Revoke it from the phone as well."""
    vault.delete(PROFILE)
    vault.delete(OUTBOX)
    request_restart()
