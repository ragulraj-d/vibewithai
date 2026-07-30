"""Retry policy with exponential backoff and full jitter.

Used for provider calls and credential verification. Two properties matter:

* **Only transient failures are retried.** Retrying a ``401 Unauthorized`` cannot
  succeed and merely delays a clear error; only timeouts, connection resets and
  ``429``/``5xx`` responses are eligible.
* **Jitter is mandatory.** Without it, N concurrent workers that hit the same
  rate limit retry in lockstep and re-trigger it. Full jitter (sampling uniformly
  from ``[0, delay]``) is the AWS-recommended default and measurably outperforms
  fixed or "equal jitter" backoff under contention.

A provider-supplied ``Retry-After`` header always wins over the computed delay:
the server knows its own recovery window better than we do.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Final, TypeVar

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import (
    NetworkError,
    ProviderError,
    RateLimitError,
    TimeoutError,  # noqa: A004 - vibewithai's TimeoutError, not the builtin
)

__all__ = ["RetryPolicy", "is_retryable", "retry_call"]

_log = get_logger(__name__)

T = TypeVar("T")

#: Exception types that always represent a transient condition.
_RETRYABLE_TYPES: Final[tuple[type[Exception], ...]] = (
    NetworkError,
    RateLimitError,
    TimeoutError,
)

#: HTTP statuses worth retrying: rate limiting, request timeout, and 5xx.
RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Parameters governing retry behaviour.

    Args:
        attempts: Total attempts including the first. ``1`` disables retrying.
        base_delay: Delay before the first retry, in seconds.
        max_delay: Ceiling for any single delay, in seconds.
        multiplier: Exponential growth factor between attempts.
        jitter: Whether to apply full jitter. Disable only in tests that assert
            on exact timing.
        respect_retry_after: Whether a provider-supplied ``Retry-After`` value
            overrides the computed delay.

    Raises:
        ValueError: If any bound is invalid.
    """

    attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 30.0
    multiplier: float = 2.0
    jitter: bool = True
    respect_retry_after: bool = True

    def __post_init__(self) -> None:
        """Validate the retry bounds."""
        if self.attempts < 1:
            msg = "attempts must be at least 1."
            raise ValueError(msg)
        if self.base_delay < 0:
            msg = "base_delay must not be negative."
            raise ValueError(msg)
        if self.max_delay < self.base_delay:
            msg = "max_delay must be greater than or equal to base_delay."
            raise ValueError(msg)
        if self.multiplier < 1.0:
            msg = "multiplier must be at least 1.0."
            raise ValueError(msg)

    def delay_for(self, attempt: int, *, retry_after: float | None = None) -> float:
        """Return the delay to wait before ``attempt``.

        Args:
            attempt: 1-based index of the retry about to be made, so the first
                retry is ``1``.
            retry_after: Server-supplied hint in seconds, if any.

        Returns:
            Seconds to sleep, never exceeding :attr:`max_delay`.
        """
        if retry_after is not None and self.respect_retry_after:
            return min(max(0.0, retry_after), self.max_delay)
        raw = self.base_delay * (self.multiplier ** max(0, attempt - 1))
        capped = min(raw, self.max_delay)
        if not self.jitter:
            return capped
        return random.uniform(0.0, capped)  # noqa: S311 - jitter, not cryptography

    def delays(self) -> Iterator[float]:
        """Yield the delay for each retry in order, for inspection and testing."""
        for attempt in range(1, self.attempts):
            yield self.delay_for(attempt)

    @classmethod
    def disabled(cls) -> RetryPolicy:
        """Return a policy that makes exactly one attempt."""
        return cls(attempts=1)


def is_retryable(error: BaseException) -> bool:
    """Return whether ``error`` represents a transient condition worth retrying.

    Args:
        error: The exception raised by the attempt.

    Returns:
        ``True`` for network errors, timeouts, rate limits, and provider errors
        carrying a retryable HTTP status.

    Example:
        >>> is_retryable(RateLimitError("openai"))
        True
        >>> from vibewithai.exceptions import InvalidCredentialsError
        >>> is_retryable(InvalidCredentialsError("openai"))
        False
    """
    if isinstance(error, _RETRYABLE_TYPES):
        return True
    if isinstance(error, ProviderError):
        status = error.context.get("status_code")
        return isinstance(status, int) and status in RETRYABLE_STATUS_CODES
    return False


def _retry_after_from(error: BaseException) -> float | None:
    """Extract a ``Retry-After`` hint from an exception, if it carries one."""
    if isinstance(error, RateLimitError):
        return error.retry_after
    if isinstance(error, ProviderError):
        value = error.context.get("retry_after")
        if isinstance(value, (int, float)):
            return float(value)
    return None


def retry_call(
    operation: Callable[[], T],
    *,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], None] = time.sleep,
    label: str = "operation",
) -> T:
    """Invoke ``operation``, retrying transient failures per ``policy``.

    Args:
        operation: Zero-argument callable to invoke. Use
            :func:`functools.partial` to bind arguments.
        policy: Retry parameters. Defaults to :class:`RetryPolicy`.
        sleep: Sleep function, injected so tests run instantly.
        label: Human-readable operation name for log messages.

    Returns:
        The value returned by ``operation``.

    Raises:
        Exception: The final exception, re-raised unchanged once attempts are
            exhausted or when the failure is not retryable. Non-transient errors
            propagate immediately without any delay.

    Example:
        >>> calls = []
        >>> def flaky() -> str:
        ...     calls.append(1)
        ...     if len(calls) < 2:
        ...         raise NetworkError("boom", provider="test")
        ...     return "ok"
        >>> retry_call(flaky, policy=RetryPolicy(attempts=3, base_delay=0), sleep=lambda _: None)
        'ok'
    """
    active = policy or RetryPolicy()
    last_error: BaseException | None = None

    for attempt in range(1, active.attempts + 1):
        try:
            return operation()
        except Exception as exc:
            last_error = exc
            if not is_retryable(exc) or attempt == active.attempts:
                raise
            delay = active.delay_for(attempt, retry_after=_retry_after_from(exc))
            _log.warning(
                "retrying after transient failure",
                extra={
                    "operation": label,
                    "attempt": attempt,
                    "of": active.attempts,
                    "delay": round(delay, 3),
                    "error": type(exc).__name__,
                },
            )
            from vibewithai.events import EventKind, get_event_bus

            get_event_bus().emit(
                EventKind.RETRY,
                label,
                attempt=attempt,
                of=active.attempts,
                delay=round(delay, 3),
                error=type(exc).__name__,
            )
            sleep(delay)

    raise (
        last_error if last_error is not None else RuntimeError("retry_call exhausted")
    )  # pragma: no cover
