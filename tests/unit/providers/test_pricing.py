"""Tests for cost estimation.

The property that matters most is negative: an unknown model must return
``None``, never a plausible-looking guess. A wrong cost figure ends up in a
budget spreadsheet, where it is worse than no figure at all.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from vibewithai.models import TokenUsage
from vibewithai.providers.pricing import (
    MODEL_PRICES,
    ModelPrice,
    estimate_cost,
    price_for,
)


class TestPriceLookup:
    @pytest.mark.parametrize(
        "model",
        ["gpt-4o-mini", "claude-sonnet-4-5", "gemini-2.0-flash", "deepseek-chat"],
    )
    def test_finds_known_models(self, model):
        assert price_for(model) is not None

    def test_resolves_a_dated_snapshot_to_its_family(self):
        # Vendors append dates; a table entry per snapshot would never keep up.
        assert price_for("gpt-4o-mini-2024-07-18") == price_for("gpt-4o-mini")

    def test_longest_prefix_wins(self):
        # `gpt-4o` must not shadow `gpt-4o-mini`, which is ten times cheaper.
        assert price_for("gpt-4o-mini").prompt < price_for("gpt-4o").prompt

    def test_strips_a_provider_prefix(self):
        assert price_for("anthropic/claude-sonnet-4-5") == price_for("claude-sonnet-4-5")

    def test_an_unknown_model_returns_none_rather_than_a_guess(self):
        assert price_for("some-model-nobody-has-heard-of") is None
        assert price_for("") is None

    def test_overrides_take_precedence_over_the_table(self):
        custom = {"gpt-4o-mini": ModelPrice(Decimal("99"), Decimal("99"))}
        assert price_for("gpt-4o-mini", custom).prompt == Decimal("99")

    def test_overrides_can_price_an_unknown_model(self):
        # The supported path when a vendor ships a model before we do.
        custom = {"brand-new-model": ModelPrice(Decimal("1"), Decimal("2"))}
        assert price_for("brand-new-model", custom) is not None


class TestCostArithmetic:
    def test_prices_are_per_million_tokens(self):
        cost = estimate_cost("gpt-4o-mini", TokenUsage(prompt_tokens=1_000_000))
        assert cost == Decimal("0.15")

    def test_prompt_and_completion_are_billed_at_different_rates(self):
        cost = estimate_cost(
            "gpt-4o-mini", TokenUsage(prompt_tokens=1_000_000, completion_tokens=1_000_000)
        )
        assert cost == Decimal("0.15") + Decimal("0.60")

    def test_cached_tokens_are_billed_at_the_cached_rate(self):
        # Half the prompt cached: half at full rate, half at the cached rate.
        cost = estimate_cost(
            "gpt-4o-mini",
            TokenUsage(prompt_tokens=1_000_000, cached_tokens=500_000),
        )
        expected = Decimal("0.15") * Decimal("0.5") + Decimal("0.075") * Decimal("0.5")
        assert cost == expected

    def test_cached_tokens_are_not_billed_twice(self):
        cached = estimate_cost("gpt-4o-mini", TokenUsage(1_000_000, 0, 1_000_000))
        uncached = estimate_cost("gpt-4o-mini", TokenUsage(1_000_000, 0, 0))
        assert cached < uncached

    def test_cached_tokens_cannot_exceed_prompt_tokens(self):
        # A provider reporting nonsense must not produce a negative bill.
        assert estimate_cost("gpt-4o-mini", TokenUsage(100, 0, 999_999)) >= 0

    def test_a_model_without_a_cached_rate_bills_the_full_prompt_rate(self):
        # The conservative assumption: never under-report.
        price = ModelPrice(Decimal("10"), Decimal("10"), cached_prompt=None)
        assert price.cost(TokenUsage(1_000_000, 0, 1_000_000)) == Decimal("10")

    def test_zero_usage_costs_nothing(self):
        assert estimate_cost("gpt-4o-mini", TokenUsage()) == Decimal(0)

    def test_local_models_are_free(self):
        assert estimate_cost("llama3.2", TokenUsage(1_000_000, 1_000_000)) == Decimal(0)

    def test_an_unknown_model_yields_none_not_zero(self):
        # Zero would read as "this was free", which is a different claim.
        assert estimate_cost("unknown-model", TokenUsage(1_000_000)) is None

    def test_uses_decimal_so_money_does_not_drift(self):
        cost = estimate_cost("gpt-4o-mini", TokenUsage(prompt_tokens=333_333))
        assert isinstance(cost, Decimal)


class TestTableIntegrity:
    def test_every_price_is_non_negative(self):
        for model, price in MODEL_PRICES.items():
            assert price.prompt >= 0, model
            assert price.completion >= 0, model

    def test_cached_rates_are_never_more_expensive_than_full_rates(self):
        for model, price in MODEL_PRICES.items():
            if price.cached_prompt is not None:
                assert price.cached_prompt <= price.prompt, model

    def test_completion_is_never_cheaper_than_prompt_for_hosted_models(self):
        # Output tokens cost more than input everywhere; a table entry that
        # inverts this is a transcription error.
        for model, price in MODEL_PRICES.items():
            if price.prompt > 0:
                assert price.completion >= price.prompt, model

    def test_prices_are_decimals_not_floats(self):
        for model, price in MODEL_PRICES.items():
            assert isinstance(price.prompt, Decimal), model
            assert isinstance(price.completion, Decimal), model
