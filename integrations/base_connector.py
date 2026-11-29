"""
integrations/base_connector.py — what every service connector is.

A connector is a real link to an outside service or app (Gmail, Outlook, Telegram, GitHub, WhatsApp, an MCP server). It
is shown as CONNECTED only after test_connection() has really reached the service with the stored credentials (or, for
a desktop app, really found it); nothing here ever claims a connection it did not check.

Subclasses set the class attributes and implement test_connection() and _tools(). Secrets go through the credential
vault (DPAPI); everything else is ordinary settings in config/integrations.json.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

DISCONNECTED, CONNECTED, ERROR, NOT_CONFIGURED, UNAVAILABLE, NEEDS_APPROVAL = (
    "disconnected", "connected", "error", "not_configured", "unavailable", "needs_approval")
UNVERIFIED = "unverified"
CATEGORIES = ("Communication", "Email and Productivity", "AI Providers", "Developer Tools", "Storage", "Custom Integrations")


@dataclass
class Field:
    key: str
    label: str
    secret: bool = False
    required: bool = True
    help: str = ""
    default: str = ""


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict
    handler: Callable[[dict], str]
    level: int = 1                    # 1 reads, 2 changes something reversible, 3 leaves the PC / cannot be undone
    confirm: bool = False             # True: the connector asks the user on screen before it acts (always, cards or not)
    timeout: float = 60.0
    feature: str = ""                 # an optional permission the user must enable first (e.g. "send")

    def declaration(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


def params(props: dict, required: list[str] | None = None) -> dict:
    """Gemini-style parameter schema (the tool bus format) from {"name": ("STRING", "description")}."""
    out = {"type": "OBJECT", "properties": {k: {"type": t, "description": d} for k, (t, d) in props.items()}}
    if required:
        out["required"] = required
    return out


class BaseConnector:
    id = "base"
    name = "Connector"
    category = "Custom Integrations"
    icon = "🔌"
    description = ""
    fields: list = []                 # what the user fills in to configure it
    features: dict = {}               # optional permissions: {"send": "Send e-mail (asks you every time)"}
    auth_kind = "none"                # none | token | oauth | app
    connection_status = CONNECTED
    docs = ""
    native_tools: list = []           # existing JARVIS tools this connector's service already has (not re-registered)

    def __init__(self, registry):
        self.registry = registry

    # ── state kept by the registry ─────────────────────────────────────────────────────────────────────────────
    @property
    def state(self) -> dict:
        return self.registry.state_of(self.id)

    @property
    def settings(self) -> dict:
        return dict(self.state.get("settings") or {})

    def secrets(self) -> dict:
        return self.registry.vault.get(self.id)

    def save_secrets(self, **values) -> None:
        self.registry.vault.update(self.id, **values)

    def enabled_features(self) -> set:
        return set(self.state.get("features") or [])

    def configured(self) -> bool:
        s, sec = self.settings, self.secrets()
        return all((sec.get(f.key) if f.secret else s.get(f.key)) for f in self.fields if f.required)

    def configure(self, values: dict) -> None:
        """Split what the user typed into secrets (vault) and settings (plain config). Blank secret = keep the stored one."""
        plain, secret = {}, {}
        for f in self.fields:
            v = str(values.get(f.key, "") or "").strip()
            if f.secret:
                if v:
                    secret[f.key] = v
            else:
                plain[f.key] = v or f.default
        if secret:
            self.save_secrets(**secret)
        self.registry.update_state(self.id, settings={**self.settings, **plain})

    # ── lifecycle (the registry records status around these) ───────────────────────────────────────────────────
    def connect(self, interactive: bool = True) -> tuple[bool, str]:
        if not self.configured():
            return False, f"{self.name} is not set up yet: " + ", ".join(f.label for f in self.fields if f.required) + "."
        return self.test_connection()

    def disconnect(self) -> str:
        self.registry.vault.delete(self.id)
        return f"{self.name} disconnected and its stored credentials were deleted from this PC."

    def test_connection(self) -> tuple[bool, str]:
        raise NotImplementedError

    def enable_feature(self, feature: str) -> tuple[bool, str]:
        if feature not in self.features:
            return False, f"{self.name} has no permission called {feature}."
        feats = self.enabled_features() | {feature}
        self.registry.update_state(self.id, features=sorted(feats))
        return True, f"{self.features[feature]} is now allowed."

    # ── tools ─────────────────────────────────────────────────────────────────────────────────────────────────
    def _tools(self) -> list[ToolSpec]:
        return []

    def get_available_tools(self) -> list[ToolSpec]:
        feats = self.enabled_features()
        return [t for t in self._tools() if not t.feature or t.feature in feats]

    def all_tools(self) -> list[ToolSpec]:
        return self._tools()

    def permissions(self) -> dict:
        return {t.name: {"level": t.level, "confirm": t.confirm, "feature": t.feature} for t in self._tools()}

    def capabilities(self) -> list[str]:
        caps = [t.description.split(".")[0] for t in self.get_available_tools()]
        if self.native_tools:
            caps.append("uses JARVIS's built-in " + ", ".join(self.native_tools))
        return caps

    def execute_tool(self, name: str, args: dict) -> str:
        spec = next((t for t in self.get_available_tools() if t.name == name), None)
        if spec is None:
            locked = next((t for t in self._tools() if t.name == name), None)
            if locked is not None:
                return f"{name} is not allowed yet: enable '{self.features.get(locked.feature, locked.feature)}' for {self.name} in Settings → Integrations."
            return f"{self.name} has no tool called {name}."
        missing = [k for k in (spec.parameters.get("required") or []) if not str(args.get(k, "") or "").strip()]
        if missing:
            return f"I did not run {name} because it needs {', '.join(missing)}. Please specify that."
        if spec.confirm:
            return self._confirmed(spec, args)
        return spec.handler(args)

    def _confirmed(self, spec: ToolSpec, args: dict) -> str:
        from core import confirm
        from core.audit import fingerprint
        detail = "\n".join(f"{k}: {str(v)[:400]}" for k, v in args.items() if v not in (None, ""))
        return confirm.request(key=f"{spec.name}:{fingerprint(spec.name, args)}", title=f"{self.name}: {spec.description.split('.')[0]}?",
                               detail=f"{detail}\n\nThis cannot be undone.", run=lambda: spec.handler(args), always=True)

    # ── helpers for HTTP connectors ───────────────────────────────────────────────────────────────────────────
    @staticmethod
    def http_error(service: str, r) -> str:
        try:
            body = r.json()
            msg = body.get("error", {}).get("message") if isinstance(body.get("error"), dict) else (
                body.get("message") or body.get("description") or body.get("error_description") or body.get("error"))
        except Exception:
            msg = (getattr(r, "text", "") or "")[:200]
        code = getattr(r, "status_code", "?")
        hint = {401: " (the credentials were rejected)", 403: " (not allowed: a permission or scope is missing)",
                404: " (not found)", 429: " (rate limited: try again later)"}.get(code, "")
        from integrations.credential_vault import redact
        return redact(f"{service} said {code}{hint}: {msg or 'no details'}")


def now() -> float:
    return time.time()
