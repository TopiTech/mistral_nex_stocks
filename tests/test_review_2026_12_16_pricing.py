"""H-3 regression tests: unknown-model pricing must be flagged as estimated.

Models missing from ``AIState._MISTRAL_PRICING`` were silently priced at the
cheapest known rates (understating Large-class usage ~20x). They now use the
shared ``_UNKNOWN_MODEL_PRICING`` fallback and carry ``pricing_estimated``.
"""

from __future__ import annotations

from ai_state import AIState


def _fresh_state() -> AIState:
    return AIState()


def test_known_model_not_flagged_as_estimated():
    ai = _fresh_state()
    with ai.mistral_usage_lock:
        ai.mistral_call_count = 1
        ai.mistral_total_prompt_tokens = 1_000_000
        ai.mistral_total_completion_tokens = 0
        ai.mistral_model_usage = {
            "mistral-small-2603": {"calls": 1, "prompt_tokens": 1_000_000, "completion_tokens": 0}
        }
    stats = ai.mistral_usage_stats()
    assert stats["by_model"]["mistral-small-2603"]["pricing_estimated"] is False
    assert stats["by_model"]["mistral-small-2603"]["estimated_cost_usd"] == 0.10


def test_unknown_model_uses_fallback_and_is_flagged():
    ai = _fresh_state()
    with ai.mistral_usage_lock:
        ai.mistral_call_count = 1
        ai.mistral_total_prompt_tokens = 1_000_000
        ai.mistral_total_completion_tokens = 1_000_000
        ai.mistral_model_usage = {
            "some-future-large-model": {
                "calls": 1,
                "prompt_tokens": 1_000_000,
                "completion_tokens": 1_000_000,
            }
        }
    stats = ai.mistral_usage_stats()
    row = stats["by_model"]["some-future-large-model"]
    assert row["pricing_estimated"] is True
    expected = AIState._UNKNOWN_MODEL_PRICING["prompt"] + AIState._UNKNOWN_MODEL_PRICING["completion"]
    assert abs(row["estimated_cost_usd"] - expected) < 1e-6


def test_residual_unknown_tokens_flagged_estimated():
    ai = _fresh_state()
    with ai.mistral_usage_lock:
        ai.mistral_call_count = 1
        ai.mistral_total_prompt_tokens = 500_000
        ai.mistral_total_completion_tokens = 0
        ai.mistral_model_usage = {}
    stats = ai.mistral_usage_stats()
    assert stats["by_model"]["unknown"]["pricing_estimated"] is True
    expected = 500_000 / 1e6 * AIState._UNKNOWN_MODEL_PRICING["prompt"]
    assert abs(stats["by_model"]["unknown"]["estimated_cost_usd"] - expected) < 1e-6
