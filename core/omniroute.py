"""core/omniroute.py - optional routing of JARVIS's plain-text LLM calls through a local OmniRoute gateway.

What it does
    JARVIS's voice conversation runs on Gemini Live and is NOT touched. But JARVIS also makes ordinary
    text requests (session summaries, code helper, dev agent, desktop/file actions ...). All of them call
    google-genai's `Models.generate_content`. `install()` wraps that one method:

      * plain-text request  -> sent to OmniRoute (http://localhost:20128/v1), which picks Claude / Gemini /
                               whatever you connected in its dashboard
      * anything Gemini-only (Google Search grounding, images, video, JSON/schema output, tools)
                            -> goes straight to Gemini exactly as before
      * OmniRoute down / key rejected / error
                            -> falls back to Gemini for that call, and skips OmniRoute for a short time so
                               there is no repeated wait

Setup:  python -m core.omniroute --set-key            (asks for the key, saves it, tests it)
        or put the key in config/omniroute.json ("api_key") / the OMNIROUTE_API_KEY environment variable.
Test:   python -m core.omniroute                      (checks gateway + key, then asks one question)
Pick a model:  python -m core.omniroute --models [text]        (list / search model names)
               python -m core.omniroute --set-model NAME       (use NAME if it answers, else change nothing)

Privacy: the key is only ever sent to your own gateway URL; it is never printed or logged, and prompts are
never printed (only sizes and timings).
"""
from __future__ import annotations

import functools
import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


CONFIG_PATH = _base_dir() / "config" / "omniroute.json"

_DEFAULTS = {
    "enabled": True,
    "url": "http://localhost:20128/v1",
    "api_key": "",
    "model": "auto",
    "timeout": 45,          # seconds to wait for a reply once connected
    "fallback": True,       # on any OmniRoute failure, answer with Gemini directly
}


class OmniRouteError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# ── settings ───────────────────────────────────────────────────────────────────

_cache = {"mtime": None, "data": None}
_lock = threading.Lock()


def _placeholder(key: str) -> bool:
    k = (key or "").strip()
    return (not k) or k.upper().startswith(("PASTE", "YOUR_", "YOUR-", "<"))


def settings() -> dict:
    """Defaults < config/omniroute.json < environment variables. Re-read when the file changes."""
    try:
        mtime = CONFIG_PATH.stat().st_mtime
    except OSError:
        mtime = None
    with _lock:
        if _cache["data"] is None or _cache["mtime"] != mtime:
            data = dict(_DEFAULTS)
            if mtime is not None:
                try:
                    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        data.update({k: v for k, v in raw.items() if k in _DEFAULTS and v is not None})
                except Exception as e:
                    print(f"[OmniRoute] WARN: could not read {CONFIG_PATH.name}: {e}")
            _cache.update(mtime=mtime, data=data)
        st = dict(_cache["data"])
    st["api_key"] = os.environ.get("OMNIROUTE_API_KEY", st["api_key"]) or ""
    st["url"] = os.environ.get("OMNIROUTE_URL", st["url"]) or _DEFAULTS["url"]
    st["model"] = os.environ.get("OMNIROUTE_MODEL", st["model"]) or "auto"
    url = str(st["url"]).strip().rstrip("/")
    if url.endswith("/chat/completions"):
        url = url[: -len("/chat/completions")]
    if not url.endswith("/v1"):
        url += "/v1"
    st["url"] = url
    try:
        st["timeout"] = max(1.0, float(st["timeout"]))
    except Exception:
        st["timeout"] = 45.0
    return st


def enabled() -> bool:
    st = settings()
    return bool(st["enabled"]) and not _placeholder(st["api_key"])


def _is_local(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


# ── availability breaker (avoid waiting on a dead gateway for every call) ─────────

_state = {"down_until": 0.0, "was_down": False, "fails": 0, "last_warn": ""}


def _is_down() -> bool:
    return time.monotonic() < _state["down_until"]


def _mark_down(base_seconds: float, reason: str) -> None:
    """Skip OmniRoute for a while. Repeated failures back off: base, 2x, 4x ... capped at 10 minutes."""
    _state["fails"] += 1
    seconds = min(base_seconds * (2 ** (_state["fails"] - 1)), 600.0)
    first = not _state["was_down"]
    _state["down_until"] = time.monotonic() + seconds
    _state["was_down"] = True
    if first or reason != _state["last_warn"]:
        print(f"[OmniRoute] WARN: not answering ({reason}). Using Gemini directly; will retry in {seconds:.0f}s.")
    _state["last_warn"] = reason


def _mark_up() -> None:
    if _state["was_down"]:
        print("[OmniRoute] OK: gateway is answering again.")
    _state.update(was_down=False, down_until=0.0, fails=0, last_warn="")


def _request_specific(e: "OmniRouteError") -> bool:
    """Errors caused by this one request (bad model name, rejected parameter, empty reply) - not an outage."""
    return e.status in (400, 404, 422) or str(e) in ("empty reply", "unexpected reply format")


# ── request conversion (Gemini shape -> OpenAI chat shape) ─────────────────────

_NON_TEXT_PART_ATTRS = ("inline_data", "file_data", "function_call", "function_response",
                        "executable_code", "code_execution_result", "video_metadata")


def _part_text(p):
    """Text of one part, or None if it is anything other than plain text (image, file, video ...)."""
    if isinstance(p, str):
        return p
    if isinstance(p, dict):
        return (p.get("text") or "") if not (set(p) - {"text"}) else None
    for attr in _NON_TEXT_PART_ATTRS:
        if getattr(p, attr, None):
            return None
    t = getattr(p, "text", None)
    return t if isinstance(t, str) else None


def _parts_of(c):
    if isinstance(c, dict):
        return c.get("parts") if "parts" in c else None
    return getattr(c, "parts", None)


def _role_of(c) -> str:
    role = c.get("role") if isinstance(c, dict) else getattr(c, "role", None)
    return "assistant" if role == "model" else "user"


def _joined_text(obj):
    """Text of a str / Part / Content / list of those, or None when not plain text."""
    items = obj if isinstance(obj, (list, tuple)) else [obj]
    out = []
    for it in items:
        parts = _parts_of(it)
        if parts is not None:
            texts = [_part_text(p) for p in parts]
            if any(t is None for t in texts):
                return None
            out.append("\n".join(texts))
        else:
            t = _part_text(it)
            if t is None:
                return None
            out.append(t)
    return "\n".join(out)


def _build_messages(contents, system):
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    items = contents if isinstance(contents, (list, tuple)) else [contents]
    pending = []

    def flush():
        if pending:
            msgs.append({"role": "user", "content": "\n".join(pending)})
            pending.clear()

    for it in items:
        parts = _parts_of(it)
        if parts is not None:                       # a Content with a role
            texts = [_part_text(p) for p in parts]
            if any(t is None for t in texts):
                return None
            flush()
            msgs.append({"role": _role_of(it), "content": "\n".join(texts)})
        else:                                       # loose str / Part: one user turn
            t = _part_text(it)
            if t is None:
                return None
            pending.append(t)
    flush()
    if not any((m["role"] != "system" and m["content"].strip()) for m in msgs):
        return None
    return msgs


# Sampling knobs are deliberately NOT forwarded: several newer models reject max_tokens / temperature with
# HTTP 400, and a plain answer is what these callers need.
_IGNORED = {"temperature", "top_p", "max_output_tokens", "stop_sequences", "thinking_config", "safety_settings",
            "top_k", "seed", "presence_penalty", "frequency_penalty", "http_options", "automatic_function_calling"}


def convert_request(contents, config):
    """-> (messages, params) if this request is plain text OmniRoute can carry, else None (use Gemini)."""
    if config is None:
        cfg = {}
    elif hasattr(config, "model_dump"):
        cfg = config.model_dump(exclude_none=True)
    elif isinstance(config, dict):
        cfg = {k: v for k, v in config.items() if v is not None}
    else:
        return None
    system, params = None, {}
    for key, val in cfg.items():
        if key == "system_instruction":
            system = _joined_text(val)
            if system is None:
                return None
        elif key == "response_mime_type" and val == "text/plain":
            continue
        elif key == "candidate_count" and val == 1:
            continue
        elif key in _IGNORED:
            continue
        else:                                        # tools, schema/JSON mode, modalities, cached content ...
            return None
    msgs = _build_messages(contents, system)
    return (msgs, params) if msgs else None


# ── the call itself ────────────────────────────────────────────────────────────

def _short_error(resp) -> str:
    try:
        j = resp.json()
        err = j.get("error", j)
        msg = err.get("message") if isinstance(err, dict) else str(err)
        return str(msg or resp.text)[:200]
    except Exception:
        return (resp.text or "")[:200]


def completion(messages, params=None, st=None) -> dict:
    """One configured completion, including provider usage and structured tool replies."""
    st = st or settings()
    url = st["url"] + "/chat/completions"
    body = {"model": st["model"], "messages": messages, "stream": False}
    body.update(params or {})
    headers = {"Authorization": f"Bearer {st['api_key']}", "Content-Type": "application/json"}
    sess = requests.Session()
    sess.trust_env = not _is_local(url)             # never send localhost traffic through a system proxy
    try:
        r = sess.post(url, headers=headers, json=body, timeout=(3.05, st["timeout"]),
                      allow_redirects=st.get("allow_redirects", True))
    except requests.ConnectionError:
        raise OmniRouteError("cannot connect - is `omniroute` running?")
    except requests.Timeout:
        raise OmniRouteError(f"no answer within {st['timeout']:.0f}s")
    except requests.RequestException as e:
        raise OmniRouteError(type(e).__name__)
    finally:
        sess.close()
    if r.status_code != 200:
        raise OmniRouteError(f"HTTP {r.status_code}: {_short_error(r)}", r.status_code)
    try:
        return r.json()
    except ValueError as exc:
        raise OmniRouteError("unexpected reply format") from exc


def chat(messages, params=None, st=None) -> str:
    """Return the text of a configured OmniRoute completion."""
    raw = completion(messages, params, st)
    try:
        content = raw["choices"][0]["message"]["content"]
    except Exception:
        raise OmniRouteError("unexpected reply format")
    if isinstance(content, list):                    # content parts -> text
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    content = (content or "").strip()
    if not content:
        raise OmniRouteError("empty reply")
    return content


def _make_response(text: str):
    from google.genai import types
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=[types.Part(text=text)]),
        finish_reason=types.FinishReason.STOP, index=0)])


def _try_route(contents, config):
    """Return a GenerateContentResponse from OmniRoute, or None to let Gemini handle it.
    Raises OmniRouteError only when settings say fallback is off."""
    from core import egress
    if egress.blocks_cloud():          # OmniRoute listens on this PC but forwards to cloud models
        raise OmniRouteError("Local-only mode is on, so OmniRoute (a gateway to cloud models) is not used.")
    st = settings()
    if not (st["enabled"] and not _placeholder(st["api_key"])) or _is_down():
        return None
    try:
        conv = convert_request(contents, config)
    except Exception:
        return None
    if conv is None:
        return None
    msgs, params = conv
    t0 = time.monotonic()
    try:
        text = chat(msgs, params, st)
    except OmniRouteError as e:
        if e.status in (401, 403):
            _mark_down(300, f"key rejected ({e.status}) - check api_key in config/omniroute.json")
        elif _request_specific(e):
            if str(e) != _state["last_warn"]:
                print(f"[OmniRoute] WARN: this request was refused ({e}). Using Gemini for it. "
                      f"If this repeats, check the model with: python -m core.omniroute")
                _state["last_warn"] = str(e)
        else:
            _mark_down(30, str(e))
        if st.get("fallback", True):
            return None
        raise
    _mark_up()
    chars_in = sum(len(m["content"]) for m in msgs)
    print(f"[OmniRoute] routed text request via '{st['model']}' "
          f"({chars_in} chars in, {len(text)} out, {time.monotonic() - t0:.1f}s)")
    return _make_response(text)


def install() -> bool:
    """Wrap google-genai's Models.generate_content once. Safe to call repeatedly."""
    try:
        from google.genai import models as _models
        cls = _models.Models
    except Exception as e:
        print(f"[OmniRoute] WARN: could not hook the Gemini SDK: {e}")
        return False
    orig = cls.generate_content
    if getattr(orig, "_omniroute_wrapped", False):
        return True

    @functools.wraps(orig)
    def generate_content(self, *args, **kwargs):
        if not args:
            try:
                routed = _try_route(kwargs.get("contents"), kwargs.get("config"))
            except OmniRouteError:
                raise
            except Exception:
                routed = None
            if routed is not None:
                return routed
        return orig(self, *args, **kwargs)

    generate_content._omniroute_wrapped = True
    cls.generate_content = generate_content
    st = settings()
    if enabled():
        print(f"[OmniRoute] Text requests will go through {st['url']} (model '{st['model']}'); "
              f"voice stays on Gemini Live.")
    else:
        why = "no api_key set in config/omniroute.json" if _placeholder(st["api_key"]) else "disabled in config"
        print(f"[OmniRoute] Not active ({why}) - JARVIS uses Gemini directly.")
    return True


# ── diagnostics & guided setup ──────────────────────────────────────────────────────

def list_models(st=None) -> list:
    """GET {url}/models -> sorted model ids. Raises OmniRouteError."""
    st = st or settings()
    sess = requests.Session()
    sess.trust_env = not _is_local(st["url"])
    try:
        r = sess.get(st["url"] + "/models", headers={"Authorization": f"Bearer {st['api_key']}"}, timeout=(3.05, 15))
    except requests.ConnectionError:
        raise OmniRouteError("cannot connect - is `omniroute` running?")
    except requests.RequestException as e:
        raise OmniRouteError(type(e).__name__)
    finally:
        sess.close()
    if r.status_code != 200:
        raise OmniRouteError(f"HTTP {r.status_code}: {_short_error(r)}", r.status_code)
    try:
        data = r.json()
        items = data.get("data", data) if isinstance(data, dict) else data
        ids = [(m.get("id") if isinstance(m, dict) else str(m)) for m in items]
    except Exception:
        raise OmniRouteError("unexpected model list format")
    return sorted({i for i in ids if i})


def _chat_check(st, model=None):
    """One tiny question. Returns (reply or None, error or None, seconds)."""
    st = dict(st)
    st["timeout"] = min(st["timeout"], 40.0)
    if model:
        st["model"] = model
    t0 = time.monotonic()
    try:
        text = chat([{"role": "user", "content": "Reply with exactly one word: pong"}], None, st)
        return text, None, time.monotonic() - t0
    except OmniRouteError as e:
        return None, e, time.monotonic() - t0


def _print_failure_help(err: "OmniRouteError", model: str) -> None:
    msg = str(err)
    if err.status in (401, 403):
        print("        The key was rejected. Copy it again from OmniRoute Dashboard > Endpoints,")
        print("        then run:  python -m core.omniroute --set-key")
    elif "cannot connect" in msg:
        print("        Start it in another window with:  omniroute   (dashboard: http://localhost:20128)")
    elif "no answer" in msg:
        print(f"        OmniRoute is running and accepted the request, but model '{model}' did not answer in time.")
        print("        Usually one connected provider is slow, out of quota, or failing. What to do:")
        print("          1. Look at the OmniRoute dashboard > Logs - it shows which provider failed and why.")
        print("          2. Try one specific model instead of 'auto':")
        print("               python -m core.omniroute --models gemini")
        print("               python -m core.omniroute --set-model <a name from that list>")
    elif err.status == 429:
        print("        A provider is rate-limiting or out of quota/credits. Try a model from another provider:")
        print("          python -m core.omniroute --models        then   --set-model <name>")
    elif err.status in (400, 404, 422, 503) or "empty" in msg:
        print("        The gateway answered but could not serve that model. In the dashboard check that a provider")
        print("        is connected (Dashboard > Providers), or pick another model:")
        print("          python -m core.omniroute --models        then   --set-model <name>")
    else:
        print("        Check the OmniRoute window and Dashboard > Logs for the error.")


def _save_config(**changes) -> None:
    data = dict(_DEFAULTS)
    try:
        if CONFIG_PATH.exists():
            old = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                data.update(old)
    except Exception:
        pass                                          # unreadable old file: start from defaults
    data.update(changes)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    _cache.update(mtime=None, data=None)


def _selftest() -> int:
    st = settings()
    print(f"Config file : {CONFIG_PATH}  ({'found' if CONFIG_PATH.exists() else 'NOT FOUND'})")
    print(f"Gateway URL : {st['url']}")
    print(f"Model       : {st['model']}")
    print(f"API key     : {'(not set)' if _placeholder(st['api_key']) else 'set (' + str(len(st['api_key'])) + ' characters)'}")
    if not st["enabled"]:
        print("RESULT: disabled (\"enabled\": false).")
        return 1
    if _placeholder(st["api_key"]):
        print("RESULT: no key saved yet. Run:  python -m core.omniroute --set-key   (or double-click Setup_OmniRoute.bat)")
        return 1
    try:
        ids = list_models(st)
        print(f"Gateway    : reachable, {len(ids)} models listed.")
    except OmniRouteError as e:
        if "cannot connect" in str(e):
            print(f"RESULT: FAILED - {e}")
            _print_failure_help(e, st["model"])
            return 1
        print(f"Gateway    : model list not available ({e}); trying a chat request anyway.")
    print(f"Asking '{st['model']}' a tiny question (waits up to {min(st['timeout'], 40):.0f}s) ...")
    text, err, secs = _chat_check(st)
    if err is None:
        print(f"RESULT: OK - reply {text[:60]!r} in {secs:.1f}s. JARVIS text requests will use OmniRoute.")
        return 0
    print(f"RESULT: FAILED - {err}")
    _print_failure_help(err, st["model"])
    return 1


def _models_cmd(needle=None) -> int:
    st = settings()
    if _placeholder(st["api_key"]):
        print("No key saved yet. Run:  python -m core.omniroute --set-key")
        return 1
    try:
        ids = list_models(st)
    except OmniRouteError as e:
        print(f"FAILED - {e}")
        _print_failure_help(e, st["model"])
        return 1
    if needle:
        hits = [i for i in ids if needle.lower() in i.lower()]
        print(f"{len(hits)} of {len(ids)} models match '{needle}'" + (" (showing 60)" if len(hits) > 60 else "") + ":")
        for i in hits[:60]:
            print("  " + i)
        if not hits:
            print("  (none - try a shorter word, e.g. gemini, openai, deepseek)")
    else:
        groups = {}
        for i in ids:
            groups.setdefault(i.split("/", 1)[0] if "/" in i else "(other)", []).append(i)
        print(f"OmniRoute lists {len(ids)} models. A few per provider (search with:  --models gemini ):")
        for name, items in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:25]:
            print(f"  {name}  ({len(items)}): " + ", ".join(items[:4]) + (" ..." if len(items) > 4 else ""))
    print("\nUse one with:  python -m core.omniroute --set-model <name>")
    return 0


def _set_model(name) -> int:
    name = (name or "").strip().strip("\"'").strip()
    if not name or any(c.isspace() for c in name):
        print("Usage:  python -m core.omniroute --set-model <model name>      (names: python -m core.omniroute --models)")
        return 1
    st = settings()
    if _placeholder(st["api_key"]):
        print("No key saved yet. Run:  python -m core.omniroute --set-key")
        return 1
    print(f"Trying '{name}' (waits up to {min(st['timeout'], 40):.0f}s) ...")
    text, err, secs = _chat_check(st, model=name)
    if err is not None:
        print(f"FAILED - {err}\nNothing changed: JARVIS still uses '{st['model']}'.")
        _print_failure_help(err, name)
        return 1
    _save_config(model=name)
    print(f"OK - '{name}' answered {text[:40]!r} in {secs:.1f}s. Saved: JARVIS text requests will use this model.")
    return 0


def _clean_key(raw: str) -> str:
    k = (raw or "").strip().strip("\"'").strip()
    if k.lower().startswith("bearer "):
        k = k[7:].strip()
    return k


def _set_key() -> int:
    """Ask for the key (hidden), save it into config/omniroute.json keeping other settings, then test."""
    import getpass
    print("Paste your OmniRoute key (from the OmniRoute dashboard > Endpoints) and press Enter.")
    print("Nothing appears while you paste - that is normal, it keeps the key off the screen.")
    try:
        key = _clean_key(getpass.getpass("OmniRoute key: "))
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled - nothing was saved.")
        return 1
    if _placeholder(key) or len(key) < 8 or any(c.isspace() for c in key):
        print("That does not look like a key (empty, too short, or contains spaces). Nothing was saved.")
        return 1
    _save_config(api_key=key)
    print(f"Saved a key of {len(key)} characters to {CONFIG_PATH.name}.\n")
    return _selftest()


def _main(argv) -> int:
    if "--set-key" in argv:
        return _set_key()
    if "--set-model" in argv:
        i = argv.index("--set-model")
        return _set_model(argv[i + 1] if i + 1 < len(argv) else "")
    if "--models" in argv:
        i = argv.index("--models")
        return _models_cmd(argv[i + 1] if i + 1 < len(argv) else None)
    return _selftest()


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
