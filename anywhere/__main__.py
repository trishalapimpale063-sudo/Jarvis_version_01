"""Local pairing, protected settings and a loopback-only demonstration relay."""
import argparse
import getpass
import secrets
import socket
import time
from pathlib import Path

import requests

from .desktop import ALIAS
from .gateway import Client, OUTBOX, PROFILE


def save_pairing(args, vault):
    if vault.get(PROFILE):
        raise ValueError("A profile already exists. Resume approval or disconnect before pairing again.")
    client = Client(args.server, local=args.local)
    secret = getpass.getpass("Relay enrollment secret: ")
    code, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    reply = client.request("/api/enroll", {"name": args.name, "code": code, "token": token}, {"X-Enroll-Key": secret})
    vault.put(PROFILE, {"server": client.server, "local": args.local, "id": reply["id"],
                        "token": token, "active": False, "pair_code": code})
    approve_pairing(vault)


def approve_pairing(vault):
    profile = vault.get(PROFILE)
    if not profile or profile["active"]:
        raise ValueError("No pending pairing.")
    client = Client(profile["server"], local=profile["local"])
    status = client.agent(profile, "pair")
    if not status["candidate"]:
        print("Open this private link on your phone and sign in. The link expires five minutes after it was created.")
        print(f"{client.server}/#pair={profile['id']}&code={profile['pair_code']}")
        input("After selecting Pair on your phone, press Enter here: ")
        status = client.agent(profile, "pair")
    account = status["candidate"]
    if not account:
        raise ValueError("No phone has requested pairing yet. Run the approve command after claiming the link.")
    print(f"Pairing request from {account['email']!r} (account ID {account['uid']!r}).")
    if not status["active"]:
        if input("If this is your account, type approve: ").strip() != "approve":
            raise ValueError("Pairing still requires laptop approval.")
        client.agent(profile, "approve", {"uid": account["uid"]})
    profile.pop("pair_code", None)
    profile["active"] = True
    vault.put(PROFILE, profile)
    print("Paired. Start or restart Jarvis to connect.")


def rotate(vault, profile):
    client = Client(profile["server"], local=profile["local"])
    replacement = profile.get("next_token") or secrets.token_urlsafe(32)
    # Save both values encrypted before sending. If the response is lost, the new token can prove it worked.
    profile["next_token"] = replacement
    vault.put(PROFILE, profile)
    try:
        client.agent(profile, "pair", token=replacement)
    except requests.HTTPError as exc:
        if exc.response.status_code != 401:
            raise
        client.agent(profile, "rotate", {"replacement": replacement})
    profile["token"] = profile.pop("next_token")
    vault.put(PROFILE, profile)
    print("Credential rotated. Restart Jarvis.")


def allow(args, vault, profile):
    alias = args.alias.strip().lower()
    if not ALIAS.fullmatch(alias):
        raise ValueError("Use a short alias with letters, numbers, spaces or hyphens.")
    path = Path(args.path).expanduser().resolve(strict=True)
    if not path.drive or path.drive.startswith("\\\\") or path.parent == path:
        raise ValueError("Approve a specific local folder or document.")
    record = {"alias": alias, "path": str(path)}
    if args.kind == "documents":
        if not path.is_file() or path.suffix.lower() not in {".txt", ".md"}:
            raise ValueError("Approve a UTF-8 .txt or .md document.")
    elif not path.is_dir():
        raise ValueError("Approve an existing directory.")
    if args.kind == "search_roots":
        profile[args.kind] = [r for r in profile.get(args.kind, []) if r["alias"] != alias] + [record]
    else:
        profile.setdefault(args.kind, {})[alias] = record
    vault.put(PROFILE, profile)
    print("Saved the local permission. Restart Jarvis to use it.")


def local_relay(port):
    import uvicorn

    from .queue import Queue
    from .relay import create_app
    from .store import MemoryStore

    login, enroll = secrets.token_urlsafe(32), secrets.token_urlsafe(32)

    def verify(token):
        if not secrets.compare_digest(token, login):
            raise ValueError("Invalid local token")
        return {"uid": "local-demo", "email": "Local demo", "auth_time": time.time()}

    print(f"Open http://127.0.0.1:{port} on this laptop. Data is erased when this relay stops.", flush=True)
    print(f"Local demo sign-in token: {login}\nRelay enrollment secret: {enroll}", flush=True)
    uvicorn.run(create_app(Queue(MemoryStore()), verify, enroll, {}, local=True), host="127.0.0.1",
                port=port, access_log=False)


def main():
    cli = argparse.ArgumentParser(description="Configure JARVIS Anywhere on this Windows account")
    sub = cli.add_subparsers(dest="command", required=True)
    pair = sub.add_parser("pair")
    pair.add_argument("--server", required=True)
    pair.add_argument("--name", default=socket.gethostname()[:60])
    pair.add_argument("--local", action="store_true")
    for command in ("approve", "rotate", "disconnect", "show"):
        sub.add_parser(command)
    grant = sub.add_parser("allow")
    grant.add_argument("kind", choices=["search_roots", "projects", "documents"])
    grant.add_argument("alias")
    grant.add_argument("path")
    revoke = sub.add_parser("remove")
    revoke.add_argument("kind", choices=["search_roots", "projects", "documents"])
    revoke.add_argument("alias")
    dev = sub.add_parser("local-relay")
    dev.add_argument("--port", type=int, default=8765)
    args = cli.parse_args()
    if args.command == "local-relay":
        local_relay(args.port)
        return

    from integrations.credential_vault import VAULT, VaultError

    try:
        profile = VAULT.get(PROFILE)
        if args.command == "pair":
            save_pairing(args, VAULT)
        elif args.command == "approve":
            approve_pairing(VAULT)
        elif args.command == "disconnect":
            VAULT.delete(PROFILE)
            VAULT.delete(OUTBOX)
            print("Local connection removed. Stop the running app or restart it. Revoke the laptop from the phone too.")
        elif not profile or not profile["active"]:
            raise ValueError("Pair the laptop first.")
        elif args.command == "rotate":
            rotate(VAULT, profile)
        elif args.command == "allow":
            allow(args, VAULT, profile)
        elif args.command == "remove":
            alias = args.alias.strip().lower()
            if args.kind == "search_roots":
                profile[args.kind] = [r for r in profile.get(args.kind, []) if r["alias"] != alias]
            else:
                profile.get(args.kind, {}).pop(alias, None)
            VAULT.put(PROFILE, profile)
            print("Permission removed. Restart Jarvis.")
        else:
            print(f"Relay: {profile['server']}\nLaptop: {profile['id']}")
            print("Search folders:", ", ".join(r["alias"] for r in profile.get("search_roots", [])) or "none")
            print("Projects:", ", ".join(profile.get("projects", {})) or "none")
            print("Documents:", ", ".join(profile.get("documents", {})) or "none")
    except (ValueError, VaultError, requests.RequestException, OSError) as exc:
        cli.exit(1, f"Anywhere setup did not complete ({exc}).\n")


if __name__ == "__main__":
    main()
