"""
integrations/credential_vault.py — where connector secrets live (OAuth tokens, bot tokens, client secrets).

Never in config/*.json. Each connector's secrets are one JSON object encrypted with Windows DPAPI (CryptProtectData,
bound to this Windows user account) and written to config/vault/<connector>.bin. Another Windows user, another PC or a
copied file cannot decrypt it. Ordinary, non-secret connector settings stay in config/integrations.json.

    VAULT.put("gmail", {"refresh_token": "...", "client_secret": "..."})
    VAULT.get("gmail") -> dict      VAULT.delete("gmail")      redact(text) -> text with every stored secret masked

JARVIS_VAULT_DIR moves the folder (the tests use a scratch folder).
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

_ENTROPY = b"JARVIS-integrations-v1"
_lock = threading.RLock()
# DPAPI NTE_BAD_KEY_STATE: the file was encrypted by another Windows account or PC (for example a project folder
# copied to a new laptop). That is permanent for this user; no retry can ever read it.
_FOREIGN_KEY = -2146893813


def _foreign(exc: Exception) -> bool:
    code = getattr(exc, "winerror", None)
    if code is None and getattr(exc, "args", None):
        code = exc.args[0]
    return code == _FOREIGN_KEY


def _base() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


class VaultError(Exception):
    pass


def _protect(data: bytes) -> bytes:
    if sys.platform != "win32":
        raise VaultError("Protected credential storage needs Windows (DPAPI).")
    import win32crypt
    return win32crypt.CryptProtectData(data, "JARVIS connector secrets", _ENTROPY, None, None, 0x01)   # UI_FORBIDDEN


def _unprotect(blob: bytes) -> bytes:
    import win32crypt
    return win32crypt.CryptUnprotectData(blob, _ENTROPY, None, None, 0x01)[1]


class CredentialVault:
    def __init__(self, folder: Path | None = None):
        self.dir = Path(folder) if folder else Path(os.environ.get("JARVIS_VAULT_DIR") or _base() / "config" / "vault")
        self._known: dict[str, dict] = {}

    def _path(self, cid: str) -> Path:
        if not re.match(r"^[a-z0-9_.-]{1,80}$", cid):
            raise VaultError(f"bad connector id {cid!r}")
        return self.dir / f"{cid}.bin"

    def get(self, cid: str) -> dict:
        with _lock:
            p = self._path(cid)
            if not p.exists():
                return {}
            try:
                data = json.loads(_unprotect(p.read_bytes()).decode("utf-8"))
            except Exception as e:
                if _foreign(e):
                    # Readable only by the account/PC that wrote it. Raising here forever would also block the
                    # "reconnect" it asks for (pairing and connecting read the old record first), so set the file
                    # aside - never delete it - and treat the connector as not connected.
                    moved = self._set_aside(p, e)
                    self._known.pop(cid, None)
                    print(f"[Vault] {cid}: saved by another PC or Windows account, so it cannot be read here. "
                          f"Moved to {moved.name}; reconnect it.", flush=True)
                    return {}
                raise VaultError(f"the stored secrets for {cid} could not be decrypted ({type(e).__name__}); reconnect it") from e
            self._known[cid] = data if isinstance(data, dict) else {}
            return dict(self._known[cid])

    def _set_aside(self, p: Path, cause: Exception) -> Path:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = p.with_name(f"{p.name}.unreadable-{stamp}")
        n = 1
        while target.exists():
            n += 1
            target = p.with_name(f"{p.name}.unreadable-{stamp}-{n}")
        try:
            os.replace(p, target)
        except OSError as e:
            raise VaultError(f"the stored secrets for {p.stem} were saved by another PC or Windows account and "
                             f"could not be moved aside ({type(e).__name__}); reconnect it") from cause
        return target

    def put(self, cid: str, data: dict) -> None:
        with _lock:
            blob = _protect(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self._path(cid).with_suffix(".tmp")
            tmp.write_bytes(blob)
            os.replace(tmp, self._path(cid))
            self._known[cid] = dict(data)

    def update(self, cid: str, **fields) -> dict:
        with _lock:
            data = self.get(cid)
            data.update({k: v for k, v in fields.items() if v is not None})
            self.put(cid, data)
            return data

    def delete(self, cid: str) -> bool:
        with _lock:
            self._known.pop(cid, None)
            p = self._path(cid)
            if p.exists():
                p.unlink()
                return True
            return False

    def secrets_in_memory(self) -> list[str]:
        out = []
        for d in self._known.values():
            for v in d.values():
                if isinstance(v, str) and len(v) >= 8:
                    out.append(v)
                elif isinstance(v, dict):
                    out += [x for x in v.values() if isinstance(x, str) and len(x) >= 8]
        return out


VAULT = CredentialVault()

_TOKENISH = re.compile(r"(?i)\b(?:bearer\s+[A-Za-z0-9._\-~+/=]{12,}|ya29\.[A-Za-z0-9._\-]+|gh[pousr]_[A-Za-z0-9]{20,}|"
                       r"github_pat_[A-Za-z0-9_]{20,}|sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}|EAA[A-Za-z0-9]{20,}|"
                       r"\d{6,12}:[A-Za-z0-9_\-]{30,}|AIza[0-9A-Za-z_\-]{30,})")


def redact(text: str, extra: list[str] | None = None) -> str:
    """Mask every secret this process has read from the vault, plus anything that looks like a token."""
    s = str(text or "")
    for secret in sorted(set(VAULT.secrets_in_memory() + list(extra or [])), key=len, reverse=True):
        if secret and len(secret) >= 8:
            s = s.replace(secret, "***")
    return _TOKENISH.sub("***", s)
