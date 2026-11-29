import json
import os
import sys
from pathlib import Path

def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"

def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def _write_config(data: dict) -> None:
    """Atomic write: temp file + replace, so a crash can never leave a half-written config.
    The file being replaced is kept as api_keys.json.bak (at most once a minute) in case this one is ever damaged."""
    ensure_config_dir()
    from memory import safe_store
    try:
        safe_store.save(CONFIG_FILE, data, indent=4, valid=lambda d: isinstance(d, dict))
    except OSError:
        with open(CONFIG_FILE, "w", encoding="utf-8") as fh:   # replace() can fail on Windows if the file is locked
            fh.write(json.dumps(data, indent=4))


def load_api_keys() -> dict:
    """The settings file. If it is damaged it is moved aside and the last good backup is used, so a later save
    cannot wipe the keys and preferences it held."""
    if not CONFIG_FILE.exists() and not CONFIG_FILE.with_name(CONFIG_FILE.name + ".bak").exists():
        return {}
    from memory import safe_store
    data, _source = safe_store.load(CONFIG_FILE, valid=lambda d: isinstance(d, dict),
                                    log=lambda m: print(f"[Config] ⚠️ {m}"))
    return data if isinstance(data, dict) else {}

# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede"]
DEFAULT_VOICE    = "Charon"


def get_voice() -> str:
    """Return the configured Live voice, falling back to the default if unset
    or if the stored value is not a voice we recognise."""
    v = load_api_keys().get("voice_name", DEFAULT_VOICE) or DEFAULT_VOICE
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to the default so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    v = (voice_name or "").strip()
    data["voice_name"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    _write_config(data)


def get_wake_word_enabled() -> bool:
    """Whether local wake-word gating is on (assistant sleeps until 'Hey Jarvis')."""
    return load_api_keys().get("wake_word_enabled", False)


def save_wake_word_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["wake_word_enabled"] = bool(enabled)
    _write_config(data)


def get_brief_enabled() -> bool:
    return load_api_keys().get("morning_brief_enabled", False)


def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["morning_brief_enabled"] = enabled
    _write_config(data)


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

def _patch_config(**fields) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data.update(fields)
    _write_config(data)


def get_input_device() -> str:
    """Microphone device name, or '' for the system default."""
    return (load_api_keys().get("input_device", "") or "").strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return load_api_keys().get("plugins_enabled", {}).get(plugin_name, True)


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# printer control/watchdog/autoeject trio) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def save_plugin_config(namespace: str, values: dict) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    _write_config(data)


def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    _write_config(data)

# ═══════════════════════════════════════════════════════════════════════════
#  API keys for every AI provider  (Gemini = voice + vision, DeepSeek/OpenAI = chat brain)
# ═══════════════════════════════════════════════════════════════════════════
PROVIDER_KEY_FIELDS = {
    "gemini":   "gemini_api_key",
    "deepseek": "deepseek_api_key",
    "openai":   "openai_api_key",
    "anthropic": "anthropic_api_key",        # Claude through the Anthropic API (console.anthropic.com), not a Claude.ai login
}
_PLACEHOLDER_PREFIXES = ("PASTE", "YOUR", "<", "XXX", "ENTER", "INSERT")


def clean_key(raw) -> str:
    """Trim whitespace/quotes and reject obvious placeholders ('PASTE_YOUR_KEY_HERE')."""
    k = str(raw or "").strip().strip("\"'").strip()
    if not k or k.upper().startswith(_PLACEHOLDER_PREFIXES):
        return ""
    return k


def get_api_key(provider: str) -> str:
    """Key for 'gemini' | 'deepseek' | 'openai'. Config file first, then the usual env var."""
    field = PROVIDER_KEY_FIELDS.get((provider or "").lower())
    if not field:
        return ""
    k = clean_key(load_api_keys().get(field))
    if not k:
        k = clean_key(os.environ.get(f"{provider.upper()}_API_KEY"))
    return k


def get_all_api_keys() -> dict:
    return {p: get_api_key(p) for p in PROVIDER_KEY_FIELDS}


def mask_key(key: str) -> str:
    k = clean_key(key)
    if not k:
        return ""
    return (k[:4] + "…" + k[-3:]) if len(k) > 10 else "…" * 3


def save_provider_keys(gemini: str | None = None, deepseek: str | None = None,
                       openai: str | None = None, clear: tuple = (), anthropic: str | None = None) -> None:
    """Merge keys into the config. A blank/None value KEEPS the stored key, so re-opening the
    setup screen and pressing save can never wipe a key. Pass names in `clear` to remove one."""
    fields: dict = {}
    for prov, val in (("gemini", gemini), ("deepseek", deepseek), ("openai", openai), ("anthropic", anthropic)):
        v = clean_key(val)
        if v:
            fields[PROVIDER_KEY_FIELDS[prov]] = v
    data = load_api_keys()
    data.update(fields)
    for prov in clear:
        data.pop(PROVIDER_KEY_FIELDS.get(prov, ""), None)
    _write_config(data)


def keys_setup_done() -> bool:
    """True once the first-launch key screen has been completed. It is shown exactly once."""
    return bool(load_api_keys().get("keys_setup_done"))


def mark_keys_setup_done() -> None:
    _patch_config(keys_setup_done=True, setup_version=2)


# ── Generic preferences used by the new features ─────────────────────────────
def get_pref(name: str, default=None):
    v = load_api_keys().get(name, default)
    return default if v is None else v


def save_pref(name: str, value) -> None:
    _patch_config(**{name: value})


def get_brain_priority() -> list:
    """Order in which the text brain tries providers. Empty list = built-in smart default."""
    v = load_api_keys().get("brain_priority")
    return [str(x).lower() for x in v] if isinstance(v, list) else []


def get_preferred_browser() -> str:
    """'auto' (OS default, but never Edge when Chrome exists) | chrome | edge | firefox | brave | opera"""
    return str(load_api_keys().get("preferred_browser", "auto") or "auto").lower()


def get_speak_answers() -> bool:
    """Whether answers shown in the popup / chat are also read aloud (short spoken version)."""
    return bool(load_api_keys().get("speak_answers", True))
