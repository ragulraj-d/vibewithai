"""Exception hierarchy for :mod:`vibewithai`.

Design goals
------------
Every error raised by this library is:

* **Catchable by category** — a single :class:`VibeError` root plus intermediate
  base classes (:class:`ConfigurationError`, :class:`ProviderError`, ...) let
  callers decide how coarse their ``except`` clauses should be.
* **Machine readable** — every exception carries a stable :attr:`~VibeError.code`
  suitable for logging, metrics and CLI exit-code mapping. Codes never change
  meaning across releases.
* **Actionable** — every exception carries :attr:`~VibeError.remediation`, a short
  imperative sentence telling the user what to do next. The CLI renders it as a
  hint; library users can surface it in their own UI.
* **Safe** — :meth:`~VibeError.to_dict` output is designed to be logged. Callers
  must never place credentials in ``context``; use
  :func:`vibewithai.config.secrets.redact` first.

Example:
    >>> try:
    ...     raise MissingCredentialsError(provider="openai")
    ... except VibeError as exc:
    ...     exc.code
    'missing_credentials'
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "AnalysisError",
    "AnalyzerNotAvailableError",
    "CacheError",
    "ConfigurationError",
    "ConfirmationRequiredError",
    "ContextBuildError",
    "FileAccessError",
    "InvalidConfigurationError",
    "InvalidCredentialsError",
    "InvalidResponseError",
    "MissingConfigurationError",
    "MissingCredentialsError",
    "NetworkError",
    "ProviderError",
    "ProviderNotFoundError",
    "RateLimitError",
    "ScannerError",
    "TimeoutError",
    "UnsupportedPythonVersionError",
    "ValidationError",
    "VibeError",
]


class VibeError(Exception):
    """Base class for every error raised by ``vibewithai``.

    Args:
        message: Human-readable description of what went wrong.
        remediation: Imperative hint describing how to resolve the problem.
            Falls back to the class-level :attr:`default_remediation`.
        context: Additional structured detail (file paths, provider names,
            status codes). Must not contain secrets.
        cause: Underlying exception, preserved for logging even when the
            traceback chain is not available.

    Attributes:
        code: Stable machine-readable identifier for this error category.
        default_remediation: Class-level fallback for ``remediation``.
    """

    code: str = "vibe_error"
    default_remediation: str = "Re-run with --verbose for a full diagnostic trace."

    def __init__(
        self,
        message: str,
        *,
        remediation: str | None = None,
        context: dict[str, Any] | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.remediation = remediation or self.default_remediation
        self.context: dict[str, Any] = dict(context or {})
        self.cause = cause
        if cause is not None and self.__cause__ is None:
            self.__cause__ = cause

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation for logs and API responses.

        Returns:
            Mapping with ``code``, ``message``, ``remediation`` and ``context``
            keys. Safe to emit to structured logs provided ``context`` was
            populated with redacted values.
        """
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "remediation": self.remediation,
            "context": self.context,
        }
        if self.cause is not None:
            payload["cause"] = f"{type(self.cause).__name__}: {self.cause}"
        return payload

    def __str__(self) -> str:
        """Return the message followed by the remediation hint."""
        return f"{self.message} ({self.remediation})"

    def __repr__(self) -> str:
        """Return an unambiguous representation including the error code."""
        return f"{type(self).__name__}(code={self.code!r}, message={self.message!r})"


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


class ConfigurationError(VibeError):
    """Base class for configuration and credential problems."""

    code = "configuration_error"
    default_remediation = "Check your vibewithai configuration file and environment variables."


class MissingConfigurationError(ConfigurationError):
    """A required configuration value was not supplied by any source."""

    code = "missing_configuration"

    def __init__(self, key: str, *, searched: list[str] | None = None) -> None:
        sources = ", ".join(searched) if searched else "environment, project and user config"
        super().__init__(
            f"Required configuration key {key!r} was not found.",
            remediation=(
                f"Set it in one of: {sources}. For example: export VIBEWITHAI_{key.upper()}=<value>"
            ),
            context={"key": key, "searched": searched or []},
        )
        self.key = key


class InvalidConfigurationError(ConfigurationError):
    """A configuration value was present but structurally or semantically wrong."""

    code = "invalid_configuration"

    def __init__(self, key: str, value: Any, reason: str) -> None:
        super().__init__(
            f"Invalid value for configuration key {key!r}: {reason}.",
            remediation=f"Correct {key!r} and re-run. Received type {type(value).__name__}.",
            context={"key": key, "reason": reason, "value_type": type(value).__name__},
        )
        self.key = key
        self.reason = reason


class MissingCredentialsError(ConfigurationError):
    """No API key or token is available for the selected provider."""

    code = "missing_credentials"

    def __init__(self, provider: str, *, env_var: str | None = None) -> None:
        hint = env_var or f"VIBEWITHAI_{provider.upper()}_API_KEY"
        super().__init__(
            f"No credentials configured for provider {provider!r}.",
            remediation=(
                f"Run `vibewithai login --provider {provider}` or export {hint}=<your-api-key>."
            ),
            context={"provider": provider, "env_var": hint},
        )
        self.provider = provider


class InvalidCredentialsError(ConfigurationError):
    """The provider rejected the supplied credentials (HTTP 401/403)."""

    code = "invalid_credentials"

    def __init__(self, provider: str, *, status_code: int | None = None) -> None:
        super().__init__(
            f"Provider {provider!r} rejected the supplied credentials.",
            remediation=(
                f"Verify the key is active and has the required scopes, then run "
                f"`vibewithai login --provider {provider}` again."
            ),
            context={"provider": provider, "status_code": status_code},
        )
        self.provider = provider
        self.status_code = status_code


class UnsupportedPythonVersionError(VibeError):
    """The running interpreter is older than the minimum supported version."""

    code = "unsupported_python_version"

    def __init__(self, running: str, required: str) -> None:
        super().__init__(
            f"vibewithai requires Python {required} or newer, but {running} is running.",
            remediation=f"Upgrade to Python {required}+ or install vibewithai in a newer venv.",
            context={"running": running, "required": required},
        )


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


class ValidationError(VibeError):
    """User-supplied input failed validation before any work was performed."""

    code = "validation_error"
    default_remediation = "Correct the highlighted input and try again."

    def __init__(self, field: str, reason: str, *, value: Any = None) -> None:
        super().__init__(
            f"Invalid value for {field!r}: {reason}.",
            remediation=f"Provide a valid {field!r} and retry.",
            context={"field": field, "reason": reason, "value_type": type(value).__name__},
        )
        self.field = field
        self.reason = reason


class ConfirmationRequiredError(VibeError):
    """A destructive operation was attempted without explicit confirmation.

    ``vibewithai`` never overwrites files or executes generated code implicitly.
    Commands that mutate the workspace raise this unless the caller opted in.
    """

    code = "confirmation_required"

    def __init__(self, operation: str, *, targets: list[str] | None = None) -> None:
        super().__init__(
            f"Operation {operation!r} would modify your workspace and was not confirmed.",
            remediation="Re-run with `apply=True` (API) or `--yes` (CLI) to authorise the change.",
            context={"operation": operation, "targets": targets or []},
        )
        self.operation = operation
        self.targets = targets or []


# --------------------------------------------------------------------------- #
# Filesystem
# --------------------------------------------------------------------------- #


class FileAccessError(VibeError):
    """A file could not be read, written, or decoded."""

    code = "file_access_error"

    def __init__(
        self,
        path: str,
        reason: str,
        *,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            f"Cannot access {path!r}: {reason}.",
            remediation="Check the path exists, is readable, and is valid UTF-8 text.",
            context={"path": path, "reason": reason},
            cause=cause,
        )
        self.path = path


class CacheError(VibeError):
    """The on-disk cache could not be read or written.

    Cache failures are always recoverable: the caller should fall back to
    recomputing the value rather than propagating this error to the user.
    """

    code = "cache_error"
    default_remediation = "Run `vibewithai cache clear` to reset the cache directory."


# --------------------------------------------------------------------------- #
# Providers
# --------------------------------------------------------------------------- #


class ProviderError(VibeError):
    """Base class for AI provider failures."""

    code = "provider_error"
    default_remediation = "Retry shortly, or switch providers with --provider."

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        remediation: str | None = None,
        context: dict[str, Any] | None = None,
        cause: BaseException | None = None,
    ) -> None:
        merged = {"provider": provider, **(context or {})}
        super().__init__(message, remediation=remediation, context=merged, cause=cause)
        self.provider = provider


class ProviderNotFoundError(ProviderError):
    """The requested provider is not registered."""

    code = "provider_not_found"

    def __init__(self, name: str, *, available: list[str] | None = None) -> None:
        options = ", ".join(sorted(available or [])) or "none registered"
        super().__init__(
            f"Unknown AI provider {name!r}.",
            provider=name,
            remediation=f"Choose one of: {options}.",
            context={"available": sorted(available or [])},
        )


class NetworkError(ProviderError):
    """A transport-level failure prevented the request from completing."""

    code = "network_error"
    default_remediation = "Check your network connection and any proxy settings, then retry."


class TimeoutError(ProviderError):  # noqa: A001 - deliberately shadows builtin within this module
    """The provider did not respond within the configured timeout."""

    code = "timeout"

    def __init__(self, provider: str, timeout: float) -> None:
        super().__init__(
            f"Provider {provider!r} did not respond within {timeout:.1f}s.",
            provider=provider,
            remediation="Increase `timeout` in your configuration or retry with a smaller scope.",
            context={"timeout": timeout},
        )


class RateLimitError(ProviderError):
    """The provider rejected the request because of rate or quota limits."""

    code = "rate_limit"

    def __init__(self, provider: str, *, retry_after: float | None = None) -> None:
        wait = f" Retry after {retry_after:.0f}s." if retry_after is not None else ""
        super().__init__(
            f"Provider {provider!r} rate limit exceeded.{wait}",
            provider=provider,
            remediation="Reduce concurrency, enable caching, or wait before retrying.",
            context={"retry_after": retry_after},
        )
        self.retry_after = retry_after


class InvalidResponseError(ProviderError):
    """The provider returned a payload that could not be interpreted."""

    code = "invalid_response"
    default_remediation = "Retry the request; if it persists, report the issue with --verbose logs."


# --------------------------------------------------------------------------- #
# Analysis pipeline
# --------------------------------------------------------------------------- #


class AnalysisError(VibeError):
    """Base class for static-analysis failures."""

    code = "analysis_error"


class AnalyzerNotAvailableError(AnalysisError):
    """An analyzer backend is not installed.

    The built-in backends ship with the package, so their absence means a
    damaged environment rather than a missing opt-in. A plugin's analyzer can
    still name its own extra, and then the advice is to install that.

    Args:
        analyzer: Name of the analyzer.
        extra: Extra that provides it. ``None`` — the default — means it is one
            of the built-in backends and should already be present.
    """

    code = "analyzer_not_available"

    def __init__(self, analyzer: str, *, extra: str | None = None) -> None:
        remediation = (
            f"Install it with `pip install 'vibewithai[{extra}]'`."
            if extra
            else (
                "It ships with vibewithai, so this environment is incomplete: "
                "`pip install --force-reinstall vibewithai`."
            )
        )
        super().__init__(
            f"Analyzer {analyzer!r} is not installed.",
            remediation=remediation,
            context={"analyzer": analyzer, "extra": extra},
        )
        self.analyzer = analyzer


class ScannerError(VibeError):
    """The project scanner could not build a usable project model."""

    code = "scanner_error"
    default_remediation = "Verify the target directory is a readable Python project."


class ContextBuildError(VibeError):
    """A prompt context could not be assembled within the configured budget."""

    code = "context_build_error"
    default_remediation = "Narrow the scope (single file or function) and retry."
