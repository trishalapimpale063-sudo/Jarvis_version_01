"""core/providers/gemini_provider.py — Gemini, through the existing code in core/llm_router.py (unchanged)."""
from __future__ import annotations

from core.providers import _facade

NAME = "gemini"
LABEL = "Gemini"
KEY_FIELD = "gemini_api_key"


def available() -> bool:
    return _facade.available(NAME)


def models() -> list[str]:
    return _facade.models(NAME)


def test() -> tuple[bool, str]:
    return _facade.test(NAME)
