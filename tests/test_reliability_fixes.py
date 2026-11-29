"""
Fixes of 15 Nov 2026 (evening): screen vision that no longer waits on one stalled model, the Air Cursor glide loop that
no longer spins, and the deep-reasoning mode for complex questions (OpenAI first). All on fakes: no network, no mouse.
"""
from __future__ import annotations

import math
import time

import pytest

from core import llm_router as router


# ── vision: first good answer wins ──────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def two_models(monkeypatch):
    monkeypatch.setattr(router, "provider_order", lambda *a, **k: ["gemini"])
    monkeypatch.setattr(router, "pick_models", lambda prov, tier="fast", **kw: ["slow-model", "quick-model"])
    monkeypatch.setattr(router, "_supports", lambda *a, **k: True)
    monkeypatch.setattr(router, "_model_cooling", lambda *a, **k: False)
    monkeypatch.setattr(router, "_is_cooling", lambda *a, **k: False)
    monkeypatch.setattr(router, "_model_cooldown", lambda *a, **k: None)
    monkeypatch.setattr(router, "_cooldown", lambda *a, **k: None)
    calls = []

    def set_call(fn):
        def call(prov, model, *a, **k):
            calls.append(model)
            res = fn(model)
            res.provider, res.model = prov, model
            return res
        monkeypatch.setattr(router, "_call", call)
    return set_call, calls


def test_a_stalled_model_does_not_hold_the_answer(two_models):
    set_call, calls = two_models

    def fn(model):
        if model == "slow-model":
            time.sleep(1.5)
        return router.LLMResult(text=f"from {model}")
    set_call(fn)
    t = time.monotonic()
    res = router.race([{"role": "user", "content": "x"}], need_vision=True, stagger=0.1, budget=3.0)
    assert res.text == "from quick-model" and time.monotonic() - t < 1.0
    assert calls == ["slow-model", "quick-model"]


def test_a_failing_model_hands_over_at_once_and_all_failing_raises(two_models):
    set_call, calls = two_models

    def fn(model):
        if model == "slow-model":
            raise router.LLMError("gone", "model", provider="gemini")
        return router.LLMResult(text="ok")
    set_call(fn)
    t = time.monotonic()
    assert router.race([{"role": "user", "content": "x"}], stagger=5.0, budget=8.0).text == "ok"
    assert time.monotonic() - t < 1.0                                   # did not wait out the stagger

    def bad(model):
        raise router.LLMError("gone", "server", provider="gemini")
    set_call(bad)
    with pytest.raises(router.LLMError):
        router.race([{"role": "user", "content": "x"}], stagger=0.05, budget=1.0)


def test_a_fast_first_model_is_the_only_one_asked(two_models):
    set_call, calls = two_models
    set_call(lambda model: router.LLMResult(text="quick"))
    assert router.race([{"role": "user", "content": "x"}], stagger=1.0).text == "quick"
    assert calls == ["slow-model"]


def test_vision_tries_another_provider_before_retrying_the_first(two_models, monkeypatch):
    set_call, calls = two_models
    monkeypatch.setattr(router, "provider_order", lambda *a: ["openai", "gemini"])
    monkeypatch.setattr(router, "pick_models", lambda prov, tier, *, cached_only:
                        [f"{prov}-{i}" for i in range(3)] if cached_only else [])

    def answer(model):
        if model.startswith("openai"):
            raise router.LLMError("out of credits", "quota")
        return router.LLMResult(text="screen contents")

    set_call(answer)
    result = router.race([{"role": "user", "content": "read"}], need_vision=True)
    assert result.provider == "gemini"
    assert calls == ["openai-0", "gemini-0"]


def test_vision_does_not_retry_models_on_cooldown(two_models, monkeypatch):
    monkeypatch.setattr(router, "_model_cooling", lambda *a: True)
    monkeypatch.setattr(router, "chat", lambda *a, **kw: pytest.fail("used the long retry path"))
    with pytest.raises(router.LLMError, match="No available model"):
        router.race([{"role": "user", "content": "read"}], need_vision=True)


def test_screen_reading_uses_the_race(monkeypatch):
    from core import vision
    seen = {}

    def fake_race(msgs, **kw):
        seen.update(kw)
        return router.LLMResult(text=" a reading ")
    monkeypatch.setattr(router, "race", fake_race)
    shot = vision.Shot(b"x", "image/png", 1, 1, 0, 0, 1, 1)
    assert vision._vision("what is this", shot) == "a reading"
    assert seen["need_vision"] is True and seen["budget"] <= 13.0


# ── Air Cursor: the glide thread is paced ─────────────────────────────────────────────────────────────────────────
def test_glide_thread_is_paced_and_still_arrives(monkeypatch):
    from core import cursor_controller as cc
    from core import inputs
    sent = []
    monkeypatch.setattr(inputs, "move_to", lambda x, y: sent.append((x, y)))
    g = cc._Glide(0.02)
    try:
        t0 = time.monotonic()
        i = 0
        while time.monotonic() - t0 < 0.6:                              # a hand that never stops moving
            i += 1
            g.set(500 + 200 * math.sin(i / 7.0), 400 + 100 * math.cos(i / 9.0))
            time.sleep(0.02)
        assert 15 < len(sent) <= 0.6 * cc.GLIDE_HZ * 1.4                # it used to send ~450 a second, flat out
        g.set(900, 100)
        time.sleep(0.4)
        assert sent[-1] == (900, 100)                                   # and it still reaches the target
        n = len(sent)
        time.sleep(0.3)
        assert len(sent) == n                                           # idle once it has arrived
    finally:
        g.stop()


# ── deep reasoning for complex work, OpenAI first ─────────────────────────────────────────────────────────────────
def test_complex_requests_get_the_reasoning_protocol(monkeypatch):
    from core import deep_reasoning
    from core.brain import Brain
    b = Brain(ui=None)
    monkeypatch.setattr(deep_reasoning, "enabled", lambda: True)
    assert "DEEP REASONING MODE" in b.system_prompt(deep=True)
    assert "DEEP REASONING MODE" in b.system_prompt(solving=True)
    assert "DEEP REASONING MODE" not in b.system_prompt()               # everyday chat stays light
    monkeypatch.setattr(deep_reasoning, "enabled", lambda: False)
    assert "DEEP REASONING MODE" not in b.system_prompt(deep=True)


def test_openai_stays_first_and_the_reasoning_model_leads_when_the_key_has_it(monkeypatch):
    from core import deep_reasoning
    assert router.DEFAULT_ORDER[0] == "openai" and router.HARD_ORDER[0] == "openai"
    assert router._openai_rank("gpt-6-astra", "smart") > router._openai_rank("gpt-5.6-sol", "smart")
    assert router._openai_rank("gpt-6-astra", "fast") is None           # never used for quick chit-chat
    monkeypatch.setattr(deep_reasoning, "enabled", lambda: True)
    monkeypatch.setattr(deep_reasoning, "reasoning_models", lambda: ["gpt-6-astra"])
    have = ["gpt-5.6-sol", "GPT-6-Astra"]
    assert deep_reasoning.prefer("openai", ["gpt-5.6-sol"], have) == ["GPT-6-Astra", "gpt-5.6-sol"]
    assert deep_reasoning.prefer("openai", ["gpt-5.6-sol"], ["gpt-5.6-sol"]) == ["gpt-5.6-sol"]      # not offered: not tried
    assert deep_reasoning.prefer("gemini", ["gemini-2.5-pro"], have) == ["gemini-2.5-pro"]


def test_hard_questions_ask_openai_for_high_effort(monkeypatch):
    sent = {}

    class Resp:
        status_code = 200
        text = ""

        def close(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "42"}, "finish_reason": "stop"}]}

    def fake_post(url, headers=None, json=None, **kw):
        sent.update(json or {})
        return Resp()
    monkeypatch.setattr(router.requests, "post", fake_post)
    monkeypatch.setattr(router.cfg, "get_api_key", lambda prov: "test-key")
    monkeypatch.setattr(router, "_deep", lambda: True)
    router._chat_openai_compat("openai", "gpt-x", [{"role": "user", "content": "prove it"}], None, None, "smart", True, None, 30)
    assert sent["reasoning_effort"] == "high"
    router._chat_openai_compat("openai", "gpt-x", [{"role": "user", "content": "hi"}], None, None, "fast", False, None, 30)
    assert sent["reasoning_effort"] == "low"


# ── saving an API key says whether it works ─────────────────────────────────────────────────────────────────────
def test_a_key_id_is_recognised_as_not_a_secret_key(monkeypatch):
    called = []
    monkeypatch.setattr(router, "check_key", lambda p, k: called.append(p) or (True, "ok"))
    ok, text = router.verify_saved_key("openai", "key_AbCdEfGhIjKlMn9Xs7")
    assert not ok and "not a OpenAI secret key" in text and "'sk-'" in text and called == []       # no network call wasted
    assert "AbCdEfGh" not in text                                                                   # the key is not echoed
    ok, text = router.verify_saved_key("openai", "sk-short")
    assert not ok and "cut short" in text


def test_a_well_formed_key_is_checked_with_the_provider(monkeypatch):
    good = "sk-proj-" + "a" * 60
    monkeypatch.setattr(router, "pick_models", lambda p, t="fast": ["m"])
    monkeypatch.setattr(router, "_call", lambda *a, **k: router.LLMResult(text="ok"))
    monkeypatch.setattr(router, "check_key", lambda p, k: (True, "ok"))
    assert router.verify_saved_key("openai", good) == (True, "OpenAI key works.")
    monkeypatch.setattr(router, "check_key", lambda p, k: (False, f"401 Incorrect API key provided: {k}"))
    ok, text = router.verify_saved_key("openai", good)
    assert not ok and "not accepted" in text and good not in text and good[-4:] not in text
    monkeypatch.setattr(router, "check_key", lambda p, k: (False, "429 You exceeded your current quota"))
    assert "no credit or quota" in router.verify_saved_key("openai", good)[1]
    monkeypatch.setattr(router, "check_key", lambda p, k: (True, "ok"))
    assert router.verify_saved_key("gemini", "AQ.anything-goes-here")[0]                           # Gemini keys come in several shapes


def test_saving_keys_starts_the_check(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    import ui as ui_mod
    seen = {}
    monkeypatch.setattr(ui_mod.MainWindow, "_check_saved_keys", lambda self, providers: seen.setdefault("p", providers))
    src = __import__("inspect").getsource(ui_mod.MainWindow._on_setup_done)
    assert "_check_saved_keys" in src
    assert app is not None


def test_a_valid_key_on_an_account_without_credit_is_reported(monkeypatch):
    good = "sk-proj-" + "b" * 60
    monkeypatch.setattr(router, "check_key", lambda p, k: (True, "ok"))
    monkeypatch.setattr(router, "pick_models", lambda p, t="fast": ["m"])

    def no_credit(*a, **k):
        raise router.LLMError("openai 429: You have no credits remaining.", "quota", 429, "openai")
    monkeypatch.setattr(router, "_call", no_credit)
    ok, text = router.verify_saved_key("openai", good)
    assert not ok and "no credit" in text and "billing" in text
