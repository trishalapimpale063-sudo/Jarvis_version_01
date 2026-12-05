"""
core/providers/anthropic_provider.py — Claude as a JARVIS model provider, through the official Anthropic SDK.

    pip install anthropic          (installed 16 Nov 2026, version 2.9)
    config/api_keys.json           "anthropic_api_key": "sk-ant-..."   (Settings -> API Key & Setup)

A Claude.ai subscription (Pro / Max) is NOT an API key and does not include API access: the key comes from
console.anthropic.com and is billed per token.

Models (current generation): complex work -> claude-opus-5-5 at effort "high"; quick replies -> claude-haiku-5-5 at
effort "low". Thinking is adaptive and always on for these models, so no thinking parameter is sent; depth is set with
output_config.effort. Change the models in config/api_keys.json: "anthropic_models": {"smart": "...", "fast": "..."}.

What this module does for core/llm_router.py:
    chat(...)       one Messages API turn: system prompt, history, images, tools, streaming -> LLMResult
    list_models()   the models this key can use (Models API)
    check_key()     cheap validity probe
Errors are turned into the router's LLMError kinds (auth, quota, model, server, network, bad_request, cancelled), so the
router's existing cooldowns and provider fallback work for Claude exactly as for the others. Requests that the model
declines (stop_reason "refusal") are re-run by the API on a fallback model (server-side fallbacks, beta); if the whole
chain declines, the router moves on to the next provider.
"""
from __future__ import annotations

import base64
import json
import threading
import uuid

NAME = "anthropic"
LABEL = "Claude (Anthropic API)"
KEY_FIELD = "anthropic_api_key"
DEFAULT_SMART = "claude-opus-5-5"
DEFAULT_FAST = "claude-haiku-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = {"smart": 16000, "fast": 4096}
_FALLBACK_OK = ("claude-opus-5", "claude-sonnet-5-5", "claude-fable-5")     # models that accept server-side fallbacks

_clients: dict[str, object] = {}
_lock = threading.Lock()


def _router():
    from core import llm_router
    return llm_router


def _key() -> str:
    from memory import config_manager as cfg
    return cfg.get_api_key("anthropic")


def available() -> bool:
    return bool(_key())


def configured_models() -> dict:
    try:
        from memory.config_manager import get_pref
        m = get_pref("anthropic_models", {}) or {}
    except Exception:
        m = {}
    return {"smart": str(m.get("smart") or DEFAULT_SMART), "fast": str(m.get("fast") or DEFAULT_FAST)}


def _client(key: str, timeout: float):
    import anthropic
    with _lock:
        c = _clients.get(key)
        if c is None:
            c = anthropic.Anthropic(api_key=key, max_retries=1)
            _clients.clear()                                    # one client per key; a new key replaces the old one
            _clients[key] = c
    return c.with_options(timeout=max(0.001, float(timeout)))


# ── messages: JARVIS's neutral shape -> Messages API shape ──────────────────────────────────────────────────────
def to_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    system = "\n\n".join(m["content"] for m in messages if m.get("role") == "system" and m.get("content"))
    out: list[dict] = []

    def push(role: str, blocks: list) -> None:
        if out and out[-1]["role"] == role:                     # tool results after tool results stay in one user turn
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "user":
            blocks = [{"type": "image", "source": {"type": "base64", "media_type": mt,
                                                   "data": base64.standard_b64encode(d).decode("ascii")}}
                      for d, mt in (m.get("images") or [])]
            if m.get("content"):
                blocks.append({"type": "text", "text": str(m["content"])})
            if blocks:
                push("user", blocks)
        elif role == "assistant":
            replay = (m.get("replay") or {}).get("anthropic_content")
            if replay:                                          # thinking blocks must come back unchanged
                push("assistant", replay)
                continue
            blocks = [{"type": "text", "text": str(m["content"])}] if m.get("content") else []
            for tc in m.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": tc.get("args") or {}})
            if blocks:
                push("assistant", blocks)
        elif role == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": m.get("tool_call_id", ""),
                           "content": str(m.get("content", ""))}])
    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continuing)"}]})
    return system, out


def to_tools(decls: list[dict] | None) -> list[dict]:
    """Gemini-style declarations (what the tool bus has) -> Anthropic tool definitions."""
    from core.tool_bus import to_json_schema
    out = []
    for d in decls or []:
        schema = to_json_schema(d.get("parameters") or {"type": "OBJECT", "properties": {}})
        if schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        out.append({"name": d["name"], "description": (d.get("description") or "")[:1024], "input_schema": schema})
    return out


# ── errors ───────────────────────────────────────────────────────────────────────────────────────────────────
def to_llm_error(e: Exception):
    import anthropic
    r = _router()
    msg = getattr(e, "message", None) or str(e)
    if isinstance(e, anthropic.AuthenticationError) or isinstance(e, anthropic.PermissionDeniedError):
        return r.LLMError(f"anthropic: {msg[:200]}", "auth", getattr(e, "status_code", 401), NAME)
    if isinstance(e, anthropic.NotFoundError):
        return r.LLMError(f"anthropic: {msg[:200]}", "model", 404, NAME)
    if isinstance(e, anthropic.RateLimitError):
        return r.LLMError(f"anthropic: rate limited: {msg[:160]}", "quota", 429, NAME)
    if isinstance(e, anthropic.BadRequestError):
        low = msg.lower()
        kind = "quota" if ("credit balance" in low or "billing" in low) else "model" if "model" in low else "bad_request"
        return r.LLMError(f"anthropic: {msg[:200]}", kind, 400, NAME)
    if isinstance(e, anthropic.APITimeoutError):
        return r.LLMError("anthropic: took too long", "slow", None, NAME)
    if isinstance(e, anthropic.APIConnectionError):
        return r.LLMError(f"anthropic: network error ({type(e).__name__})", "network", None, NAME)
    if isinstance(e, anthropic.APIStatusError):
        code = getattr(e, "status_code", None)
        return r.LLMError(f"anthropic {code}: {msg[:200]}", "server" if (code or 0) >= 500 else "unknown", code, NAME)
    return r.LLMError(f"anthropic: {type(e).__name__}: {str(e)[:200]}", "unknown", None, NAME)


# ── one turn ─────────────────────────────────────────────────────────────────────────────────────────────────
def build_request(model: str, messages: list[dict], tools: list[dict] | None, hard: bool, tier: str) -> dict:
    system, msgs = to_messages(messages)
    smart = hard or tier == "smart"
    req: dict = {"model": model, "max_tokens": MAX_TOKENS["smart" if smart else "fast"], "messages": msgs,
                 "output_config": {"effort": "high" if smart else "low"}}
    if system:
        req["system"] = system
    if tools:
        req["tools"] = to_tools(tools)
        req["tool_choice"] = {"type": "auto"}
    if model.startswith(_FALLBACK_OK):                           # a declined request is re-run on a fallback model
        req["extra_headers"] = {"anthropic-beta": FALLBACK_BETA}
        req["extra_body"] = {"fallbacks": "default"}
    return req


def _result(msg):
    r = _router()
    if getattr(msg, "stop_reason", "") == "refusal":
        raise r.LLMError("anthropic: the model declined this request", "refusal", None, NAME)
    text, calls, raw = [], [], []
    for b in msg.content or []:
        raw.append(b.model_dump(exclude_none=True) if hasattr(b, "model_dump") else dict(b))
        if b.type == "text":
            text.append(b.text)
        elif b.type == "tool_use":
            calls.append({"id": b.id or f"call_{uuid.uuid4().hex[:8]}", "name": b.name,
                          "args": b.input if isinstance(b.input, dict) else r._parse_args(b.input)})
    return r.LLMResult(text="".join(text), tool_calls=calls, replay={"anthropic_content": raw} if raw else None)


def chat(model: str, messages: list[dict], tools=None, stream_cb=None, tier: str = "fast", hard: bool = False,
         cancel: threading.Event | None = None, timeout: float = 90.0):
    r = _router()
    key = _key()
    if not key:
        raise r.LLMError("anthropic: no API key", "auth", None, NAME)
    try:
        import anthropic  # noqa: F401
    except ImportError:
        raise r.LLMError("anthropic: the anthropic package is not installed (pip install anthropic)", "bad_request", None, NAME)
    req = build_request(model, messages, tools, hard, tier)
    client = _client(key, timeout)
    try:
        if stream_cb is None:
            return _result(client.messages.create(**req))
        with client.messages.stream(**req) as stream:
            for event in stream:
                r._remaining(timeout)
                if cancel is not None and cancel.is_set():
                    raise r.LLMError("cancelled", "cancelled", provider=NAME)
                if event.type == "content_block_delta" and getattr(event.delta, "type", "") == "text_delta":
                    stream_cb(event.delta.text)
            return _result(stream.get_final_message())
    except r.LLMError:
        raise
    except Exception as e:
        raise to_llm_error(e)


def list_models(key: str | None = None) -> list[str]:
    import anthropic
    key = key or _key()
    if not key:
        return []
    c = anthropic.Anthropic(api_key=key, max_retries=0, timeout=15.0)
    return sorted({m.id for m in c.models.list(limit=100)})


def models() -> list[str]:
    try:
        return list_models()
    except Exception:
        return []


def check_key(key: str) -> tuple[bool, str]:
    try:
        list_models(key)
        return True, "ok"
    except Exception as e:
        return False, str(to_llm_error(e))


def test() -> tuple[bool, str]:
    key = _key()
    if not key:
        return False, "No Anthropic API key saved."
    return _router().verify_saved_key("anthropic", key)
