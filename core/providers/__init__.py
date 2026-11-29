"""
core/providers — one small module per AI model provider, all behind the same interface.

core/llm_router.py stays the single place that decides WHICH provider and model answer (order, cooldowns, fallback,
per-task models). These modules describe each provider and, for Anthropic, do the actual call:

    anthropic_provider.py   Claude through the official Anthropic SDK (Messages API): streaming, tools, vision
    openai_provider.py      facade over the router's existing OpenAI path
    gemini_provider.py      facade over the router's existing Gemini path
    deepseek_provider.py    facade over the router's existing DeepSeek path

Every provider exposes: NAME, LABEL, KEY_FIELD, available(), models(), test() -> (ok, sentence).
API keys come from config/api_keys.json through memory/config_manager.py, exactly as before. An Anthropic API key is
billed separately from a Claude.ai subscription: Claude Pro / Max does not include API access.
"""
from __future__ import annotations

from importlib import import_module

NAMES = ("openai", "gemini", "deepseek", "anthropic")


def get(name: str):
    return import_module(f"core.providers.{name}_provider")


def all_status() -> list[dict]:
    """For the Integration Manager: which providers have a key. No network call (test() does that)."""
    out = []
    for n in NAMES:
        try:
            p = get(n)
            out.append({"name": n, "label": p.LABEL, "configured": p.available(), "key_field": p.KEY_FIELD})
        except Exception as e:
            out.append({"name": n, "label": n, "configured": False, "error": f"{type(e).__name__}: {e}"})
    return out
