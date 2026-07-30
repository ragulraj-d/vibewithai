"""Shared HTTP transport for every provider.

Two responsibilities, both of which would otherwise be duplicated eighteen times:

**Connection reuse.** Clients are pooled per ``(base_url, timeout)`` and shared
across provider instances. Creating an :class:`httpx.Client` per request throws
away the TCP and TLS handshake every time — on a run that makes dozens of calls
that is seconds of pure latency. The pool is process-wide, lock-guarded, and
closed on interpreter exit.

**Error translation.** Nothing above this module should ever see an ``httpx``
exception or a raw status code. Every failure becomes a typed
:class:`~vibewithai.exceptions.ProviderError` subclass, which is what lets the
retry layer distinguish "wait and try again" from "this will never work", and
lets the fallback manager decide whether switching providers would help.
"""

from __future__ import annotations

import atexit
import threading
from typing import TYPE_CHECKING, Any, Final

import httpx

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import (
    InvalidCredentialsError,
    InvalidResponseError,
    NetworkError,
    ProviderError,
    RateLimitError,
    TimeoutError,  # noqa: A004 - vibewithai's TimeoutError, not the builtin
)

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["close_all_clients", "get_client", "raise_for_status", "request_json"]

_log = get_logger(__name__)

_clients: dict[tuple[str, float], httpx.Client] = {}
_lock = threading.Lock()

#: Connection pool sizing. Generous enough for parallel file analysis, bounded
#: so a large repository cannot exhaust file descriptors.
_LIMITS: Final = httpx.Limits(max_connections=20, max_keepalive_connections=10)

#: Statuses that mean "the credential is wrong", never worth retrying.
_AUTH_STATUSES: Final[frozenset[int]] = frozenset({401, 403})

_HTTP_TOO_MANY_REQUESTS: Final = 429
_HTTP_SERVER_ERROR: Final = 500


def get_client(base_url: str, timeout: float = 60.0) -> httpx.Client:
    """Return a pooled HTTP client for ``base_url``.

    Clients are cached and reused, so repeated calls to the same provider share
    connections. ``gzip``/``deflate`` are advertised, which materially reduces
    transfer size on the large JSON payloads these APIs return.

    Args:
        base_url: API root the client is bound to.
        timeout: Total request timeout in seconds.

    Returns:
        A shared :class:`httpx.Client`. Do not close it — use
        :func:`close_all_clients` at shutdown.
    """
    key = (base_url, timeout)
    with _lock:
        client = _clients.get(key)
        if client is not None and not client.is_closed:
            return client
        client = httpx.Client(
            base_url=base_url,
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            limits=_LIMITS,
            follow_redirects=True,
            headers={
                "accept": "application/json",
                "accept-encoding": "gzip, deflate",
                "user-agent": _user_agent(),
            },
        )
        _clients[key] = client
        return client


def _user_agent() -> str:
    """Return the User-Agent header value, identifying the library and version."""
    from vibewithai.__about__ import __version__

    return f"vibewithai/{__version__}"


def close_all_clients() -> None:
    """Close every pooled client and empty the pool.

    Registered with :mod:`atexit`, and safe to call directly from tests or from
    a long-running host that wants to release sockets.
    """
    with _lock:
        for client in _clients.values():
            try:
                client.close()
            except Exception as exc:
                _log.debug("error closing http client", extra={"error": str(exc)})
        _clients.clear()


atexit.register(close_all_clients)


def raise_for_status(response: httpx.Response, provider: str) -> None:
    """Translate an unsuccessful HTTP response into a typed error.

    Args:
        response: The response to inspect.
        provider: Provider name, attached to the raised error.

    Raises:
        InvalidCredentialsError: On 401 or 403 — never retried, because a
            rejected key cannot start working on its own.
        RateLimitError: On 429, carrying ``Retry-After`` when the server sent it.
        ProviderError: On any other 4xx/5xx, with ``status_code`` in ``context``
            so the retry layer can decide whether it is transient.
    """
    if response.is_success:
        return

    status = response.status_code
    detail = _extract_error_message(response)

    if status in _AUTH_STATUSES:
        raise InvalidCredentialsError(provider, status_code=status)

    if status == _HTTP_TOO_MANY_REQUESTS:
        raise RateLimitError(provider, retry_after=_retry_after(response))

    remediation = (
        "The provider is having trouble; retrying or switching providers usually helps."
        if status >= _HTTP_SERVER_ERROR
        else "Check the model name and request options, then try again."
    )
    raise ProviderError(
        f"Provider {provider!r} returned HTTP {status}: {detail}",
        provider=provider,
        remediation=remediation,
        context={"status_code": status},
    )


def _retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header, tolerating a missing or malformed value."""
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        # The HTTP-date form is rare here and not worth a dependency to parse;
        # falling back to computed backoff is correct behaviour, not a failure.
        return None


def _extract_error_message(response: httpx.Response) -> str:
    """Pull a human-readable message out of an error body.

    Providers disagree on error shape (``{"error": {"message": …}}``,
    ``{"error": "…"}``, ``{"message": …}``, ``{"detail": …}``), so each is tried
    before falling back to truncated raw text.

    Args:
        response: The error response.

    Returns:
        A short description, never longer than 300 characters.
    """
    try:
        payload = response.json()
    except (ValueError, UnicodeDecodeError):
        return response.text[:300].strip() or response.reason_phrase

    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("code")
            if message:
                return str(message)[:300]
        if isinstance(error, str):
            return error[:300]
        for key in ("message", "detail", "detailed_error"):
            value = payload.get(key)
            if isinstance(value, str):
                return value[:300]
    return str(payload)[:300]


def request_json(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    provider: str,
    json_body: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Perform a request and return the decoded JSON body.

    This is the single funnel through which every provider talks to the network,
    so error translation is guaranteed to be consistent.

    Args:
        client: Pooled client from :func:`get_client`.
        method: HTTP method.
        url: Path relative to the client's ``base_url``, or an absolute URL.
        provider: Provider name, used in error messages.
        json_body: Request body, serialised as JSON.
        headers: Extra headers, typically authentication.
        params: Query-string parameters.
        timeout: Per-request override of the client timeout.

    Returns:
        The decoded JSON object.

    Raises:
        TimeoutError: If the request exceeded its deadline.
        NetworkError: On connection, DNS, TLS or protocol failures.
        InvalidCredentialsError: On 401 or 403.
        RateLimitError: On 429.
        ProviderError: On other error statuses.
        InvalidResponseError: If the body is not a JSON object.
    """
    try:
        response = client.request(
            method,
            url,
            json=json_body,
            headers=dict(headers or {}),
            params=dict(params or {}),
            timeout=timeout,
        )
    except httpx.TimeoutException as exc:
        raise TimeoutError(provider, timeout or client.timeout.read or 60.0) from exc
    except httpx.TransportError as exc:
        # Covers connection refused, DNS failure, TLS errors and protocol faults.
        raise NetworkError(
            f"Could not reach provider {provider!r}: {exc}.",
            provider=provider,
            remediation="Check your network connection, proxy settings and the base URL.",
            cause=exc,
        ) from exc

    raise_for_status(response, provider)

    try:
        payload = response.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidResponseError(
            f"Provider {provider!r} returned a body that is not valid JSON.",
            provider=provider,
            context={"status_code": response.status_code},
            cause=exc,
        ) from exc

    if not isinstance(payload, dict):
        raise InvalidResponseError(
            f"Provider {provider!r} returned {type(payload).__name__}, expected a JSON object.",
            provider=provider,
        )
    return payload
