"""Shared helpers for the provider facades (OpenAI, Gemini, DeepSeek keep their existing code in core/llm_router.py)."""
from __future__ import annotations


def available(name: str) -> bool:
    from memory import config_manager as cfg
    return bool(cfg.get_api_key(name))


def models(name: str) -> list[str]:
    from core import llm_router
    return llm_router.list_models(name)


def test(name: str) -> tuple[bool, str]:
    from core import llm_router
    from memory import config_manager as cfg
    key = cfg.get_api_key(name)
    if not key:
        return False, "No API key saved."
    return llm_router.verify_saved_key(name, key)
