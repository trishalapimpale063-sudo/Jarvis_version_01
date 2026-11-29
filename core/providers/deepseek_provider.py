"""core/providers/deepseek_provider.py — DeepSeek, through the existing code in core/llm_router.py (unchanged)."""
from __future__ import annotations

from core.providers import _facade

NAME = "deepseek"
LABEL = "DeepSeek"
KEY_FIELD = "deepseek_api_key"


def available() -> bool:
    return _facade.available(NAME)


def models() -> list[str]:
    return _facade.models(NAME)


def test() -> tuple[bool, str]:
    return _facade.test(NAME)
