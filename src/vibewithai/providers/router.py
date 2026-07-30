"""Chooses which provider to call, and stops calling ones that are failing.

Two responsibilities the authentication manager should not carry:

**Circuit breaking.** A provider that has just rejected five calls will almost
certainly reject the sixth. Continuing to try it spends the user's latency
budget to learn nothing. The breaker opens after repeated failures, skips that
provider for a cooldown, then lets a single probe through to find out whether it
has recovered — so an outage degrades to a brief detour rather than a
session-long outage.

This replaces a cruder rule where a rate-limited provider was dead for the rest
of the process. Rate limits expire; treating them as permanent meant a
long-running session never recovered its preferred provider.

**Policy.** "Which provider" has more than one right answer. A CI job wants the
cheapest that works; an interactive session wants the fastest; an air-gapped
run wants the local one and nothing else. The policy orders candidates; the
breaker removes the ones that are broken.

Both are advisory. Neither can invent a provider that was never authenticated,
and neither overrides an explicit ``provider=`` argument.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from vibewithai.core.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["CircuitBreaker", "CircuitState", "ProviderPolicy", "ProviderRouter"]

_log = get_logger(__name__)

#: Consecutive failures before a provider is taken out of rotation.
DEFAULT_FAILURE_THRESHOLD: Final = 3

#: Seconds a provider stays out before a probe is allowed through.
DEFAULT_COOLDOWN: Final = 60.0

#: Recent call latencies retained per provider, for the FASTEST policy. Enough
#: to smooth a single slow call without remembering yesterday's outage.
_LATENCY_WINDOW: Final = 20


class CircuitState(StrEnum):
    """Whether a provider is being called.

    Attributes:
        CLOSED: Healthy. Calls pass through.
        OPEN: Failing. Calls are skipped until the cooldown elapses.
        HALF_OPEN: Cooldown elapsed. One probe is allowed; success closes the
            circuit, failure re-opens it for another cooldown.
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ProviderPolicy(StrEnum):
    """How to order providers when several could serve a request.

    Attributes:
        AUTO: The catalogue's own priority, which reflects general suitability
            for code reasoning. The default, and the right answer when the
            developer has no opinion.
        FASTEST: Lowest observed latency first. For interactive use, where
            waiting is the cost that is felt.
        CHEAPEST: Lowest estimated price first. For bulk and CI runs, where
            spend is the cost that is felt. Unpriced providers sort last,
            because an unknown price is not a low one.
        BEST_QUALITY: Strongest models first, cost disregarded.
        LOCAL_ONLY: Only providers that run on this machine. For air-gapped or
            confidentiality-constrained work.
    """

    AUTO = "auto"
    FASTEST = "fastest"
    CHEAPEST = "cheapest"
    BEST_QUALITY = "best_quality"
    LOCAL_ONLY = "local_only"


@dataclass(slots=True)
class CircuitBreaker:
    """Tracks one provider's health and decides whether to call it.

    Args:
        name: Provider identifier.
        failure_threshold: Consecutive failures before opening.
        cooldown: Seconds to stay open before allowing a probe.
    """

    name: str
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD
    cooldown: float = DEFAULT_COOLDOWN

    failures: int = 0
    successes: int = 0
    opened_at: float | None = None
    last_error: str | None = None
    _latencies: deque[float] = field(default_factory=lambda: deque(maxlen=_LATENCY_WINDOW))

    @property
    def state(self) -> CircuitState:
        """Current state, accounting for an elapsed cooldown."""
        if self.opened_at is None:
            return CircuitState.CLOSED
        if time.monotonic() - self.opened_at >= self.cooldown:
            return CircuitState.HALF_OPEN
        return CircuitState.OPEN

    @property
    def available(self) -> bool:
        """Whether a call should be attempted.

        True when closed, and when half-open so a single probe can discover
        that the provider has recovered.
        """
        return self.state is not CircuitState.OPEN

    @property
    def mean_latency(self) -> float | None:
        """Mean of recent successful call latencies, or ``None`` if unmeasured."""
        return sum(self._latencies) / len(self._latencies) if self._latencies else None

    @property
    def retry_in(self) -> float:
        """Seconds until a probe is allowed. Zero when already available."""
        if self.opened_at is None:
            return 0.0
        return max(0.0, self.cooldown - (time.monotonic() - self.opened_at))

    def record_success(self, latency: float | None = None) -> None:
        """Note a successful call, closing the circuit.

        Args:
            latency: Seconds the call took, used by the FASTEST policy.
        """
        was_open = self.opened_at is not None
        self.failures = 0
        self.successes += 1
        self.opened_at = None
        self.last_error = None
        if latency is not None:
            self._latencies.append(latency)
        if was_open:
            _log.info("provider recovered", extra={"provider": self.name})

    def record_failure(self, error: str = "") -> bool:
        """Note a failed call, opening the circuit if the threshold is reached.

        A failure while half-open re-opens immediately: the probe was the test,
        and it failed.

        Args:
            error: Short description, kept for diagnostics.

        Returns:
            Whether the circuit is now open.
        """
        self.last_error = error or self.last_error
        if self.state is CircuitState.HALF_OPEN:
            self.opened_at = time.monotonic()
            _log.warning(
                "provider still failing after cooldown",
                extra={"provider": self.name, "error": error},
            )
            return True

        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.opened_at = time.monotonic()
            _log.warning(
                "provider taken out of rotation",
                extra={
                    "provider": self.name,
                    "failures": self.failures,
                    "cooldown": self.cooldown,
                    "error": error,
                },
            )
            return True
        return False

    def reset(self) -> None:
        """Return to a healthy state, discarding history."""
        self.failures = 0
        self.opened_at = None
        self.last_error = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable snapshot for diagnostics."""
        return {
            "provider": self.name,
            "state": self.state.value,
            "failures": self.failures,
            "successes": self.successes,
            "mean_latency": round(self.mean_latency, 4) if self.mean_latency else None,
            "retry_in": round(self.retry_in, 1),
            "last_error": self.last_error,
        }


class ProviderRouter:
    """Orders candidate providers and tracks their health.

    Thread-safe: analysis and provider calls can run concurrently.

    Args:
        policy: How to order candidates.
        failure_threshold: Consecutive failures before a provider is skipped.
        cooldown: Seconds a skipped provider stays out.

    Example:
        >>> router = ProviderRouter(policy=ProviderPolicy.CHEAPEST)
        >>> router.order(["openai", "ollama"])
        ['ollama', 'openai']
    """

    __slots__ = ("_breakers", "_cooldown", "_lock", "_policy", "_threshold")

    def __init__(
        self,
        *,
        policy: ProviderPolicy = ProviderPolicy.AUTO,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown: float = DEFAULT_COOLDOWN,
    ) -> None:
        self._policy = policy
        self._threshold = failure_threshold
        self._cooldown = cooldown
        self._lock = threading.RLock()
        self._breakers: dict[str, CircuitBreaker] = {}

    @property
    def policy(self) -> ProviderPolicy:
        """The active ordering policy."""
        return self._policy

    def breaker(self, name: str) -> CircuitBreaker:
        """Return the breaker for ``name``, creating it on first use."""
        with self._lock:
            breaker = self._breakers.get(name)
            if breaker is None:
                breaker = CircuitBreaker(
                    name=name, failure_threshold=self._threshold, cooldown=self._cooldown
                )
                self._breakers[name] = breaker
            return breaker

    def available(self, candidates: Sequence[str]) -> list[str]:
        """Filter out providers whose circuit is open.

        Args:
            candidates: Provider names to consider.

        Returns:
            Those worth calling. If every one is open, the full list is returned
            rather than an empty one: a degraded attempt beats refusing to try.
        """
        with self._lock:
            usable = [name for name in candidates if self.breaker(name).available]
        return usable or list(candidates)

    def order(self, candidates: Sequence[str]) -> list[str]:
        """Return ``candidates`` ordered by the active policy, unhealthy last.

        Args:
            candidates: Provider names to order.

        Returns:
            The ordered names. Providers whose circuit is open are moved to the
            end rather than removed, so they remain reachable as a last resort.
        """
        healthy = set(self.available(candidates))
        ranked = sorted(candidates, key=self._sort_key)
        return [n for n in ranked if n in healthy] + [n for n in ranked if n not in healthy]

    def _sort_key(self, name: str) -> tuple[float, str]:
        """Return the policy's ranking key for one provider."""
        from vibewithai.providers.specs import spec_for

        spec = spec_for(name)
        if spec is None:
            return (float("inf"), name)

        if self._policy is ProviderPolicy.FASTEST:
            latency = self.breaker(name).mean_latency
            # Unmeasured providers sort just behind measured ones rather than
            # last, so a fresh process still tries a sensible provider first.
            return (latency if latency is not None else 1.0, name)

        if self._policy is ProviderPolicy.CHEAPEST:
            return (self._price_of(spec.default_model), name)

        if self._policy is ProviderPolicy.LOCAL_ONLY:
            return (0.0 if spec.local else float("inf"), name)

        # AUTO and BEST_QUALITY both follow the catalogue's priority, which
        # already encodes suitability for code reasoning.
        return (float(spec.priority), name)

    @staticmethod
    def _price_of(model: str) -> float:
        """Return a comparable price for ``model``.

        Unknown models sort last: an unknown price is not a low one, and
        guessing would send a bulk job to whichever provider we happened not to
        have data for.
        """
        from vibewithai.providers.pricing import price_for

        price = price_for(model)
        if price is None:
            return float("inf")
        # Weighted towards output tokens, which dominate generation cost.
        return float(price.prompt) + float(price.completion) * 3

    def record_success(self, name: str, latency: float | None = None) -> None:
        """Note a successful call against ``name``."""
        self.breaker(name).record_success(latency)

    def record_failure(self, name: str, error: str = "") -> bool:
        """Note a failed call against ``name``.

        Returns:
            Whether the provider is now out of rotation.
        """
        return self.breaker(name).record_failure(error)

    def reset(self, name: str | None = None) -> None:
        """Return providers to a healthy state.

        Args:
            name: One provider, or ``None`` for all of them.
        """
        with self._lock:
            targets = (
                [self._breakers[name]] if name in self._breakers else list(self._breakers.values())
            )
            if name is not None and name not in self._breakers:
                targets = []
            for breaker in targets:
                breaker.reset()

    def status(self) -> list[dict[str, Any]]:
        """Return a snapshot of every tracked provider, for ``doctor``."""
        with self._lock:
            return [b.to_dict() for b in sorted(self._breakers.values(), key=lambda b: b.name)]

    def __repr__(self) -> str:
        """Return a debug representation."""
        with self._lock:
            open_count = sum(1 for b in self._breakers.values() if not b.available)
        return f"ProviderRouter(policy={self._policy.value}, open={open_count})"
