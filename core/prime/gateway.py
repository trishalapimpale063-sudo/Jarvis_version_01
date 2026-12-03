"""Caller-authorized model access through the desktop's existing OmniRoute connection."""
import asyncio
import math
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
        from core import omniroute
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
        settings.update(timeout=max(0.1, min(timeout, settings["timeout"])), model=self.model)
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
            code = "rate_limited" if getattr(exc, "status", None) == 429 else "provider_unavailable"
            raise TaskStop(code, "The selected model could not complete the structured request.") from None


class LocalGateway(OmniGateway):
    """Reuse the desktop completion client for an already-installed loopback Ollama model."""
    def __init__(self, model):
        super().__init__(model, 0, 0)
        if "cloud" in model.casefold():
            raise ValueError("Select an installed local model")

    def settings(self):
        return {"url": "http://127.0.0.1:11434/v1", "model": self.model, "api_key": "", "timeout": 45}

    async def complete(self, request, timeout):
        try:
            installed = await asyncio.to_thread(self.installed)
        except Exception:
            installed = []
        if self.model not in installed:
            raise TaskStop("provider_unavailable", "The configured local model is unavailable.")
        return await super().complete(request, timeout)

    @staticmethod
    def installed():
        import requests
        with requests.Session() as client:
            client.trust_env = False
            response = client.get("http://127.0.0.1:11434/api/tags", timeout=(1, 2), allow_redirects=False)
            response.raise_for_status()
            return sorted(row["name"] for row in response.json()["models"]
                          if not row.get("remote_model") and not row.get("remote_host")
                          and "cloud" not in row["name"].casefold())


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
