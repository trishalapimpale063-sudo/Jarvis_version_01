"""
core/llm_router.py — one front door to every AI brain JARVIS can use.

    DeepSeek  ─┐
    OpenAI    ─┼─►  chat()  ─►  streamed text and/or tool calls
    Gemini    ─┘

Why this exists
    * The voice conversation stays on Gemini Live (untouched). Everything that needs real
      *thinking* — typed questions, "answer the question on my screen", homework, code — goes
      through here so the user's DeepSeek / OpenAI keys actually get used.
    * Model names are NOT hard-coded. DeepSeek retired `deepseek-chat` / `deepseek-reasoner`
      in July 2026 and OpenAI / Google ship new names every few months. Each provider is asked
      which models it has (cached 12 h), the best one is picked by a ranking rule, and a short
      built-in list is the fallback when the provider can't be asked.
    * A provider that rejects an optional parameter (reasoning_effort, thinking, temperature,
      max_tokens ...) is retried without it instead of failing.
    * Auth / quota / network failures move on to the next provider and park the broken one for a
      while, so one dead key never blocks an answer.

Everything here is synchronous and thread-safe: call it from worker threads, never from the
asyncio loop that owns the Gemini Live socket.
"""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
import math
import hashlib
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import Callable, Optional

import requests

from memory import config_manager as cfg

# Sent to stream callbacks when a provider failed half-way and its partial text must be discarded.
RESET = "\x00RESET"

KNOWN = ("deepseek", "openai", "gemini", "anthropic")
ENDPOINTS = {
    "deepseek": {"base": "https://api.deepseek.com",  "chat": "/chat/completions", "models": "/models"},
    "openai":   {"base": "https://api.openai.com/v1", "chat": "/chat/completions", "models": "/models"},
}
CACHE_TTL = 12 * 3600
CONNECT_TIMEOUT = 8.0
_request_deadline = ContextVar("jarvis_model_deadline", default=None)


def _within_budget(call):
    @wraps(call)
    def bounded(*args, **kwargs):
        seconds = float(kwargs.get("timeout", 90.0))
        limit = TASK_PROFILES.get(kwargs.get("task") or "", {}).get("limit")
        if not math.isfinite(seconds) or seconds <= 0:
            raise LLMError("Invalid model request time allowance.", "deadline")
        end = time.monotonic() + min(seconds, limit or seconds)
        marker = _request_deadline.set(min(end, _request_deadline.get() or end))
        try:
            return call(*args, **kwargs)
        finally:
            _request_deadline.reset(marker)
    return bounded


def _remaining(default):
    deadline = _request_deadline.get()
    seconds = min(default, deadline-time.monotonic()) if deadline is not None else default
    if seconds <= 0:
        raise LLMError("Model request reached its deadline.", "deadline")
    return seconds


class LLMError(Exception):
    """kind: auth | quota | network | server | model | bad_request | cancelled | unknown"""

    def __init__(self, message: str, kind: str = "unknown", status: int | None = None, provider: str = ""):
        super().__init__(message)
        self.kind, self.status, self.provider = kind, status, provider


class NoProviderError(LLMError):
    pass


class LocalOnlyError(NoProviderError):
    """Local-only mode is on (core/egress.py): no cloud provider may be called."""


@dataclass
class LLMResult:
    text: str = ""
    tool_calls: list = field(default_factory=list)      # [{"id", "name", "args": dict}]
    provider: str = ""
    model: str = ""
    reasoning: str = ""
    replay: dict | None = None                          # provider-specific data needed to replay this turn


# ═════════════════════════════════════════════════════════════════════════════
#  Provider health (cooldowns)
# ═════════════════════════════════════════════════════════════════════════════
_lock = threading.Lock()
_down_until: dict[str, float] = {}
_bad_key: dict[str, str] = {}          # provider -> the key string that was rejected


BAD_KEY_MEMORY = 6 * 3600


def key_fingerprint(key: str) -> str:
    """A rejected key is remembered across restarts by fingerprint, never by value. A new key has a new fingerprint and is tried at once."""
    return "__key_" + hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:16]


def available() -> list[str]:
    """Providers that have a usable key (and whose key was not just rejected)."""
    out = []
    for p in KNOWN:
        k = cfg.get_api_key(p)
        if not k:
            continue
        with _lock:
            if _bad_key.get(p) == k:
                continue
        if _model_cooling(p, key_fingerprint(k)):
            continue
        out.append(p)
    return out


def _cooldown(provider: str, seconds: float) -> None:
    with _lock:
        _down_until[provider] = max(_down_until.get(provider, 0.0), time.monotonic() + seconds)


def _is_cooling(provider: str) -> bool:
    with _lock:
        return time.monotonic() < _down_until.get(provider, 0.0)


def reset_health() -> None:
    with _lock:
        _down_until.clear()
        _bad_key.clear()
        _model_down.clear()
    _sticky.clear()
    _save_model_health()


# Per-model health. One key can have quota on one Gemini model and none on the next, and the newest models
# can sit for minutes before returning 504. Remembering that (across restarts) keeps every answer fast.
_model_down: dict[str, float] = {}             # "provider/model" -> wall-clock time it may be tried again
_model_health_loaded = False


def _health_path():
    return cfg.CONFIG_DIR / "model_health.json"


def _load_model_health() -> None:
    global _model_health_loaded
    if _model_health_loaded:
        return
    _model_health_loaded = True
    try:
        data = json.loads(_health_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            now = time.time()
            with _lock:
                _model_down.update({str(k): float(v) for k, v in data.items() if float(v) > now})
    except Exception:
        pass


def _save_model_health() -> None:
    try:
        with _lock:
            snapshot = dict(_model_down)
        cfg.ensure_config_dir()
        _health_path().write_text(json.dumps(snapshot), encoding="utf-8")
    except Exception:
        pass


def _model_cooldown(provider: str, model: str, seconds: float) -> None:
    with _lock:
        _model_down[f"{provider}/{model}"] = time.time() + seconds
    _save_model_health()


def _model_cooling(provider: str, model: str) -> bool:
    _load_model_health()
    with _lock:
        return time.time() < _model_down.get(f"{provider}/{model}", 0.0)


# ═════════════════════════════════════════════════════════════════════════════
#  Model discovery + ranking
# ═════════════════════════════════════════════════════════════════════════════
_cache_mem: dict = {}


def _cache_path():
    return cfg.CONFIG_DIR / "model_cache.json"


def _cache_get(provider: str, allow_stale: bool = False) -> list[str] | None:
    entry = _cache_mem.get(provider)
    if entry is None:
        try:
            data = json.loads(_cache_path().read_text(encoding="utf-8"))
            entry = data.get(provider) if isinstance(data, dict) else None
            if entry:
                _cache_mem[provider] = entry
        except Exception:
            entry = None
    if not entry:
        return None
    if allow_stale or (time.time() - float(entry.get("ts", 0))) < CACHE_TTL:
        return list(entry.get("models") or [])
    return None


def _cache_put(provider: str, models: list[str]) -> None:
    entry = {"ts": time.time(), "models": models}
    _cache_mem[provider] = entry
    try:
        path = _cache_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data[provider] = entry
        cfg.ensure_config_dir()
        path.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def list_models(provider: str, force: bool = False) -> list[str]:
    """Ask the provider which models it offers. Never raises; falls back to the stale cache or []."""
    if not force:
        fresh = _cache_get(provider)
        if fresh:
            return fresh
    if _request_deadline.get() is not None and not force:
        # Refresh model catalogs through Settings. Chat uses cached or built-in candidates.
        return _cache_get(provider, allow_stale=True) or []
    key = cfg.get_api_key(provider)
    if not key:
        return []
    try:
        if provider == "anthropic":
            from core.providers import anthropic_provider
            models = anthropic_provider.list_models(key)
            if models:
                _cache_put(provider, models)
            return models
        if provider in ENDPOINTS:
            r = requests.get(ENDPOINTS[provider]["base"] + ENDPOINTS[provider]["models"],
                             headers={"Authorization": f"Bearer {key}"}, timeout=(CONNECT_TIMEOUT, 15))
            if r.status_code != 200:
                raise LLMError(_err_text(r), *_classify(r.status_code, _err_text(r)), provider=provider)
            items = (r.json() or {}).get("data") or []
            models = sorted({m.get("id") for m in items if isinstance(m, dict) and m.get("id")})
        else:
            from google import genai
            client = genai.Client(api_key=key)
            models = []
            for m in client.models.list():
                acts = getattr(m, "supported_actions", None)
                if acts and "generateContent" not in acts:
                    continue
                models.append(str(m.name).replace("models/", ""))
            models = sorted(set(models))
        if models:
            _cache_put(provider, models)
        return models
    except Exception as e:
        stale = _cache_get(provider, allow_stale=True)
        if not stale:
            print(f"[LLM] could not list {provider} models: {type(e).__name__}: {str(e)[:120]}")
        return stale or []


_DEEPSEEK_SMART = ["deepseek-v4-pro", "deepseek-reasoner", "deepseek-v4-flash", "deepseek-chat"]
_DEEPSEEK_FAST = ["deepseek-v4-flash", "deepseek-chat", "deepseek-v4-pro", "deepseek-reasoner"]
_OPENAI_FALLBACK_SMART = ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.5", "gpt-5.2", "gpt-5.1", "gpt-5", "gpt-4.1", "gpt-4o"]
_OPENAI_FALLBACK_FAST = ["gpt-5.6-terra", "gpt-5.6-luna", "gpt-4.1-mini", "gpt-4o-mini", "gpt-4o"]
# Names that exist today go first: the "-latest" aliases returned 404 on 4 Dec 2026 and only cost a failed call.
_GEMINI_FALLBACK_SMART = ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-pro-latest", "gemini-flash-latest"]
_GEMINI_FALLBACK_FAST = ["gemini-2.5-flash", "gemini-flash-latest", "gemini-flash-lite-latest"]
# Tried first when the provider lists them: reliably quick on ordinary keys. The very newest models are often
# rate-limited to nothing or sit for minutes, so they only get a turn after these.
_GEMINI_PROVEN_SMART = ["gemini-3-flash-preview", "gemini-2.5-flash", "gemini-3.5-flash"]
_GEMINI_PROVEN_FAST = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-flash-lite-latest", "gemini-3-flash-preview", "gemini-2.5-flash"]

_OPENAI_SKIP = ("audio", "realtime", "transcribe", "tts", "image", "search", "codex", "embedding",
                "moderation", "instruct", "chat-latest", "diarize", "preview", "vision",
                "deep-research", "cyber", "safeguard", "oss", "whisper", "dall")
_OPENAI_WEIGHT = {"": 3, "sol": 3, "pro": 3, "astra": 4, "astra-pro": 4, "terra": 2, "luna": 1, "mini": 1, "nano": 0}


def _openai_rank(name: str, tier: str):
    """Sortable key for an OpenAI chat model, or None when it is not a general chat model."""
    n = name.lower()
    if not n.startswith("gpt-") or any(x in n for x in _OPENAI_SKIP):
        return None
    m = re.match(r"^gpt-(\d+)(?:\.(\d+))?([a-z]?)(?:-(.+))?$", n)
    if not m:
        return None
    major, minor, letter, suffix = int(m.group(1)), int(m.group(2) or 0), m.group(3), (m.group(4) or "")
    if suffix[:1].isdigit():                 # dated snapshot such as gpt-4o-2024-08-06
        return None
    w = _OPENAI_WEIGHT.get(suffix, 1)
    if tier == "fast":
        return (major, minor, w) if w in (1, 2) else None
    return (major, minor, min(w, 4), 1 if not letter else 0)


def _gemini_rank(name: str, tier: str):
    n = name.lower().replace("models/", "")
    if not n.startswith("gemini-") or any(x in n for x in (
            "live", "image", "tts", "audio", "embedding", "robotics", "computer-use", "learnlm",
            "gemma", "aqa", "imagen", "veo", "lyria", "deep-research", "omni", "native", "customtools")):
        return None
    m = re.match(r"^gemini-(\d+)(?:\.(\d+))?-(flash-lite|flash|pro)(?:-(.+))?$", n)
    if not m:
        return None
    major, minor, fam, suffix = int(m.group(1)), int(m.group(2) or 0), m.group(3), m.group(4) or ""
    if suffix[:1].isdigit():
        return None
    stable = 0 if "preview" in suffix or "exp" in suffix else 1
    if tier == "smart":
        return (major, minor, {"pro": 3, "flash": 2, "flash-lite": 1}[fam], stable)
    return ({"flash": 3, "flash-lite": 2, "pro": 1}[fam], major, minor, stable)


def pick_models(provider: str, tier: str = "fast", *, cached_only: bool = False) -> list[str]:
    """Ordered candidates, using cached or built-in names when discovery cannot fit the caller's time budget."""
    tier = "smart" if tier in ("smart", "hard") else "fast"
    if provider == "anthropic":
        from core.providers import anthropic_provider
        chosen = anthropic_provider.configured_models()
        first = chosen["smart"] if tier == "smart" else chosen["fast"]
        return [first] + [m for m in (chosen["smart"], chosen["fast"]) if m != first]
    found = (_cache_get(provider, allow_stale=True) or []) if cached_only else list_models(provider)
    if provider == "deepseek":
        order = _DEEPSEEK_SMART if tier == "smart" else _DEEPSEEK_FAST
        have = [m for m in order if m in found]
        return have + [m for m in order if m not in have] if not found else (have or order)
    if provider == "openai":
        ranked = sorted((m for m in found if _openai_rank(m, tier)), key=lambda m: _openai_rank(m, tier), reverse=True)
        fb = _OPENAI_FALLBACK_SMART if tier == "smart" else _OPENAI_FALLBACK_FAST
        return (ranked[:3] + [m for m in fb if m not in ranked[:3]])[:6]
    ranked = sorted((m for m in found if _gemini_rank(m, tier)), key=lambda m: _gemini_rank(m, tier), reverse=True)
    fb = _GEMINI_FALLBACK_SMART if tier == "smart" else _GEMINI_FALLBACK_FAST
    proven = [m for m in (_GEMINI_PROVEN_SMART if tier == "smart" else _GEMINI_PROVEN_FAST) if m in found]
    order = list(dict.fromkeys(proven + ranked[:5] + fb))
    healthy = [m for m in order if not _model_cooling("gemini", m)]
    return (healthy or order)[:8]


# ═════════════════════════════════════════════════════════════════════════════
#  Error handling
# ═════════════════════════════════════════════════════════════════════════════
def _err_text(r) -> str:
    try:
        j = r.json()
        e = j.get("error") if isinstance(j, dict) else None
        if isinstance(e, dict):
            return str(e.get("message") or e)[:400]
        if e:
            return str(e)[:400]
        return str(j)[:400]
    except Exception:
        return (getattr(r, "text", "") or "")[:400]


def _classify(status: int | None, text: str) -> tuple[str, int | None]:
    t = (text or "").lower()
    if status in (401, 403) or "invalid api key" in t or "incorrect api key" in t or "api key not valid" in t:
        return "auth", status
    if status == 402 or "insufficient balance" in t or "insufficient_quota" in t:
        return "quota", status
    if status == 404 or ("model" in t and any(k in t for k in (
            "not found", "does not exist", "unknown model", "invalid model", "no access", "not supported", "unavailable"))):
        return "model", status
    if status == 429 or "rate limit" in t or "quota" in t or "resource_exhausted" in t:
        return "quota", status
    if status and status >= 500:
        return "server", status
    if status == 400:
        return "bad_request", status
    return "unknown", status


_OPTIONAL_PARAMS = ("thinking", "reasoning_effort", "temperature", "top_p", "max_tokens",
                    "max_completion_tokens", "tool_choice", "stream_options")


def _unsupported_param(err: str, body: dict) -> str | None:
    """Which optional request field did the server object to? (None = it was something else)"""
    low = (err or "").lower()
    for m in re.finditer(r"['\"`]([a-z_]+)['\"`]", low):
        if m.group(1) in body and m.group(1) in _OPTIONAL_PARAMS:
            return m.group(1)
    for p in _OPTIONAL_PARAMS:
        if p in body and p in low:
            return p
    return None


# ═════════════════════════════════════════════════════════════════════════════
#  Message conversion  (provider-neutral → provider format)
#     {"role": "system"|"user"|"assistant"|"tool", "content": str,
#      "images": [(bytes, mime)]            # user only
#      "tool_calls": [{"id","name","args"}]  # assistant only
#      "tool_call_id", "name"                # tool only }
# ═════════════════════════════════════════════════════════════════════════════
def _to_openai_messages(messages: list[dict]) -> list[dict]:
    import base64
    out = []
    for m in messages:
        role = m.get("role")
        if role == "user" and m.get("images"):
            parts = []
            if m.get("content"):
                parts.append({"type": "text", "text": m["content"]})
            for data, mime in m["images"]:
                parts.append({"type": "image_url", "image_url": {
                    "url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"}})
            out.append({"role": "user", "content": parts})
        elif role == "assistant":
            d = {"role": "assistant", "content": m.get("content") or None}
            tcs = m.get("tool_calls") or []
            if tcs:
                d["tool_calls"] = [{"id": tc["id"], "type": "function",
                                    "function": {"name": tc["name"], "arguments": json.dumps(tc.get("args") or {}, ensure_ascii=False)}}
                                   for tc in tcs]
            elif d["content"] is None:
                d["content"] = ""
            out.append(d)
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""), "content": str(m.get("content", ""))})
        else:
            out.append({"role": role or "user", "content": m.get("content", "")})
    return out


def _parse_args(raw: str) -> dict:
    from core.prime.sdk import decode
    if not isinstance(raw, str) or not 0 < len(raw) <= 100000:
        raise LLMError("Missing or oversized tool arguments.", "bad_request")
    try:
        args = decode(raw)
    except (ValueError, RecursionError) as exc:
        raise LLMError("Invalid JSON tool arguments.", "bad_request") from exc
    if not isinstance(args, dict):
        raise LLMError("Tool arguments must be a JSON object.", "bad_request")
    return args


# ═════════════════════════════════════════════════════════════════════════════
#  OpenAI-compatible providers (OpenAI, DeepSeek)
# ═════════════════════════════════════════════════════════════════════════════
def _consume_stream(r, stream_cb, cancel) -> LLMResult:
    text, reasoning, calls = [], [], {}
    for raw in r.iter_lines(decode_unicode=False):
        _remaining(float("inf"))
        if cancel is not None and cancel.is_set():
            raise LLMError("cancelled", "cancelled")
        if not raw:
            continue
        line = raw.decode("utf-8", "replace")
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("error"):
            e = obj["error"]
            msg = e.get("message") if isinstance(e, dict) else str(e)
            raise LLMError(str(msg), *_classify(None, str(msg)))
        for ch in (obj.get("choices") or []):
            d = ch.get("delta") or {}
            c = d.get("content")
            if c:
                text.append(c)
                if stream_cb:
                    stream_cb(c)
            rc = d.get("reasoning_content")
            if rc:
                reasoning.append(rc)
            for tc in d.get("tool_calls") or []:
                slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "args": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"] if not slot["name"] else slot["name"] + fn["name"]
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]
    return LLMResult(text="".join(text), reasoning="".join(reasoning),
                     tool_calls=[{"id": s["id"] or f"call_{uuid.uuid4().hex[:8]}", "name": s["name"],
                                  "args": _parse_args(s["args"])} for _, s in sorted(calls.items()) if s["name"]])


def _parse_full(obj: dict) -> LLMResult:
    ch = (obj.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        if fn.get("name"):
            calls.append({"id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}", "name": fn["name"],
                          "args": _parse_args(fn.get("arguments"))})
    return LLMResult(text=msg.get("content") or "", tool_calls=calls, reasoning=msg.get("reasoning_content") or "")


def _chat_openai_compat(provider, model, messages, tools, stream_cb, tier, hard, cancel, timeout) -> LLMResult:
    key = cfg.get_api_key(provider)
    ep = ENDPOINTS[provider]
    stream = stream_cb is not None
    body: dict = {"model": model, "messages": _to_openai_messages(messages), "stream": stream}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if provider == "deepseek":
        if hard and not tools:
            body["thinking"] = {"type": "enabled"}
            body["reasoning_effort"] = "high"
        else:
            body["thinking"] = {"type": "disabled"}
    else:
        body["reasoning_effort"] = ("high" if _deep() else "medium") if hard else "low"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    attempt_deadline = time.monotonic() + timeout

    last_err = ""
    for _attempt in range(5):
        if cancel is not None and cancel.is_set():
            raise LLMError("cancelled", "cancelled", provider=provider)
        try:
            remaining = _remaining(attempt_deadline-time.monotonic())
            r = requests.post(ep["base"] + ep["chat"], headers=headers, json=body, stream=stream,
                              timeout=(min(CONNECT_TIMEOUT, remaining), remaining))
        except (requests.ConnectionError, requests.Timeout) as e:
            raise LLMError(f"{provider}: network error ({type(e).__name__})", "network", provider=provider)
        if r.status_code == 200:
            try:
                return _consume_stream(r, stream_cb, cancel) if stream else _parse_full(r.json())
            except LLMError:
                raise
            except (requests.RequestException, ValueError) as e:
                raise LLMError(f"{provider}: stream interrupted ({type(e).__name__})", "network", provider=provider)
            finally:
                r.close()
        err = _err_text(r)
        r.close()
        if r.status_code == 400:
            bad = _unsupported_param(err, body)
            if bad and bad != last_err:
                body.pop(bad, None)
                if bad == "max_tokens":
                    body["max_completion_tokens"] = 4096
                last_err = bad
                print(f"[LLM] {provider}/{model}: dropped unsupported '{bad}', retrying")
                continue
        kind, status = _classify(r.status_code, err)
        raise LLMError(f"{provider} {r.status_code}: {err}", kind, status, provider)
    raise LLMError(f"{provider}: request kept failing ({last_err})", "bad_request", provider=provider)


# ═════════════════════════════════════════════════════════════════════════════
#  Gemini (google-genai SDK)
# ═════════════════════════════════════════════════════════════════════════════
def _chat_gemini(model, messages, tools, stream_cb, tier, hard, cancel, timeout) -> LLMResult:
    try:
        from google import genai
        from google.genai import types
    except Exception as e:
        raise LLMError(f"google-genai not installed: {e}", "bad_request", provider="gemini")
    key = cfg.get_api_key("gemini")
    system = "\n\n".join(m["content"] for m in messages if m.get("role") == "system" and m.get("content"))
    contents: list = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "user":
            parts = [types.Part.from_bytes(data=d, mime_type=mt) for d, mt in (m.get("images") or [])]
            if m.get("content"):
                parts.append(types.Part.from_text(text=m["content"]))
            contents.append(types.Content(role="user", parts=parts))
        elif role == "assistant":
            if m.get("replay") and m["replay"].get("gemini_content") is not None:
                contents.append(m["replay"]["gemini_content"])
                continue
            parts = []
            if m.get("content"):
                parts.append(types.Part.from_text(text=m["content"]))
            for tc in m.get("tool_calls") or []:
                parts.append(types.Part.from_function_call(name=tc["name"], args=tc.get("args") or {}))
            if parts:
                contents.append(types.Content(role="model", parts=parts))
        elif role == "tool":
            part = types.Part.from_function_response(name=m.get("name") or "tool", response={"result": str(m.get("content", ""))})
            last = contents[-1] if contents else None
            if last is not None and last.role == "user" and last.parts and all(getattr(p, "function_response", None) for p in last.parts):
                last.parts.append(part)
            else:
                contents.append(types.Content(role="user", parts=[part]))
    gcfg: dict = {}
    if system:
        gcfg["system_instruction"] = system
    if tools:
        try:
            decls = [types.FunctionDeclaration(name=d["name"], description=d.get("description", ""),
                                               parameters=d.get("parameters")) for d in tools]
            gcfg["tools"] = [types.Tool(function_declarations=decls)]
            gcfg["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(disable=True)
        except Exception as e:
            raise LLMError(f"gemini tool schema rejected: {e}", "bad_request", provider="gemini")
    plain_cfg = dict(gcfg)
    if hard and not tools and _deep():
        try:
            from core import deep_reasoning
            gcfg["thinking_config"] = types.ThinkingConfig(thinking_budget=deep_reasoning.GEMINI_THINKING_BUDGET)
        except Exception:
            pass
    config = types.GenerateContentConfig(**gcfg) if gcfg else None
    client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=max(1, int(_remaining(timeout) * 1000))))

    def _wrap(e: Exception) -> LLMError:
        code = getattr(e, "code", None)
        msg = getattr(e, "message", None) or str(e)
        if code is None and "timeout" in type(e).__name__.lower():
            return LLMError(f"gemini: {model} took too long", "slow", provider="gemini")
        if code is None and isinstance(e, (ConnectionError, TimeoutError, OSError)):
            return LLMError(f"gemini: network error ({type(e).__name__})", "network", provider="gemini")
        if code is None and "connect" in type(e).__name__.lower():
            return LLMError(f"gemini: network error ({type(e).__name__})", "network", provider="gemini")
        kind, status = _classify(code if isinstance(code, int) else None, msg)
        return LLMError(f"gemini {code or ''}: {str(msg)[:300]}", kind, status, "gemini")

    text, calls, raw_parts = [], [], []
    try:
        if stream_cb is not None:
            for chunk in client.models.generate_content_stream(model=model, contents=contents, config=config):
                _remaining(timeout)
                if cancel is not None and cancel.is_set():
                    raise LLMError("cancelled", "cancelled", provider="gemini")
                for cand in (chunk.candidates or [])[:1]:
                    for p in (getattr(cand.content, "parts", None) or []):
                        raw_parts.append(p)
                        if getattr(p, "function_call", None):
                            fc = p.function_call
                            calls.append({"id": getattr(fc, "id", None) or f"call_{uuid.uuid4().hex[:8]}",
                                          "name": fc.name, "args": dict(fc.args or {})})
                        elif getattr(p, "text", None) and not getattr(p, "thought", False):
                            text.append(p.text)
                            stream_cb(p.text)
        else:
            try:
                resp = client.models.generate_content(model=model, contents=contents, config=config)
            except Exception as e:
                if "thinking_config" not in gcfg or "think" not in str(e).lower():
                    raise
                _remaining(timeout)
                resp = client.models.generate_content(                     # this model has no adjustable thinking: ask plainly
                    model=model, contents=contents, config=types.GenerateContentConfig(**plain_cfg) if plain_cfg else None)
            for cand in (resp.candidates or [])[:1]:
                for p in (getattr(cand.content, "parts", None) or []):
                    raw_parts.append(p)
                    if getattr(p, "function_call", None):
                        fc = p.function_call
                        calls.append({"id": getattr(fc, "id", None) or f"call_{uuid.uuid4().hex[:8]}",
                                      "name": fc.name, "args": dict(fc.args or {})})
                    elif getattr(p, "text", None) and not getattr(p, "thought", False):
                        text.append(p.text)
    except LLMError:
        raise
    except Exception as e:
        raise _wrap(e)
    replay = {"gemini_content": types.Content(role="model", parts=raw_parts)} if raw_parts else None
    return LLMResult(text="".join(text), tool_calls=calls, replay=replay)


# ═════════════════════════════════════════════════════════════════════════════
#  Orchestrator
# ═════════════════════════════════════════════════════════════════════════════
# OpenAI is the default brain; Gemini, then DeepSeek, answer only when it cannot (the user's choice, 10 and 12 Nov 2026).
DEFAULT_ORDER = ["openai", "gemini", "deepseek", "anthropic"]     # Claude (16 Nov 2026) is tried last unless chosen
HARD_ORDER = ["openai", "gemini", "deepseek", "anthropic"]

# What each kind of job needs. "hard" picks the stronger models; "limit" caps how long one attempt may take.
# Override per task in config/api_keys.json:  "task_models": {"code": {"provider": "gemini", "model": "gemini-2.5-flash"}}
TASK_PROFILES = {
    "chat":      {"hard": False},
    "reason":    {"hard": True},
    "code":      {"hard": True},
    "screen":    {"hard": True, "need_vision": True},
    "tools":     {"hard": False},
    "plan":      {"hard": False, "limit": 40.0},
    "extract":   {"hard": False, "limit": 40.0},
    "summarize": {"hard": False, "limit": 45.0},
    "classify":  {"hard": False, "limit": 15.0},
}
STICKY_SECONDS = 1800.0
_sticky: dict[tuple, tuple[str, float]] = {}


def _supports(provider: str, model: str, tools: bool, vision: bool) -> bool:
    """Never send a request the model cannot take."""
    m = model.lower()
    if vision and provider == "deepseek":
        return False
    if tools and provider == "deepseek" and "reasoner" in m:
        return False
    return not any(x in m for x in ("tts", "embedding", "transcribe", "imagen"))


def _task_override(task: str | None) -> tuple[str, str]:
    if not task:
        return "", ""
    try:
        entry = (cfg.get_pref("task_models", {}) or {}).get(task) or {}
        return str(entry.get("provider") or ""), str(entry.get("model") or "")
    except Exception:
        return "", ""


def provider_order(hard: bool = False, need_vision: bool = False, prefer=None) -> list[str]:
    avail = set(available())
    if need_vision:                          # DeepSeek's API has no image input
        chosen = [p for p in cfg.get_brain_priority() if p != "deepseek"]
        base = chosen + [p for p in ("openai", "gemini") if p not in chosen]
        if not chosen:                       # Claude reads pictures too, but a user-chosen order is kept exactly as chosen
            base.append("anthropic")
    else:
        user = cfg.get_brain_priority()
        base = user or (HARD_ORDER if hard else DEFAULT_ORDER)
    if prefer:
        base = list(prefer) + [p for p in base if p not in prefer]
    seen, out = set(), []
    for p in base:
        if p in avail and p in KNOWN and p not in seen and not (need_vision and p == "deepseek"):
            seen.add(p)
            out.append(p)
    return out


def _call(provider, model, messages, tools, stream_cb, tier, hard, cancel, timeout) -> LLMResult:
    if provider == "gemini":
        res = _chat_gemini(model, messages, tools, stream_cb, tier, hard, cancel, timeout)
    elif provider == "anthropic":
        from core.providers import anthropic_provider
        res = anthropic_provider.chat(model, messages, tools, stream_cb, tier, hard, cancel, timeout)
    else:
        res = _chat_openai_compat(provider, model, messages, tools, stream_cb, tier, hard, cancel, timeout)
    res.provider, res.model = provider, model
    return res


@_within_budget
def chat(messages: list[dict], *, tools: list[dict] | None = None, tier: str = "fast",
         hard: bool = False, need_vision: bool = False, stream_cb: Optional[Callable[[str], None]] = None,
         prefer=None, cancel: threading.Event | None = None, timeout: float = 90.0, task: str | None = None) -> LLMResult:
    """Run one model turn. `tools` are Gemini-style declarations (uppercase types); they are
    converted per provider. `task` names the kind of job (see TASK_PROFILES). Raises LLMError when every provider failed."""
    from core import egress
    if egress.blocks_cloud():          # refused before any provider is tried; the audit hook backs this up
        raise LocalOnlyError("Local-only mode is on, so cloud AI providers are switched off. Local tools still work; "
                             "switch ai_mode to cloud to use them again.", "local_only")
    profile = TASK_PROFILES.get(task or "", {})
    hard = hard or bool(profile.get("hard"))
    need_vision = need_vision or bool(profile.get("need_vision"))
    if profile.get("limit"):
        timeout = min(timeout, float(profile["limit"]))
    if tier == "smart":
        hard = True
    pinned_provider, pinned_model = _task_override(task)
    if pinned_provider:
        prefer = [pinned_provider] + [p for p in (prefer or []) if p != pinned_provider]
    order = provider_order(hard, need_vision, prefer)
    # Stay with the provider that just worked instead of starting from the top of the list on every turn.
    sticky_key = (hard, need_vision)
    held = _sticky.get(sticky_key)
    if held and not prefer and not cfg.get_brain_priority() and held[0] in order and time.monotonic() - held[1] < STICKY_SECONDS:
        order = [held[0]] + [p for p in order if p != held[0]]
    if not order:
        if need_vision:
            raise NoProviderError("Reading images needs a Gemini or OpenAI key — add one in Settings → API KEYS.", "auth")
        raise NoProviderError("No AI key is set yet — add a DeepSeek, OpenAI or Gemini key in Settings → API KEYS.", "auth")
    from core.tool_bus import to_openai_tools
    oa_tools = to_openai_tools(tools) if tools else None
    eff_tier = "smart" if hard else "fast"
    problems: list[str] = []
    # One slow model must not eat the whole answer: each Gemini model gets a short turn inside an overall budget.
    per_try = min(float(timeout), 45.0 if hard else 20.0)
    deadline = _request_deadline.get()
    for prov in order:
        if _is_cooling(prov) and len(order) > 1:
            problems.append(f"{prov}: cooling down")
            continue
        candidates = pick_models(prov, eff_tier)
        if hard and prov == "openai":                    # the user's chosen reasoning model first, when the key offers it
            try:
                from core import deep_reasoning
                candidates = deep_reasoning.prefer(prov, candidates, list_models(prov))
            except Exception:
                pass
        if prov == pinned_provider and pinned_model:
            candidates = [pinned_model] + [m for m in candidates if m != pinned_model]
        candidates = [m for m in candidates if _supports(prov, m, bool(tools), need_vision)]
        for model in candidates:
            remaining = deadline - time.monotonic()
            if cancel is not None and cancel.is_set():
                raise LLMError("cancelled", "cancelled")
            if remaining <= 0:
                problems.append(f"{prov}: out of time")
                break
            streamed_any = []

            def _cb(c, _s=streamed_any):
                _s.append(1)
                stream_cb(c)
            try:
                res = _call(prov, model, messages, oa_tools if prov != "gemini" else tools,
                            _cb if stream_cb else None, eff_tier, hard, cancel,
                            min(per_try, remaining) if prov == "gemini" else min(timeout, remaining))
                _remaining(timeout)
                if cancel is not None and cancel.is_set():
                    raise LLMError("cancelled", "cancelled")
                if not res.text and not res.tool_calls:
                    raise LLMError(f"{prov}/{model} returned an empty answer", "server", provider=prov)
                _sticky[sticky_key] = (prov, time.monotonic())
                return res
            except LLMError as e:
                if e.kind in {"cancelled","deadline"}:
                    raise
                if streamed_any and stream_cb:
                    stream_cb(RESET)
                problems.append(f"{prov}/{model}: {e.kind} — {str(e)[:140]}")
                print(f"[LLM] {problems[-1]}")
                if e.kind == "model":
                    _model_cooldown(prov, model, 24 * 3600)
                    continue                                  # try the next model of the same provider
                if prov == "gemini" and e.kind in ("quota", "slow", "server", "bad_request", "unknown"):
                    # Gemini limits are per model: this one being busy says nothing about the next.
                    _model_cooldown(prov, model, {"quota": 300, "slow": 1800, "server": 900}.get(e.kind, 300))
                    continue
                if e.kind == "auth":
                    with _lock:
                        _bad_key[prov] = cfg.get_api_key(prov)
                    _cooldown(prov, 600)
                    _model_cooldown(prov, key_fingerprint(cfg.get_api_key(prov)), BAD_KEY_MEMORY)   # do not spend every launch finding this out again
                elif e.kind == "quota":
                    _cooldown(prov, 600 if e.status == 402 else 90)
                elif e.kind in ("network", "server"):
                    _cooldown(prov, 20)
                break                                         # next provider
            except Exception as e:                            # a bug must not kill the answer path
                problems.append(f"{prov}/{model}: {type(e).__name__}: {str(e)[:120]}")
                print(f"[LLM] {problems[-1]}")
                break
    _remaining(timeout)
    kinds = " ".join(problems)
    hint = ""
    if "auth" in kinds:
        hint = " A key was rejected — check it in Settings → API KEYS."
    elif "quota" in kinds:
        hint = " A provider is out of quota or credit."
    elif "network" in kinds:
        hint = " Check the internet connection."
    raise LLMError("All AI providers failed." + hint + " Details: " + " | ".join(problems[-4:]), "unknown")


def _deep() -> bool:
    try:
        from core import deep_reasoning
        return deep_reasoning.enabled()
    except Exception:
        return False


def race(messages: list[dict], *, need_vision: bool = False, tier: str = "fast", budget: float = 13.0,
         stagger: float = 1.5, max_models: int = 3) -> LLMResult:
    """Ask up to `max_models` models for the same thing; the first good answer wins.

    The next model is started when the one before has not answered within `stagger` seconds, or at once when it fails.
    One stalled model therefore costs a few seconds instead of the whole budget (on 15 Nov 2026 every screen look waited
    16 s for a single stalled model and came back with no understanding at all). No tools, no streaming: for short reads."""
    deadline = time.monotonic() + budget
    by_provider: list[list[tuple[str, str]]] = []
    for prov in provider_order(False, need_vision, None):
        if _is_cooling(prov):
            continue
        models = pick_models(prov, tier, cached_only=True)
        by_provider.append([(prov, m) for m in models
                            if _supports(prov, m, False, need_vision) and not _model_cooling(prov, m)])
    # Give each provider a turn before trying a second model on the same account.
    cands = [pair for group in zip_longest(*by_provider) for pair in group if pair is not None][:max_models]
    if not cands:
        raise LLMError("No available model for this request.", "slow")
    lock, tick = threading.Lock(), threading.Event()
    box: dict = {}
    problems: list[str] = []
    state = {"running": 0}

    def work(prov: str, model: str, remaining: float) -> None:
        try:
            res = _call(prov, model, messages, None, None, tier, False, None, remaining)
            if res.text:
                with lock:
                    box.setdefault("res", res)
            else:
                problems.append(f"{prov}/{model}: empty")
        except LLMError as e:
            problems.append(f"{prov}/{model}: {e.kind}")
            if e.kind == "model":
                _model_cooldown(prov, model, 24 * 3600)
            elif e.kind == "quota":
                _model_cooldown(prov, model, 300)
            elif e.kind == "auth":
                _cooldown(prov, 600)
        except Exception as e:
            problems.append(f"{prov}/{model}: {type(e).__name__}")
        finally:
            with lock:
                state["running"] -= 1
            tick.set()

    for i, (prov, model) in enumerate(cands):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        with lock:
            if "res" in box:
                break
            state["running"] += 1
        threading.Thread(target=work, args=(prov, model, remaining), daemon=True, name=f"llm-race-{model}").start()
        wait_until = min(deadline, time.monotonic() + stagger) if i < len(cands) - 1 else deadline
        while True:
            tick.clear()
            with lock:
                if "res" in box or state["running"] == 0:
                    break
            left = wait_until - time.monotonic()
            if left <= 0:
                break
            tick.wait(left)
    if "res" in box:
        return box["res"]
    raise LLMError("No model answered in time. " + " | ".join(problems[-4:]), "slow")


def ask(prompt: str, *, system: str | None = None, images: list | None = None, tier: str = "fast",
        hard: bool = False, stream_cb=None, prefer=None, cancel=None, task: str | None = None) -> str:
    """One-shot convenience: question in, text out."""
    msgs: list[dict] = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt, "images": images or []})
    return chat(msgs, tier=tier, hard=hard, need_vision=bool(images), stream_cb=stream_cb,
                prefer=prefer, cancel=cancel, task=task).text


_KEY_SHAPES = {"openai": ("sk-",), "deepseek": ("sk-",), "anthropic": ("sk-ant-",)}
_KEY_NAMES = {"openai": "OpenAI", "deepseek": "DeepSeek", "gemini": "Gemini", "anthropic": "Anthropic (Claude)"}


def key_shape_problem(provider: str, key: str) -> str:
    """'' when the key looks like a real secret key for this provider; otherwise a plain explanation. No network."""
    k = cfg.clean_key(key)
    if not k:
        return ""
    starts = _KEY_SHAPES.get(provider)
    name = _KEY_NAMES.get(provider, provider)
    if starts and not k.startswith(starts):
        return (f"This is not a {name} secret key: real ones start with '{starts[0]}' and are much longer"
                f" (this one starts '{k[:4]}' and has {len(k)} characters). It may be the key's name or ID instead of the secret.")
    if provider == "openai" and len(k) < 40:
        return f"This {name} key looks cut short ({len(k)} characters; real ones are well over 40). Copy it again in full."
    return ""


def verify_saved_key(provider: str, key: str) -> tuple[bool, str]:
    """Check a key the user just saved: its shape first, then one real call to the provider. -> (ok, sentence)."""
    name = _KEY_NAMES.get(provider, provider)
    shape = key_shape_problem(provider, key)
    if shape:
        return False, f"{name} key rejected: {shape}"
    ok, why = check_key(provider, key)
    if ok and (provider in ENDPOINTS or provider == "anthropic"):
        # Listing models works even on an account with no credit, so send one tiny message as well (a few tokens).
        try:
            models = pick_models(provider, "fast")
            _call(provider, models[0], [{"role": "user", "content": "Reply with: ok"}], None, None, "fast", False, None, 25.0)
        except LLMError as e:
            ok, why = False, str(e)
        except Exception as e:
            ok, why = False, f"{type(e).__name__}: {e}"
    if ok:
        return True, f"{name} key works."
    k = cfg.clean_key(key)
    why = why.replace(k, "***") if k else why
    if k and len(k) > 8:
        why = why.replace(k[-4:], "****")
    low = why.lower()
    hint = (" The key itself is right, but the account has no credit or quota: add credit in the provider's billing page."
            if any(x in low for x in ("quota", "billing", "insufficient", "credit", "402", "429"))
            else " Check the internet connection." if any(x in low for x in ("connect", "timeout", "network")) else "")
    return False, f"{name} key not accepted: {why[:160]}{hint}"


def check_key(provider: str, key: str) -> tuple[bool, str]:
    """Cheap validity probe used by diagnostics (lists models with the given key)."""
    key = cfg.clean_key(key)
    if not key:
        return False, "empty"
    if provider == "anthropic":
        from core.providers import anthropic_provider
        return anthropic_provider.check_key(key)
    try:
        if provider in ENDPOINTS:
            r = requests.get(ENDPOINTS[provider]["base"] + ENDPOINTS[provider]["models"],
                             headers={"Authorization": f"Bearer {key}"}, timeout=(CONNECT_TIMEOUT, 12))
            return (True, "ok") if r.status_code == 200 else (False, _err_text(r))
        from google import genai
        client = genai.Client(api_key=key)          # kept in a variable: a client dropped mid-request closes its connection
        next(iter(client.models.list()), None)
        return True, "ok"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
