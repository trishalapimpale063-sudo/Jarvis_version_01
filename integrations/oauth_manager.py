"""
integrations/oauth_manager.py — OAuth 2.0 for desktop apps (Authorization Code + PKCE), used by Gmail and Microsoft Graph.

    1. a random `state` and a PKCE verifier/challenge (S256) are made for this one login;
    2. a one-shot web server listens on 127.0.0.1 at a free port (the redirect URI);
    3. the provider's consent page opens in the user's browser;
    4. the redirect must carry the same `state` (anything else is refused) and a `code`;
    5. the code + verifier are exchanged for tokens; tokens go to the credential vault, never to a config file.

Tokens are refreshed before they expire (refresh_token grant) and can be revoked on disconnect.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Callable, Optional

import requests

LOGIN_TIMEOUT = 240.0
REFRESH_MARGIN = 90.0


class OAuthError(Exception):
    pass


@dataclass
class OAuthProvider:
    name: str
    auth_url: str
    token_url: str
    revoke_url: str = ""
    extra_auth_params: dict | None = None


GOOGLE = OAuthProvider("google", "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
                       "https://oauth2.googleapis.com/revoke", {"access_type": "offline", "include_granted_scopes": "true",
                                                                "prompt": "consent"})


def microsoft(tenant: str = "common") -> OAuthProvider:
    t = tenant or "common"
    return OAuthProvider("microsoft", f"https://login.microsoftonline.com/{t}/oauth2/v2.0/authorize",
                         f"https://login.microsoftonline.com/{t}/oauth2/v2.0/token", "", {"prompt": "select_account"})


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _Catcher:
    """The loopback redirect target. Accepts exactly one valid redirect."""

    def __init__(self, expected_state: str):
        self.expected = expected_state
        self.code: Optional[str] = None
        self.error: Optional[str] = None
        self.done = threading.Event()
        catcher = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):                                       # noqa: N802 (http.server API)
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                state, code, err = (q.get("state") or [""])[0], (q.get("code") or [""])[0], (q.get("error") or [""])[0]
                if not state and not code and not err:
                    self.send_response(404)
                    self.end_headers()
                    return
                if not secrets.compare_digest(state, catcher.expected):
                    catcher.error = "the sign-in reply did not carry the right state (possible forgery) and was refused"
                    page = "Sign-in refused: state mismatch. You can close this tab."
                elif err:
                    catcher.error = f"the provider said: {err}"
                    page = f"Sign-in was not completed ({err}). You can close this tab."
                elif code:
                    catcher.code = code
                    page = "JARVIS is connected. You can close this tab."
                else:
                    catcher.error = "the sign-in reply had no code"
                    page = "Sign-in failed. You can close this tab."
                body = f"<html><body style='font-family:sans-serif'><h3>{page}</h3></body></html>".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
                catcher.done.set()

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.timeout = 0.5
        self.port = self.server.server_address[1]

    def serve(self, timeout: float) -> None:
        end = time.monotonic() + timeout
        try:
            while not self.done.is_set() and time.monotonic() < end:
                self.server.handle_request()
        finally:
            self.server.server_close()


def authorize(provider: OAuthProvider, client_id: str, scopes: list[str], *, client_secret: str = "",
              open_browser: Callable[[str], object] = webbrowser.open, timeout: float = LOGIN_TIMEOUT,
              login_hint: str = "") -> dict:
    """Run the whole consent flow. Returns a token dict: access_token, refresh_token, expires_at, scope."""
    if not client_id:
        raise OAuthError("no client ID configured")
    state = secrets.token_urlsafe(24)
    verifier, challenge = pkce_pair()
    catcher = _Catcher(state)
    redirect = f"http://127.0.0.1:{catcher.port}/"
    params = {"client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": " ".join(scopes),
              "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
              **(provider.extra_auth_params or {})}
    if login_hint:
        params["login_hint"] = login_hint
    url = provider.auth_url + "?" + urllib.parse.urlencode(params)
    t = threading.Thread(target=catcher.serve, args=(timeout,), daemon=True, name=f"oauth-{provider.name}")
    t.start()
    open_browser(url)
    t.join(timeout + 2)
    if catcher.error:
        raise OAuthError(catcher.error)
    if not catcher.code:
        raise OAuthError("the sign-in was not finished in time")
    data = {"grant_type": "authorization_code", "code": catcher.code, "redirect_uri": redirect, "client_id": client_id,
            "code_verifier": verifier}
    if client_secret:
        data["client_secret"] = client_secret
    return _token_request(provider, data, scopes)


def _token_request(provider: OAuthProvider, data: dict, scopes: list[str]) -> dict:
    try:
        r = requests.post(provider.token_url, data=data, timeout=(8, 30))
    except requests.RequestException as e:
        raise OAuthError(f"could not reach {provider.name} ({type(e).__name__})") from e
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or "access_token" not in body:
        raise OAuthError(f"{provider.name} refused the token request: {body.get('error_description') or body.get('error') or r.status_code}")
    return {"access_token": body["access_token"], "refresh_token": body.get("refresh_token") or data.get("refresh_token", ""),
            "expires_at": time.time() + float(body.get("expires_in") or 3600), "scope": body.get("scope") or " ".join(scopes),
            "token_type": body.get("token_type", "Bearer")}


def refresh(provider: OAuthProvider, client_id: str, token: dict, *, client_secret: str = "") -> dict:
    rt = token.get("refresh_token")
    if not rt:
        raise OAuthError("no refresh token stored: connect again")
    data = {"grant_type": "refresh_token", "refresh_token": rt, "client_id": client_id}
    if client_secret:
        data["client_secret"] = client_secret
    if provider.name == "microsoft" and token.get("scope"):
        data["scope"] = token["scope"]
    new = _token_request(provider, data, str(token.get("scope", "")).split())
    new["refresh_token"] = new.get("refresh_token") or rt
    return new


def fresh(provider: OAuthProvider, client_id: str, token: dict, *, client_secret: str = "",
          save: Callable[[dict], None] | None = None) -> dict:
    """The token, refreshed first when it expires within REFRESH_MARGIN seconds."""
    if token.get("access_token") and float(token.get("expires_at") or 0) - time.time() > REFRESH_MARGIN:
        return token
    new = refresh(provider, client_id, token, client_secret=client_secret)
    if save:
        save(new)
    return new


def revoke(provider: OAuthProvider, token: dict) -> bool:
    """Tell the provider to forget the grant (Google). Microsoft has no per-app revoke endpoint for public clients."""
    if not provider.revoke_url:
        return False
    tok = token.get("refresh_token") or token.get("access_token")
    if not tok:
        return False
    try:
        r = requests.post(provider.revoke_url, data={"token": tok}, timeout=(8, 15))
        return r.status_code == 200
    except requests.RequestException:
        return False


def has_scopes(token: dict, needed: list[str]) -> bool:
    granted = set(str(token.get("scope", "")).split())
    return all(s in granted for s in needed)
