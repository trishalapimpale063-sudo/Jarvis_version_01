"""Same-origin PWA and authenticated HTTPS relay. The relay never runs commands."""
import json
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers

from .queue import Queue, Rejected, require
from .store import FirestoreStore

WEB = Path(__file__).with_name("web")
SAFE_HEADERS = {
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY", "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                               "connect-src 'self' https://identitytoolkit.googleapis.com; "
                               "manifest-src 'self'; worker-src 'self'; base-uri 'none'; frame-ancestors 'none'",
}
TOKEN = r"^[A-Za-z0-9_-]{40,128}$"
DEVICE = re.compile(r"^[0-9a-f]{32}$")
logger = logging.getLogger("uvicorn.error.jarvis_anywhere")


class LimitJSONBody:
    """Bound JSON bodies even when an HTTP proxy omits Content-Length."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        length = headers.get("content-length")
        if length is not None and (not length.isascii() or not length.isdecimal() or len(length) > 5 or int(length) > 48000):
            await self.reject(scope, receive, send, 413, "invalid_size", "Invalid request size.")
            return
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            await self.reject(scope, receive, send, 415, "invalid_type", "Expected JSON.")
            return
        body = bytearray()
        while True:
            chunk = await receive()
            if chunk["type"] == "http.disconnect":
                return
            data = chunk.get("body", b"")
            if len(body) + len(data) > 48000:
                await self.reject(scope, receive, send, 413, "invalid_size", "Invalid request size.")
                return
            body.extend(data)
            if not chunk.get("more_body"):
                break
        buffered = {"type": "http.request", "body": bytes(body), "more_body": False}

        async def replay():
            nonlocal buffered
            if buffered is not None:
                first, buffered = buffered, None
                return first
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    async def reject(scope, receive, send, status, code, message):
        await JSONResponse({"error": code, "message": message}, status_code=status,
                           headers=SAFE_HEADERS)(scope, receive, send)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Enroll(Body):
    name: str = Field(min_length=1, max_length=60)
    code: str = Field(pattern=TOKEN)
    token: str = Field(pattern=TOKEN)


class Pair(Body):
    code: str = Field(pattern=TOKEN)


class Approve(Body):
    uid: str = Field(min_length=1, max_length=128)


class Rotate(Body):
    replacement: str = Field(pattern=TOKEN)


class Submit(Body):
    request_id: UUID
    mode: Literal["question", "command"] = "command"
    reply_to: UUID | None = None
    text: str = Field(min_length=1, max_length=800)
    issued: int


class Decision(Body):
    approve: bool


class Poll(Body):
    availability: Literal["online", "locked", "busy", "unavailable"]
    ready: bool


class Action(Body):
    type: Literal["status", "open_app", "search_files", "project_status", "document_summary"]
    value: str = Field(default="", max_length=120)
    seal: str = Field(pattern=r"^[a-f0-9]{64}$")


class Finish(Body):
    task_id: UUID
    claim: str = Field(pattern=TOKEN)
    status: Literal["completed", "failed", "awaiting_confirmation", "uncertain", "expired"]
    result: str = Field(default="", max_length=2500)
    error: str = Field(default="", max_length=60, pattern=r"^[a-z0-9_]*$")
    plan: Action | None = None
    preview: str = Field(default="", max_length=240)


def create_app(queue, verify_user, enroll_secret, web_config, *, revoke_sessions=None, local=False,
               session_issuer=None):
    """Token verification is injected for tests. Production always uses Firebase Admin.
    `session_issuer(request)` enables the private Tailscale mode: the phone gets a short session
    token from the identity Tailscale attached to the request instead of a password sign-in."""
    if len(enroll_secret) < 32:
        raise ValueError("Set an enrollment secret of at least 32 characters.")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.update(SAFE_HEADERS)
        return response

    app.add_middleware(LimitJSONBody)

    @app.exception_handler(Rejected)
    async def rejected(request, exc):
        return JSONResponse({"error": exc.code, "message": str(exc)}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"error": "invalid_request", "message": "Invalid request."}, status_code=422)

    def user(auth):
        require(auth.startswith("Bearer ") and 7 < len(auth) <= 8192, 401, "phone_auth", "Sign in again.")
        try:
            claims = verify_user(auth[7:])
        except Exception:
            claims = None
        require(isinstance(claims, dict) and isinstance(claims.get("uid"), str)
                and 0 < len(claims["uid"]) <= 128, 401, "phone_auth", "Sign in again.")
        return claims

    def agent(key, auth):
        require(bool(DEVICE.fullmatch(key)) and auth.startswith("Device ")
                and bool(re.fullmatch(TOKEN, auth[7:])), 401, "device_auth", "Laptop credential rejected.")
        return auth[7:]

    def device_key(key):
        require(bool(DEVICE.fullmatch(key)))
        return key

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    @app.get("/assets/{name}")
    def static(name: str):
        require(name in {"app.js", "style.css", "manifest.webmanifest", "icon.svg", "icon-192.png", "icon-512.png"})
        return FileResponse(WEB / name)

    @app.get("/sw.js")
    def worker():
        return FileResponse(WEB / "sw.js", media_type="text/javascript")

    @app.get("/api/config")
    def config():
        return {"firebase": web_config, "local": local, "tailnet": session_issuer is not None}

    if session_issuer is not None:
        @app.post("/api/session")
        def session(request: Request):
            return session_issuer(request)

    @app.post("/api/enroll")
    def enroll(body: Enroll, x_enroll_key: str = Header("")):
        require(secrets.compare_digest(x_enroll_key.encode(), enroll_secret.encode()),
                403, "enroll_auth", "Enrollment is restricted.")
        name = body.name.strip()
        require(name and name.isprintable(), 422, "invalid_name", "Enter a laptop name.")
        require(body.code != body.token, 422, "invalid_pairing", "Pairing and device credentials must differ.")
        key = queue.enroll(name, body.code, body.token)
        logger.info("device enrolled id=%s", key)
        return {"id": key}

    @app.post("/api/devices/{key}/pair")
    def pair(key: str, body: Pair, authorization: str = Header("")):
        claims = user(authorization)
        queue.claim(device_key(key), claims["uid"], str(claims.get("email") or "")[:254], body.code)
        return {"ok": True}

    @app.get("/api/agent/{key}/pair")
    def pair_status(key: str, authorization: str = Header("")):
        return queue.pair_status(key, agent(key, authorization))

    @app.post("/api/agent/{key}/approve")
    def approve(key: str, body: Approve, authorization: str = Header("")):
        queue.approve(key, agent(key, authorization), body.uid)
        logger.info("pairing approved id=%s", key)
        return {"ok": True}

    @app.post("/api/agent/{key}/rotate")
    def rotate(key: str, body: Rotate, authorization: str = Header("")):
        queue.rotate(key, agent(key, authorization), body.replacement)
        logger.info("device credential rotated id=%s", key)
        return {"ok": True}

    @app.get("/api/devices")
    def devices(authorization: str = Header("")):
        return queue.devices(user(authorization)["uid"])

    @app.post("/api/devices/{key}/revoke")
    def revoke(key: str, authorization: str = Header("")):
        queue.revoke(device_key(key), user(authorization)["uid"])
        logger.info("device revoked id=%s", key)
        return {"ok": True}

    @app.post("/api/sessions/revoke")
    def sessions(authorization: str = Header("")):
        claims = user(authorization)
        require(revoke_sessions is not None, 409, "unavailable", "Session revocation requires Firebase.")
        require(0 <= queue.clock() - claims.get("auth_time", 0) < 300,
                403, "recent_login", "Sign in again before revoking phone sessions.")
        revoke_sessions(claims["uid"])
        logger.info("phone sessions revoked")
        return {"ok": True}

    @app.get("/api/devices/{key}/tasks")
    def tasks(key: str, authorization: str = Header("")):
        return queue.tasks(device_key(key), user(authorization)["uid"])

    @app.post("/api/devices/{key}/tasks")
    def submit(key: str, body: Submit, authorization: str = Header("")):
        uid = user(authorization)["uid"]
        text = body.text.strip()
        require(text and all(c.isprintable() or c in "\r\n\t" for c in text) and body.request_id.version == 4,
                422, "invalid_task", "Enter a valid command.")
        task = queue.submit(device_key(key), uid, str(body.request_id), text, body.issued, body.mode,
                            str(body.reply_to) if body.reply_to else None)
        logger.info("task accepted id=%s status=%s", task["id"], task["status"])
        return task

    @app.post("/api/devices/{key}/history/clear")
    def clear_history(key: str, authorization: str = Header("")):
        removed = queue.clear_finished(device_key(key), user(authorization)["uid"])
        logger.info("history cleared id=%s removed=%s", key, removed)
        return {"removed": removed}

    @app.post("/api/devices/{key}/tasks/{task_id}")
    def decide(key: str, task_id: UUID, body: Decision, authorization: str = Header("")):
        task = queue.decide(device_key(key), user(authorization)["uid"], str(task_id), body.approve)
        logger.info("task decision id=%s status=%s", task_id, task["status"])
        return task

    @app.post("/api/agent/{key}/poll")
    def poll(key: str, body: Poll, authorization: str = Header("")):
        return {"task": queue.poll(key, agent(key, authorization), body.availability, body.ready)}

    @app.post("/api/agent/{key}/finish")
    def finish(key: str, body: Finish, authorization: str = Header("")):
        queue.finish(key, agent(key, authorization), str(body.task_id), body.claim, body.status,
                     body.result, body.error, body.plan.model_dump() if body.plan else None, body.preview)
        logger.info("task result id=%s status=%s", body.task_id, body.status)
        return {"ok": True}

    return app


def production():
    import firebase_admin
    from firebase_admin import auth, firestore

    if os.environ.get("FIREBASE_AUTH_EMULATOR_HOST") or os.environ.get("FIRESTORE_EMULATOR_HOST"):
        raise RuntimeError("Emulator settings are not allowed in the production relay.")
    project = os.environ["GOOGLE_CLOUD_PROJECT"]
    allowed_uid = os.environ["JARVIS_ALLOWED_UID"].strip()
    if not allowed_uid or len(allowed_uid) > 128:
        raise ValueError("Set the Firebase UID authorized to use this private relay.")
    web_config = json.loads(os.environ["FIREBASE_WEB_CONFIG_JSON"])
    if web_config.get("projectId") != project or not web_config.get("apiKey"):
        raise ValueError("Firebase web configuration must match the relay project.")
    admin = firebase_admin.initialize_app(options={"projectId": project})

    def verify(token):
        claims = auth.verify_id_token(token, app=admin, check_revoked=True)
        return claims if claims.get("uid") == allowed_uid else None

    return create_app(Queue(FirestoreStore(firestore.client(app=admin))),
                      verify,
                      os.environ["JARVIS_ENROLL_SECRET"], {"apiKey": web_config["apiKey"]},
                      revoke_sessions=lambda uid: auth.revoke_refresh_tokens(uid, app=admin))
