"""Caller-authorized model access through the desktop's existing OmniRoute connection."""
import asyncio
import math
import time
from urllib.parse import urlsplit

from .sdk import TaskStop


class OmniGateway:
    def __init__(self, model, input_per_million, output_per_million):
        if not model or model == "auto":
            raise ValueError("Select one deployed model with known pricing")
        if not all(math.isfinite(v) and v >= 0 for v in (input_per_million, output_per_million)):
            raise ValueError("Model prices must be finite and nonnegative")
        self.model = model
        self.input_price = input_per_million
        self.output_price = output_per_million

    def estimate(self, inputs, outputs):
        return (inputs * self.input_price + outputs * self.output_price) / 1_000_000

    def settings(self):
        from core import egress, omniroute
        if egress.blocks_cloud():          # OmniRoute forwards to cloud models, even from localhost
            raise TaskStop("provider_unavailable", "Local-only mode is on: OmniRoute forwards to cloud models, so it is not used.")
        settings = omniroute.settings()
        uri = urlsplit(settings["url"])
        if (not omniroute.enabled() or (uri.scheme != "https" and uri.hostname not in ("localhost", "127.0.0.1", "::1"))):
            raise TaskStop("provider_unavailable", "Configure an enabled local or HTTPS OmniRoute endpoint.")
        return settings

    def output_parameter(self):
        return "max_tokens"

    async def complete(self, request, timeout):
        from core import omniroute
        settings = self.settings()
        settings.update(timeout=max(0.1, min(timeout, settings["timeout"])), model=self.model, allow_redirects=False)
        params = {self.output_parameter(): request["max_tokens"]}
        if request.get("tools"):
            # The specialist decodes and validates the function arguments as data.
            params.update(tools=request["tools"], tool_choice="required")
        else:
            params["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "specialist_result", "strict": True, "schema": request["schema"]}}
        try:
            raw = await asyncio.to_thread(omniroute.completion, request["messages"], params, settings)
            message = raw["choices"][0]["message"]
            usage = raw.get("usage") or {}
            return {"content": message.get("content") or "", "tool_calls": message.get("tool_calls") or [],
                    "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens")}
        except Exception as exc:
            status = getattr(exc, "status", None)
            reason = {401: "credentials were rejected", 403: "access was refused", 404: "the deployment was not found",
                      429: "the provider rate limit was reached", 400: "the request format was refused"}.get(status)
            reason = reason or ("the reply did not contain a usable completion" if isinstance(exc, (KeyError, TypeError, IndexError))
                                else "the connection or completion failed")
            raise TaskStop("rate_limited" if status == 429 else "provider_unavailable",
                           f"{self.model}: {reason}. Check the configured model or choose deterministic tools.") from None


class LocalGateway(OmniGateway):
    """Reuse the desktop completion client for an already-installed loopback Ollama model."""
    def __init__(self, model):
        super().__init__(model, 0, 0)
        if "cloud" in model.casefold():
            raise ValueError("Select an installed local model")

    def settings(self):
        return {"url": "http://127.0.0.1:11434/v1", "model": self.model, "api_key": "", "timeout": 45}

    @staticmethod
    def response_request(request):
        # Workers accept a JSON content reply for single schema-shaped result functions.
        # Ask Ollama to constrain decoding at generation time. A genuine choice of tools stays intact.
        tools = request.get("tools") or ()
        if len(tools)==1 and tools[0].get("function",{}).get("parameters")==request.get("schema") and request.get("schema"):
            return {**request,"tools":[]}
        return request

    async def complete(self, request, timeout):
        try:
            installed = await asyncio.to_thread(self.installed)
        except Exception:
            installed = []
        if self.model not in installed:
            raise TaskStop("provider_unavailable", "The configured local model is unavailable.")
        return await super().complete(self.response_request(request), timeout)

    @staticmethod
    def catalog():
        import requests
        with requests.Session() as client:
            client.trust_env = False
            response = client.get("http://127.0.0.1:11434/api/tags", timeout=(1, 2), allow_redirects=False)
            response.raise_for_status()
            return [row for row in response.json()["models"] if not row.get("remote_model")
                    and not row.get("remote_host") and "cloud" not in row["name"].casefold()]

    @classmethod
    def installed(cls):
        return sorted(row["name"] for row in cls.catalog())


class AutoLocalGateway(LocalGateway):
    """Select a compatible installed local model before submitting the first request."""
    assignment = "@automatic-local"

    def __init__(self, objective, agent):
        super().__init__(self.assignment)
        from core.brain import looks_hard
        self.prefer_reasoning = looks_hard(objective) or agent in {"forge", "nexus"}

    def select(self, tools, deadline):
        import requests
        rows = sorted(self.catalog(), key=lambda row: (row.get("size", 0), row["name"]))
        fallback = None
        with requests.Session() as client:
            client.trust_env = False
            for row in rows[:12]:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    response = client.post("http://127.0.0.1:11434/api/show", json={"model": row["name"]},
                                           timeout=(1, min(2, remaining)), allow_redirects=False)
                    response.raise_for_status()
                    caps = response.json().get("capabilities") or []
                except (requests.RequestException, ValueError):
                    continue
                if "completion" not in caps or (tools and "tools" not in caps):
                    continue
                if not self.prefer_reasoning or "thinking" in caps:
                    return row["name"]
                fallback = fallback or row["name"]
        return fallback

    async def complete(self, request, timeout):
        deadline = time.monotonic() + timeout
        request = self.response_request(request)
        try:
            selected = await asyncio.to_thread(self.select, bool(request.get("tools")), deadline)
        except (OSError, ValueError, KeyError):
            selected = None
        if not selected or time.monotonic() >= deadline:
            raise TaskStop("provider_unavailable", "No compatible local model was available within the deadline.")
        self.model = selected
        return await OmniGateway.complete(self, request, deadline - time.monotonic())


class DesktopGateway(OmniGateway):
    """A single priced OpenAI-compatible desktop deployment chosen by the caller."""
    def __init__(self, provider, model, input_price, output_price):
        super().__init__(model, input_price, output_price)
        self.provider = provider

    def settings(self):
        from core import llm_router
        if self.provider not in llm_router.ENDPOINTS or self.provider not in llm_router.available():
            raise TaskStop("provider_unavailable", "The selected desktop provider is unavailable.")
        return {"url": llm_router.ENDPOINTS[self.provider]["base"], "model": self.model,
                "api_key": llm_router.cfg.get_api_key(self.provider), "timeout": 30}

    def output_parameter(self):
        return "max_completion_tokens" if self.provider == "openai" else "max_tokens"


class FixtureGateway:
    """Explicit diagnostics-only replay of a user-supplied model reply."""
    model = "mock"
    def __init__(self, reply):
        if not isinstance(reply, dict) or not isinstance(reply.get("content"), str):
            raise ValueError("Fixture needs a structured ModelReply with text content")
        self.reply = reply

    def estimate(self, inputs, outputs):
        return 0.

    async def complete(self, request, timeout):
        return dict(self.reply)
