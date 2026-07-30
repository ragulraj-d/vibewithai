"""Universal authentication: detect, verify, select and fall back.

The promise this module implements is that a developer writes::

    vibewithai.login("sk-proj-…", "AIza…", "xai-…", "sk-ant-…")

and never names a provider, never picks a model, and never handles a provider
outage. Concretely, for each supplied credential the manager:

1. **Detects** the likely provider from the key shape
   (:func:`~vibewithai.providers.registry.detect_providers`).
2. **Verifies** it with a cheap authenticated request — a real network call,
   because prefixes are a heuristic and only the provider can confirm a key.
3. **Selects** the first credential that verifies as active, keeping the rest as
   ranked fallbacks.

At runtime, :meth:`AuthManager.execute` transparently switches to the next
verified provider when the active one is rate limited, over quota, timing out or
returning 5xx — the conditions where retrying the *same* provider is futile but
another would succeed. Credential errors never trigger a switch, because a bad
key is a configuration problem the user must see.

With no arguments, :func:`login` resolves credentials from the environment and
the stored credential file, then falls back to a locally running Ollama, so an
offline developer still gets a working SDK.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from vibewithai.core.logging import get_logger, log_context
from vibewithai.exceptions import (
    InvalidCredentialsError,
    MissingCredentialsError,
    ProviderError,
    RateLimitError,
    TimeoutError,  # noqa: A004 - public domain-specific error intentionally mirrors the builtin.
    ValidationError,
    VibeError,
)
from vibewithai.providers.base import AuthStyle, Provider
from vibewithai.providers.registry import (
    available_providers,
    create_provider,
    probe_order,
    spec,
)
from vibewithai.providers.router import ProviderRouter
from vibewithai.providers.specs import specs_by_priority

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from vibewithai.config import Config, Secret

__all__ = ["AuthManager", "AuthResult", "ProviderStatus", "get_auth_manager", "login", "logout"]

_log = get_logger(__name__)

T = TypeVar("T")

#: Failures that mean "this provider cannot serve the request right now, but
#: another one could". Credential and validation errors are deliberately absent:
#: switching providers would hide a configuration mistake the user must fix.
_FALLBACK_TRIGGERS: tuple[type[Exception], ...] = (RateLimitError, TimeoutError)


@dataclass(frozen=True, slots=True)
class ProviderStatus:
    """Outcome of verifying one credential against one provider.

    Args:
        provider: Provider identifier.
        label: Human-readable provider name.
        verified: Whether the credential was accepted.
        detected_from: How the provider was chosen — ``"key_pattern"``,
            ``"probe"``, ``"environment"``, ``"stored"`` or ``"local"``.
        key_hint: Non-reversible fragment of the key, safe to display.
        error: Short reason the credential failed, when it did.
        latency: Seconds the verification call took.
    """

    provider: str
    label: str
    verified: bool
    detected_from: str = "key_pattern"
    key_hint: str = ""
    error: str | None = None
    latency: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping. Contains no credential material."""
        return {
            "provider": self.provider,
            "label": self.label,
            "verified": self.verified,
            "detected_from": self.detected_from,
            "key_hint": self.key_hint,
            "error": self.error,
            "latency": round(self.latency, 3),
        }


@dataclass(slots=True)
class AuthResult:
    """Outcome of a :func:`login` call.

    Args:
        active: Name of the provider now in use, or ``None`` if none verified.
        model: Model the active provider will use.
        verified: Every provider that authenticated successfully, best first.
        attempted: Every verification attempt, including failures.
        offline: Whether the session fell back to local-only operation.
    """

    active: str | None = None
    model: str | None = None
    verified: list[str] = field(default_factory=list)
    attempted: list[ProviderStatus] = field(default_factory=list)
    offline: bool = False

    @property
    def ok(self) -> bool:
        """Whether at least one provider is usable."""
        return self.active is not None

    def __bool__(self) -> bool:
        """Return :attr:`ok`, so ``if vibewithai.login(...):`` reads naturally."""
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping, free of credential material."""
        return {
            "active": self.active,
            "model": self.model,
            "verified": list(self.verified),
            "attempted": [status.to_dict() for status in self.attempted],
            "offline": self.offline,
        }

    def __str__(self) -> str:
        """Render a one-line human-readable summary."""
        if not self.ok:
            return "not connected — no provider could be verified"
        extra = f" (+{len(self.verified) - 1} fallback)" if len(self.verified) > 1 else ""
        return f"connected to {self.active} using {self.model}{extra}"


class AuthManager:
    """Owns credential verification, provider selection and runtime fallback.

    One instance is normally shared per process via :func:`get_auth_manager`,
    but the class takes all its collaborators as arguments, so tests and
    multi-tenant hosts can create isolated instances freely.

    Args:
        config: Configuration supplying auth policy and per-provider settings.
    """

    def __init__(self, config: Config | None = None) -> None:
        self._config = config
        self._lock = threading.RLock()
        self._providers: dict[str, Provider] = {}
        self._order: list[str] = []
        self._active: str | None = None
        self._router: ProviderRouter | None = None

    # -- properties --------------------------------------------------------- #

    @property
    def config(self) -> Config:
        """Return the active configuration, loading it on first access."""
        if self._config is None:
            from vibewithai.config import get_active_config

            self._config = get_active_config()
        return self._config

    @property
    def router(self) -> ProviderRouter:
        """The provider router, built from configuration on first access."""
        if self._router is None:
            self._router = ProviderRouter(
                policy=self.config.auth.provider_policy,
                failure_threshold=self.config.auth.failure_threshold,
                cooldown=self.config.auth.cooldown,
            )
        return self._router

    @property
    def active(self) -> str | None:
        """Name of the provider currently in use."""
        return self._active

    @property
    def verified(self) -> list[str]:
        """Names of every verified provider, most preferred first."""
        return list(self._order)

    @property
    def is_authenticated(self) -> bool:
        """Whether at least one provider is ready to serve requests."""
        return self._active is not None

    def provider(self, name: str | None = None) -> Provider:
        """Return a verified provider instance.

        Args:
            name: Provider to return. Defaults to the active one.

        Returns:
            The provider.

        Raises:
            MissingCredentialsError: If nothing has been authenticated.
            ProviderNotFoundError: If ``name`` was never verified.
        """
        with self._lock:
            key = name or self._active
            if key is None:
                raise MissingCredentialsError("any")
            instance = self._providers.get(key)
            if instance is None:
                from vibewithai.exceptions import ProviderNotFoundError

                raise ProviderNotFoundError(key, available=self.verified)
            return instance

    # -- login -------------------------------------------------------------- #

    def login(self, *api_keys: str, provider: str | None = None) -> AuthResult:
        """Detect, verify and activate providers for the supplied keys.

        Args:
            *api_keys: Credentials in any order. The provider is inferred.
            provider: Force every key to be tried against this provider only.
                Rarely needed — supplied for gateways that proxy another vendor.

        Returns:
            An :class:`AuthResult` describing what connected and what did not.

        Raises:
            ValidationError: If ``provider`` names an unregistered provider.
        """
        if provider is not None and provider.strip().lower() not in available_providers():
            raise ValidationError(
                "provider",
                f"unknown provider; expected one of: {', '.join(available_providers())}",
                value=provider,
            )

        result = AuthResult()
        candidates = self._collect_credentials(api_keys)

        for secret, source in candidates:
            if not self.config.auth.verify_on_login:
                # Trust the key shape without a network call: required for
                # air-gapped and offline-first workflows.
                name = provider or _best_guess(secret.reveal())
                if name is None:
                    continue
                self._activate(name, secret, result, source, verified=False)
                continue

            status, failures = self._verify_credential(secret, forced=provider)
            # Every attempt is recorded, not just the winner, so `vibewithai
            # login` can show the user exactly what was tried and why each
            # provider declined.
            result.attempted.extend(failures)
            result.attempted.append(status)
            if status.verified:
                self._activate(status.provider, secret, result, source)

        if not result.verified and self.config.auth.allow_local:
            self._try_local(result)

        with self._lock:
            result.active = self._active
            result.verified = list(self._order)
            if self._active is not None:
                result.model = getattr(self._providers[self._active], "model", None)

        result.offline = not result.ok
        _log_login_outcome(result)
        return result

    def _collect_credentials(self, api_keys: Sequence[str]) -> list[tuple[Secret, str]]:
        """Gather credentials from the arguments, environment and stored file.

        Explicit arguments win. When none are given, every configured provider's
        stored or environment credential is collected in priority order, which
        is what makes a bare ``login()`` work.

        Args:
            api_keys: Keys passed to :meth:`login`.

        Returns:
            ``(secret, source)`` pairs, most preferred first.
        """
        from vibewithai.config import CredentialStore, Secret
        from vibewithai.config.secrets import validate_api_key

        if api_keys:
            collected: list[tuple[Secret, str]] = []
            for raw in api_keys:
                if not isinstance(raw, str) or not raw.strip():
                    _log.warning("ignoring an empty credential argument")
                    continue
                try:
                    collected.append((Secret(validate_api_key(raw)), "argument"))
                except ValidationError as exc:
                    _log.warning("ignoring a malformed credential", extra={"reason": exc.reason})
            return collected

        store = CredentialStore()
        found: list[tuple[Secret, str]] = []
        for provider_spec in specs_by_priority(self.config.auth.preferred_order):
            if provider_spec.local or provider_spec.requires is not None:
                continue
            secret = store.get(provider_spec.name)
            if secret is not None:
                found.append((secret, "stored"))
        return found

    def _verify_credential(
        self, secret: Secret, *, forced: str | None = None
    ) -> tuple[ProviderStatus, list[ProviderStatus]]:
        """Probe candidate providers until one accepts ``secret``.

        Args:
            secret: Credential to verify.
            forced: Restrict probing to this single provider.

        Returns:
            ``(outcome, earlier_failures)``. ``outcome`` is the successful
            attempt, or the first failure when none succeeded. ``earlier_failures``
            holds the providers tried before it, so the caller can explain what
            happened rather than only reporting the end state.
        """
        import time

        plaintext = secret.reveal()
        if forced is not None:
            candidates = [forced.strip().lower()]
        else:
            candidates = probe_order(plaintext, self.config.auth.preferred_order)
            if not self.config.auth.probe_unknown_keys:
                from vibewithai.providers.registry import detect_providers

                candidates = detect_providers(plaintext)

        limit = max(1, self.config.auth.max_fallbacks + 1) if forced is None else 1
        failures: list[ProviderStatus] = []

        for name in candidates[:limit]:
            provider_spec = spec(name)
            if provider_spec.requires is not None:
                continue
            started = time.perf_counter()
            try:
                instance = create_provider(name, config=self.config)
                instance.authenticate(secret)
            except InvalidCredentialsError:
                # Definitive: this key is not for this provider. Try the next.
                failures.append(
                    ProviderStatus(
                        provider=name,
                        label=provider_spec.label,
                        verified=False,
                        key_hint=secret.hint,
                        error="credential rejected",
                        latency=time.perf_counter() - started,
                    )
                )
                continue
            except VibeError as exc:
                # Transport or service failure: inconclusive, so keep probing but
                # remember the reason in case nothing works.
                failures.append(
                    ProviderStatus(
                        provider=name,
                        label=provider_spec.label,
                        verified=False,
                        key_hint=secret.hint,
                        error=exc.message,
                        latency=time.perf_counter() - started,
                    )
                )
                continue

            with self._lock:
                self._providers[name] = instance
            success = ProviderStatus(
                provider=name,
                label=provider_spec.label,
                verified=True,
                detected_from="key_pattern" if name == _best_guess(plaintext) else "probe",
                key_hint=secret.hint,
                latency=time.perf_counter() - started,
            )
            return success, failures

        if failures:
            return failures[0], failures[1:]
        return (
            ProviderStatus(
                provider="unknown",
                label="Unknown",
                verified=False,
                key_hint=secret.hint,
                error="no provider recognised this credential",
            ),
            [],
        )

    def _activate(
        self,
        name: str,
        secret: Secret,
        result: AuthResult,
        source: str,
        *,
        verified: bool = True,
    ) -> None:
        """Record a working provider and make it active if none is yet.

        Args:
            name: Provider identifier.
            secret: Credential that worked.
            result: Result being assembled.
            source: Where the credential came from.
            verified: Whether a live check confirmed it.
        """
        with self._lock:
            if name not in self._providers:
                instance = create_provider(name, config=self.config)
                if not verified:
                    # Attach without a network call; a bad key then surfaces on
                    # first real use rather than at login time.
                    instance.bind(secret)
                self._providers[name] = instance
            if name not in self._order:
                self._order.append(name)
            if self._active is None:
                self._active = name
        if name not in result.verified:
            result.verified.append(name)
        _log.info(
            "provider connected",
            extra={"provider": name, "source": source, "verified": verified},
        )

    def _try_local(self, result: AuthResult) -> None:
        """Attempt to use a locally running Ollama when no cloud key worked.

        Args:
            result: Result being assembled; a status is appended either way.
        """
        import time

        local_spec = spec("ollama")
        started = time.perf_counter()
        try:
            instance = create_provider("ollama", config=self.config)
            instance.authenticate(None)
        except VibeError as exc:
            result.attempted.append(
                ProviderStatus(
                    provider="ollama",
                    label=local_spec.label,
                    verified=False,
                    detected_from="local",
                    error=exc.message,
                    latency=time.perf_counter() - started,
                )
            )
            _log.debug("no local Ollama available", extra={"error": exc.code})
            return

        with self._lock:
            self._providers["ollama"] = instance
            if "ollama" not in self._order:
                self._order.append("ollama")
            if self._active is None:
                self._active = "ollama"
        result.verified.append("ollama")
        result.attempted.append(
            ProviderStatus(
                provider="ollama",
                label=local_spec.label,
                verified=True,
                detected_from="local",
                latency=time.perf_counter() - started,
            )
        )
        _log.info("using local Ollama; no cloud provider required")

    # -- runtime fallback ---------------------------------------------------- #

    def execute(self, operation: Callable[[Provider], T], *, label: str = "request") -> T:
        """Run ``operation`` against the active provider, falling back on failure.

        The fallback is transparent: the caller sees a successful result from a
        different provider rather than an error. Only conditions that another
        provider could plausibly survive trigger a switch — rate limits, quota
        exhaustion, timeouts and 5xx. A rejected credential is raised
        immediately, because silently switching would hide a real misconfiguration.

        Args:
            operation: Callable taking a provider and returning a result.
            label: Operation name, used in logs.

        Returns:
            Whatever ``operation`` returns.

        Raises:
            MissingCredentialsError: If no provider has been authenticated.
            ProviderError: If every eligible provider failed. The final error is
                raised, with the providers tried recorded in its context.
        """
        if not self.is_authenticated:
            raise MissingCredentialsError("any")

        order = self._fallback_order()
        last_error: VibeError | None = None
        tried: list[str] = []

        for name in order:
            provider = self._providers.get(name)
            if provider is None:  # pragma: no cover - defensive
                continue
            tried.append(name)
            started = time.perf_counter()
            with log_context(provider=name, operation=label):
                try:
                    value = operation(provider)
                except VibeError as exc:
                    last_error = exc
                    if not self._should_fall_back(exc):
                        raise
                    self._note_exhausted(name, exc)
                    continue
                else:
                    self.router.record_success(name, time.perf_counter() - started)
                    self._promote(name)
                    return value

        assert last_error is not None  # noqa: S101 - loop always sets it before exit
        last_error.context["providers_tried"] = tried
        _log.error(
            "all providers failed",
            extra={"operation": label, "tried": tried, "error": last_error.code},
        )
        raise last_error

    def _fallback_order(self) -> list[str]:
        """Return providers to try, honouring policy, health and the limit.

        The active provider leads unless its circuit is open — sending calls to
        a provider that has just failed repeatedly spends latency to learn
        nothing. Otherwise the configured policy decides.
        """
        with self._lock:
            if not self.config.auth.fallback:
                return [self._active] if self._active else []

            ordered = self.router.order(self._order)
            active = self._active
            if active is not None and self.router.breaker(active).available:
                ordered = [active] + [n for n in ordered if n != active]
            return ordered[: self.config.auth.max_fallbacks + 1]

    def _should_fall_back(self, error: VibeError) -> bool:
        """Return whether ``error`` warrants trying a different provider."""
        if isinstance(error, _FALLBACK_TRIGGERS):
            return True
        if isinstance(error, ProviderError):
            status = error.context.get("status_code")
            server_error = 500
            return isinstance(status, int) and status >= server_error
        return False

    def _note_exhausted(self, name: str, error: VibeError) -> None:
        """Record the failure and log which provider takes over.

        The circuit breaker decides how long ``name`` stays out. A rate limit is
        temporary, so treating it as permanent — as an earlier version did —
        meant a long session never recovered its preferred provider.
        """
        self.router.record_failure(name, error.code)
        with self._lock:
            remaining = [n for n in self._order if n != name and self.router.breaker(n).available]
        replacement = remaining[0] if remaining else None
        _log.warning(
            "switching provider after failure",
            extra={"from": name, "to": replacement, "reason": error.code},
        )
        from vibewithai.events import EventKind, get_event_bus

        get_event_bus().emit(
            EventKind.FALLBACK,
            "",
            from_provider=name,
            to_provider=replacement,
            reason=error.code,
        )

    def _promote(self, name: str) -> None:
        """Make ``name`` the active provider after a successful call."""
        with self._lock:
            if self._active != name:
                _log.info("active provider changed", extra={"provider": name})
                self._active = name

    # -- teardown ------------------------------------------------------------ #

    def logout(self) -> None:
        """Forget every credential and release provider resources."""
        with self._lock:
            for provider in self._providers.values():
                try:
                    provider.close()
                except Exception as exc:
                    _log.debug("error closing provider", extra={"error": str(exc)})
            self._providers.clear()
            self._order.clear()
            self._active = None
        if self._router is not None:
            self._router.reset()
        _log.info("logged out")

    def status(self) -> dict[str, Any]:
        """Return a credential-free snapshot of the authentication state."""
        with self._lock:
            snapshot: dict[str, Any] = {
                "active": self._active,
                "verified": list(self._order),
                "authenticated": self._active is not None,
            }
        snapshot["policy"] = self.router.policy.value
        snapshot["providers"] = self.router.status()
        return snapshot


def _best_guess(api_key: str) -> str | None:
    """Return the top key-pattern match for ``api_key``, if any."""
    from vibewithai.providers.registry import detect_provider

    try:
        return detect_provider(api_key)
    except ValidationError:  # pragma: no cover - caller validated already
        return None


def _log_login_outcome(result: AuthResult) -> None:
    """Emit a single summary log line for a login attempt."""
    if result.ok:
        _log.info(
            "login succeeded",
            extra={
                "active": result.active,
                "model": result.model,
                "fallbacks": len(result.verified) - 1,
            },
        )
    else:
        _log.warning(
            "login failed for every credential",
            extra={"attempted": [s.provider for s in result.attempted]},
        )


# --------------------------------------------------------------------------- #
# Module-level convenience API
# --------------------------------------------------------------------------- #

_manager: AuthManager | None = None
_manager_lock = threading.Lock()


def get_auth_manager() -> AuthManager:
    """Return the process-wide authentication manager, creating it on demand."""
    global _manager  # noqa: PLW0603 - owns the singleton lifecycle.
    with _manager_lock:
        if _manager is None:
            _manager = AuthManager()
        return _manager


def reset_auth_manager() -> None:
    """Discard the process-wide manager. Used by tests."""
    global _manager  # noqa: PLW0603 - owns the singleton lifecycle.
    with _manager_lock:
        if _manager is not None:
            _manager.logout()
        _manager = None


def login(*api_keys: str, provider: str | None = None, save: bool = False) -> AuthResult:
    """Authenticate with one or more AI providers.

    Pass API keys in any order without naming providers — each is matched to its
    provider by key shape and confirmed with a live check. The first credential
    that verifies becomes active; the rest are kept as automatic fallbacks for
    rate limits and outages.

    With no arguments, credentials are resolved from the environment and the
    stored credential file, then from a locally running Ollama.

    Args:
        *api_keys: Credentials, in any order.
        provider: Force all keys to be tried against a single named provider.
        save: Persist each verified credential to the user credential store
            (``0600``, outside the project tree) so future runs need no keys.

    Returns:
        An :class:`AuthResult`. Truthy when at least one provider connected.

    Raises:
        ValidationError: If ``provider`` names an unregistered provider.

    Example:
        >>> import vibewithai
        >>> auth = vibewithai.login("sk-proj-…", "AIza…")   # doctest: +SKIP
        >>> auth.active                                      # doctest: +SKIP
        'openai'
    """
    manager = get_auth_manager()
    result = manager.login(*api_keys, provider=provider)

    if save and result.verified:
        from vibewithai.config import CredentialStore

        store = CredentialStore()
        for index, name in enumerate(result.verified):
            if index < len(api_keys) and spec(name).auth is not AuthStyle.NONE:
                try:
                    store.set(name, api_keys[index])
                except VibeError as exc:
                    _log.warning(
                        "could not persist credential",
                        extra={"provider": name, "error": exc.code},
                    )
    return result


def logout() -> None:
    """Forget every in-memory credential for this process.

    Stored credentials on disk are untouched; remove those with
    ``vibewithai logout --purge`` or :meth:`CredentialStore.delete`.
    """
    get_auth_manager().logout()
