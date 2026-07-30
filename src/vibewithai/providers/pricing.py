"""Token pricing, so a result can report what it cost.

Two things make this honest rather than misleading:

* **It is an estimate, and says so.** The field is ``estimated_cost``, not
  ``cost``. Vendor prices change without notice, a table in a released package
  is a snapshot, and discounts, committed-use pricing and regional rates are
  invisible from here.
* **An unknown model returns ``None``, never a guess.** A silently wrong number
  is worse than no number: it will be put in a budget spreadsheet.

Prices are US dollars per million tokens, matching how every vendor publishes
them. Users override with a ``[pricing]`` table in their configuration, which is
the supported path when a price changes before the package does.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Mapping

    from vibewithai.models import TokenUsage

__all__ = ["ModelPrice", "estimate_cost", "price_for"]

#: Tokens per pricing unit. Vendors quote per million.
_PER_UNIT: Final = Decimal(1_000_000)


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """Published price for one model, in USD per million tokens.

    Args:
        prompt: Cost per million input tokens.
        completion: Cost per million output tokens.
        cached_prompt: Cost per million input tokens served from the provider's
            prompt cache. ``None`` means the provider charges the full prompt
            rate, which is the conservative assumption.
    """

    prompt: Decimal
    completion: Decimal
    cached_prompt: Decimal | None = None

    def cost(self, usage: TokenUsage) -> Decimal:
        """Return the estimated cost of ``usage``.

        Cached prompt tokens are billed at the cached rate and deducted from the
        full-rate prompt count, rather than being charged twice.

        Args:
            usage: Token counts from a completion.

        Returns:
            Cost in USD.
        """
        cached = min(usage.cached_tokens, usage.prompt_tokens)
        uncached = usage.prompt_tokens - cached

        total = self.prompt * Decimal(uncached)
        if cached:
            rate = self.cached_prompt if self.cached_prompt is not None else self.prompt
            total += rate * Decimal(cached)
        total += self.completion * Decimal(usage.completion_tokens)
        return total / _PER_UNIT


def _price(prompt: str, completion: str, cached: str | None = None) -> ModelPrice:
    """Build a price from decimal strings, avoiding binary float error."""
    return ModelPrice(
        prompt=Decimal(prompt),
        completion=Decimal(completion),
        cached_prompt=Decimal(cached) if cached is not None else None,
    )


#: Published list prices in USD per million tokens, current at release.
#:
#: Matching is by prefix, longest first, so ``gpt-4o-mini-2024-07-18`` resolves
#: through ``gpt-4o-mini``. Dated snapshots therefore need no separate entry.
#:
#: This table will go stale. That is expected and is why `[pricing]` overrides
#: exist and why unknown models yield ``None``.
MODEL_PRICES: Final[dict[str, ModelPrice]] = {
    # OpenAI
    "gpt-4o-mini": _price("0.15", "0.60", "0.075"),
    "gpt-4o": _price("2.50", "10.00", "1.25"),
    "gpt-4.1-mini": _price("0.40", "1.60", "0.10"),
    "gpt-4.1": _price("2.00", "8.00", "0.50"),
    "o4-mini": _price("1.10", "4.40", "0.275"),
    "o3": _price("2.00", "8.00", "0.50"),
    # Anthropic
    "claude-haiku-4-5": _price("1.00", "5.00", "0.10"),
    "claude-sonnet-4-5": _price("3.00", "15.00", "0.30"),
    "claude-opus-4": _price("15.00", "75.00", "1.50"),
    "claude-3-5-haiku": _price("0.80", "4.00", "0.08"),
    # Google
    "gemini-2.0-flash-lite": _price("0.075", "0.30"),
    "gemini-2.0-flash": _price("0.10", "0.40", "0.025"),
    "gemini-2.5-flash": _price("0.30", "2.50", "0.075"),
    "gemini-2.5-pro": _price("1.25", "10.00", "0.31"),
    # xAI
    "grok-2": _price("2.00", "10.00"),
    "grok-3-mini": _price("0.30", "0.50"),
    "grok-3": _price("3.00", "15.00"),
    # Groq
    "llama-3.3-70b-versatile": _price("0.59", "0.79"),
    "llama-3.1-8b-instant": _price("0.05", "0.08"),
    # DeepSeek
    "deepseek-chat": _price("0.27", "1.10", "0.07"),
    "deepseek-reasoner": _price("0.55", "2.19", "0.14"),
    # Mistral
    "mistral-small": _price("0.10", "0.30"),
    "mistral-large": _price("2.00", "6.00"),
    # Cohere
    "command-r-plus": _price("2.50", "10.00"),
    "command-r": _price("0.15", "0.60"),
    # Together / Fireworks (representative open-weight hosting)
    "meta-llama/Llama-3.3-70B-Instruct-Turbo": _price("0.88", "0.88"),
    "accounts/fireworks/models/llama-v3p3-70b-instruct": _price("0.90", "0.90"),
    # Perplexity
    "sonar-pro": _price("3.00", "15.00"),
    "sonar": _price("1.00", "1.00"),
    # Local models cost nothing to call.
    "llama3.2": _price("0", "0"),
    "llama3.1": _price("0", "0"),
    "qwen2.5-coder": _price("0", "0"),
}


def price_for(model: str, overrides: Mapping[str, ModelPrice] | None = None) -> ModelPrice | None:
    """Return the price for ``model``, or ``None`` when it is unknown.

    Matching is by longest prefix, so a dated or suffixed model name resolves to
    its family without needing its own entry.

    Args:
        model: Model identifier as reported by the provider.
        overrides: User-supplied prices, which take precedence over the table.

    Returns:
        The matching price, or ``None`` — never a guess.

    Example:
        >>> price_for("gpt-4o-mini-2024-07-18") is not None
        True
        >>> price_for("some-model-nobody-has-heard-of") is None
        True
    """
    if not model:
        return None
    name = model.strip()

    tables: tuple[Mapping[str, ModelPrice], ...] = (
        (overrides or {}),
        MODEL_PRICES,
    )
    for table in tables:
        if name in table:
            return table[name]
        # Longest prefix wins, so `gpt-4o` never shadows `gpt-4o-mini`.
        matches = [key for key in table if name.startswith(key)]
        if matches:
            return table[max(matches, key=len)]

    # Provider-prefixed identifiers such as `anthropic/claude-sonnet-4.5`.
    if "/" in name:
        return price_for(name.split("/", 1)[1], overrides)
    return None


def estimate_cost(
    model: str,
    usage: TokenUsage,
    overrides: Mapping[str, ModelPrice] | None = None,
) -> Decimal | None:
    """Estimate what a completion cost.

    Args:
        model: Model identifier as reported by the provider.
        usage: Token counts from the completion.
        overrides: User-supplied prices from configuration.

    Returns:
        Estimated cost in USD, or ``None`` when the model is unpriced. Callers
        must render ``None`` as "unknown" rather than as zero.

    Example:
        >>> from vibewithai.models import TokenUsage
        >>> cost = estimate_cost("gpt-4o-mini", TokenUsage(1_000_000, 0))
        >>> cost == Decimal("0.15")
        True
    """
    price = price_for(model, overrides)
    if price is None:
        return None
    if usage.total_tokens == 0:
        return Decimal(0)
    return price.cost(usage)
