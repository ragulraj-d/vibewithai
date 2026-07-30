"""Immutable configuration models.

All settings objects are frozen dataclasses validated in ``__post_init__``, so an
invalid configuration is impossible to construct — every consumer downstream can
trust the values without re-checking them. Mutation happens only through
:meth:`Config.with_overrides`, which returns a new instance.

Secrets are never fields on these objects. Credentials are resolved lazily
through :class:`~vibewithai.config.secrets.CredentialStore`, which keeps
:meth:`Config.to_dict` inherently safe to log, print or serialise.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Self

from vibewithai.core.logging import LogFormat, LogLevel
from vibewithai.exceptions import InvalidConfigurationError
from vibewithai.models import Severity

__all__ = [
    "AnalysisSettings",
    "AuthSettings",
    "CacheSettings",
    "Config",
    "LoggingSettings",
    "ProviderSettings",
]

#: Directory names never scanned, regardless of user configuration.
DEFAULT_EXCLUDES: Final[tuple[str, ...]] = (
    ".git",
    ".hg",
    ".svn",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "build",
    "dist",
    "site-packages",
    "node_modules",
    ".eggs",
    "*.egg-info",
    ".ipynb_checkpoints",
)


#: Smallest useful prompt budget. Below this, no meaningful context fits and the
#: setting is almost certainly a typo (e.g. `10` meant as `10_000`).
MIN_CONTEXT_TOKENS: Final = 256


def _require_positive(key: str, value: float) -> None:
    """Raise if ``value`` is not strictly positive."""
    if value <= 0:
        raise InvalidConfigurationError(key, value, "must be greater than zero")


def _require_range(key: str, value: float, low: float, high: float) -> None:
    """Raise if ``value`` falls outside the inclusive ``[low, high]`` range."""
    if not low <= value <= high:
        raise InvalidConfigurationError(key, value, f"must be within [{low}, {high}]")


@dataclass(frozen=True, slots=True)
class ProviderSettings:
    """Request-shaping settings for a single AI provider.

    Args:
        name: Registered provider identifier, e.g. ``"openai"``.
        model: Model identifier. ``None`` uses the provider's own default.
        base_url: Override the API endpoint — required for self-hosted gateways,
            Azure deployments and proxies.
        timeout: Per-request timeout in seconds.
        max_retries: Retry attempts for transient failures (429/5xx/timeouts).
        temperature: Sampling temperature in ``[0.0, 2.0]``.
        max_output_tokens: Upper bound on generated tokens.
        extra: Provider-specific options passed through untouched, e.g. OCI
            compartment ids or Azure API versions.
    """

    name: str
    model: str | None = None
    base_url: str | None = None
    timeout: float = 60.0
    max_retries: int = 2
    temperature: float = 0.1
    max_output_tokens: int = 4096
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate all numeric bounds and the endpoint scheme."""
        if not self.name.strip():
            raise InvalidConfigurationError("provider.name", self.name, "must not be empty")
        _require_positive("provider.timeout", self.timeout)
        _require_range("provider.temperature", self.temperature, 0.0, 2.0)
        if self.max_retries < 0:
            raise InvalidConfigurationError(
                "provider.max_retries", self.max_retries, "must be >= 0"
            )
        if self.max_output_tokens <= 0:
            raise InvalidConfigurationError(
                "provider.max_output_tokens", self.max_output_tokens, "must be greater than zero"
            )
        if self.base_url is not None and not self.base_url.startswith(("http://", "https://")):
            raise InvalidConfigurationError(
                "provider.base_url", self.base_url, "must be an http:// or https:// URL"
            )

    def merged_with(self, **changes: Any) -> ProviderSettings:
        """Return a copy with ``changes`` applied, ignoring ``None`` values."""
        applied = {key: value for key, value in changes.items() if value is not None}
        return replace(self, **applied)


@dataclass(frozen=True, slots=True)
class AuthSettings:
    """Credential detection, verification and runtime-fallback behaviour.

    Args:
        verify_on_login: Whether :func:`vibewithai.login` performs a live
            health check per credential. Disable for offline or air-gapped use.
        verify_timeout: Timeout in seconds for each verification probe. Kept
            short because these are cheap metadata calls.
        fallback: Whether to transparently switch to the next verified provider
            when the active one is rate limited or unavailable.
        max_fallbacks: Maximum providers to try for a single logical request,
            bounding worst-case latency.
        probe_unknown_keys: Whether credentials that match no known prefix are
            probed against candidate providers to identify them.
        allow_local: Whether to fall back to a locally running Ollama when no
            cloud credential is usable.
        preferred_order: Explicit provider preference. Providers not listed keep
            their registry priority, ranked after the listed ones.
        policy: How to choose among providers — ``auto``, ``fastest``,
            ``cheapest``, ``best_quality`` or ``local_only``.
        failure_threshold: Consecutive failures before a provider is taken out
            of rotation.
        cooldown: Seconds a failing provider stays out before being retried.
    """

    verify_on_login: bool = True
    verify_timeout: float = 10.0
    fallback: bool = True
    max_fallbacks: int = 3
    probe_unknown_keys: bool = True
    allow_local: bool = True
    preferred_order: tuple[str, ...] = ()
    policy: str = "auto"
    failure_threshold: int = 3
    cooldown: float = 60.0

    @property
    def provider_policy(self) -> Any:
        """The validated routing policy.

        Returns:
            The :class:`~vibewithai.providers.router.ProviderPolicy` member.
        """
        from vibewithai.providers.router import ProviderPolicy

        return ProviderPolicy(str(self.policy).strip().lower())

    def __post_init__(self) -> None:
        """Validate timeouts, fallback bounds and the routing policy."""
        if self.failure_threshold < 1:
            raise InvalidConfigurationError(
                "auth.failure_threshold", self.failure_threshold, "must be >= 1"
            )
        _require_positive("auth.cooldown", self.cooldown)

        from vibewithai.providers.router import ProviderPolicy

        try:
            ProviderPolicy(str(self.policy).strip().lower())
        except ValueError as exc:
            options = ", ".join(p.value for p in ProviderPolicy)
            raise InvalidConfigurationError(
                "auth.policy", self.policy, f"must be one of: {options}"
            ) from exc

        _require_positive("auth.verify_timeout", self.verify_timeout)
        if self.max_fallbacks < 0:
            raise InvalidConfigurationError(
                "auth.max_fallbacks", self.max_fallbacks, "must be >= 0"
            )


@dataclass(frozen=True, slots=True)
class CacheSettings:
    """On-disk caching behaviour.

    Args:
        enabled: Whether analysis and provider responses are cached.
        directory: Cache location. ``None`` uses the platform cache directory.
        ttl: Entry lifetime in seconds. ``None`` means entries never expire.
        max_entries: Soft cap before oldest-first eviction.
    """

    enabled: bool = True
    directory: Path | None = None
    ttl: float | None = 86_400.0
    max_entries: int | None = 5_000

    def __post_init__(self) -> None:
        """Validate the TTL and capacity bounds."""
        if self.ttl is not None:
            _require_positive("cache.ttl", self.ttl)
        if self.max_entries is not None and self.max_entries < 1:
            raise InvalidConfigurationError("cache.max_entries", self.max_entries, "must be >= 1")


@dataclass(frozen=True, slots=True)
class LoggingSettings:
    """Log verbosity and encoding.

    Args:
        level: Minimum level to emit.
        format: ``"text"`` for humans, ``"json"`` for aggregators.
    """

    level: LogLevel = LogLevel.WARNING
    format: LogFormat = LogFormat.TEXT

    def __post_init__(self) -> None:
        """Coerce string inputs into their enum members."""
        object.__setattr__(
            self, "level", _coerce_enum(LogLevel, "logging.level", self.level, upper=True)
        )
        object.__setattr__(self, "format", _coerce_enum(LogFormat, "logging.format", self.format))


@dataclass(frozen=True, slots=True)
class AnalysisSettings:
    """Static-analysis and scanner behaviour.

    Args:
        analyzers: Built-in backends to run before consulting an AI provider.
            Analyzers contributed by plugins are not listed here: installing one
            is already an explicit choice, so they run unless named in
            ``disable``.
        disable: Analyzer names to skip, whether built in or from a plugin. The
            only way to turn off a plugin analyzer short of uninstalling it.
        exclude: Glob patterns and directory names to skip while scanning.
        max_file_size: Files larger than this (bytes) are skipped as generated.
        max_files: Upper bound on files scanned per run.
        blocking_severity: Minimum severity that fails a quality gate.
        follow_symlinks: Whether the scanner traverses symlinked directories.
            Off by default to prevent cycles and escapes from the project tree.
        workers: Parallel worker count. ``None`` derives it from the CPU count.
    """

    analyzers: tuple[str, ...] = ("ast", "ruff", "bandit", "radon")
    disable: tuple[str, ...] = ()
    exclude: tuple[str, ...] = DEFAULT_EXCLUDES
    max_file_size: int = 512_000
    max_files: int = 5_000
    blocking_severity: Severity = Severity.HIGH
    follow_symlinks: bool = False
    workers: int | None = None

    def __post_init__(self) -> None:
        """Validate limits and coerce the severity threshold."""
        if self.max_file_size < 1:
            raise InvalidConfigurationError(
                "analysis.max_file_size", self.max_file_size, "must be >= 1"
            )
        if self.max_files < 1:
            raise InvalidConfigurationError("analysis.max_files", self.max_files, "must be >= 1")
        if self.workers is not None and self.workers < 1:
            raise InvalidConfigurationError("analysis.workers", self.workers, "must be >= 1")
        object.__setattr__(
            self,
            "blocking_severity",
            _coerce_enum(Severity, "analysis.blocking_severity", self.blocking_severity),
        )

    @property
    def effective_workers(self) -> int:
        """Return the worker count to use, derived from the CPU count if unset."""
        if self.workers is not None:
            return self.workers
        import os

        return min(8, max(2, (os.cpu_count() or 2)))


@dataclass(frozen=True, slots=True)
class Config:
    """Fully resolved configuration for a ``vibewithai`` session.

    Build instances with :func:`vibewithai.config.load_config` rather than
    directly, so that all configuration sources are layered correctly.

    Args:
        project_root: Root directory analysis is scoped to.
        default_provider: Provider used when none is named explicitly. ``None``
            means "use the first verified provider", which is the behaviour that
            makes keyless :func:`vibewithai.login` work.
        providers: Per-provider settings keyed by provider name.
        auth: Detection, verification and fallback behaviour.
        cache: Caching behaviour.
        logging: Log verbosity and encoding.
        analysis: Scanner and static-analysis behaviour.
        confirm_writes: When ``True`` (the default), any command that would
            modify the workspace raises
            :class:`~vibewithai.exceptions.ConfirmationRequiredError` unless the
            caller explicitly opts in.
        max_context_tokens: Prompt budget enforced by the context builder.
        offline: When ``True``, no network requests are made at all; commands
            fall back to local static analysis only.
        source_files: Configuration files that contributed, most significant
            last. Populated by the loader for diagnostics.
    """

    project_root: Path = field(default_factory=Path.cwd)
    default_provider: str | None = None
    providers: dict[str, ProviderSettings] = field(default_factory=dict)
    auth: AuthSettings = field(default_factory=AuthSettings)
    cache: CacheSettings = field(default_factory=CacheSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)
    confirm_writes: bool = True
    max_context_tokens: int = 12_000
    offline: bool = False
    source_files: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        """Normalise the project root and validate the token budget."""
        object.__setattr__(self, "project_root", Path(self.project_root).expanduser().resolve())
        if self.max_context_tokens < MIN_CONTEXT_TOKENS:
            raise InvalidConfigurationError(
                "max_context_tokens",
                self.max_context_tokens,
                f"must be at least {MIN_CONTEXT_TOKENS}",
            )
        if self.default_provider is not None and not self.default_provider.strip():
            raise InvalidConfigurationError(
                "default_provider", self.default_provider, "must not be blank"
            )

    def provider_settings(self, name: str) -> ProviderSettings:
        """Return settings for ``name``, synthesising defaults when unconfigured.

        Args:
            name: Provider identifier.

        Returns:
            The configured :class:`ProviderSettings`, or a default instance so
            callers never have to handle a missing entry.
        """
        key = name.strip().lower()
        existing = self.providers.get(key)
        return existing if existing is not None else ProviderSettings(name=key)

    def with_overrides(self, **changes: Any) -> Config:
        """Return a new configuration with top-level ``changes`` applied.

        Args:
            **changes: Field names and replacement values. ``None`` values are
                ignored so callers can pass optional CLI flags directly.

        Returns:
            A new :class:`Config`.

        Raises:
            InvalidConfigurationError: If a name is not a configuration field.
        """
        valid = {f for f in self.__slots__ if not f.startswith("_")}
        applied: dict[str, Any] = {}
        for key, value in changes.items():
            if key not in valid:
                raise InvalidConfigurationError(key, value, "is not a known configuration field")
            if value is not None:
                applied[key] = value
        return replace(self, **applied)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable view of the configuration.

        Safe to print or log: credentials are never stored on this object, so
        there is nothing here to redact.

        Returns:
            Nested mapping of built-in types.
        """
        payload = asdict(self)
        payload["project_root"] = str(self.project_root)
        payload["source_files"] = [str(p) for p in self.source_files]
        payload["cache"]["directory"] = (
            str(self.cache.directory) if self.cache.directory is not None else None
        )
        payload["logging"]["level"] = self.logging.level.value
        payload["logging"]["format"] = self.logging.format.value
        payload["analysis"]["blocking_severity"] = self.analysis.blocking_severity.value
        payload["analysis"]["analyzers"] = list(self.analysis.analyzers)
        payload["analysis"]["exclude"] = list(self.analysis.exclude)
        payload["auth"]["preferred_order"] = list(self.auth.preferred_order)
        payload["providers"] = {
            name: {**asdict(settings)} for name, settings in sorted(self.providers.items())
        }
        return payload

    @classmethod
    def default(cls, project_root: Path | str | None = None) -> Self:
        """Return a configuration using only built-in defaults.

        Args:
            project_root: Root to analyse. Defaults to the detected project root.

        Returns:
            A default :class:`Config`, useful in tests and offline scenarios.
        """
        from vibewithai.config.paths import find_project_root

        root = Path(project_root) if project_root is not None else find_project_root()
        return cls(project_root=root)


def _coerce_enum(enum_cls: type[Any], key: str, value: Any, *, upper: bool = False) -> Any:
    """Coerce ``value`` into ``enum_cls``, raising a configuration error if invalid.

    Args:
        enum_cls: Target enumeration.
        key: Configuration key name, used in the error message.
        value: Existing member or a string to convert.
        upper: Upper-case the string before lookup (log levels are upper-case).

    Returns:
        The enumeration member.

    Raises:
        InvalidConfigurationError: If ``value`` names no member.
    """
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        candidate = value.strip().upper() if upper else value.strip().lower()
        try:
            return enum_cls(candidate)
        except ValueError as exc:
            options = ", ".join(str(member.value) for member in enum_cls)
            raise InvalidConfigurationError(key, value, f"must be one of: {options}") from exc
    raise InvalidConfigurationError(key, value, f"must be a string or {enum_cls.__name__}")
