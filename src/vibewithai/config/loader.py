"""Layered configuration loading.

Precedence, highest wins:

1. **Explicit overrides** — keyword arguments passed to :func:`load_config`, which
   is how CLI flags and library call sites express intent.
2. **Environment variables** — ``VIBEWITHAI_*``, ideal for CI and containers.
3. **Project configuration** — ``vibewithai.toml``, ``.vibewithai.toml`` or
   ``[tool.vibewithai]`` in ``pyproject.toml``. Committed, shared by the team.
4. **User configuration** — ``<user config dir>/config.toml``. Personal defaults.
5. **Built-in defaults** — the dataclass defaults in
   :mod:`vibewithai.config.models`.

Credentials are deliberately absent from this hierarchy. They resolve through
:class:`~vibewithai.config.secrets.CredentialStore`, so a project file can never
carry a key into version control.

Example:
    >>> config = load_config(offline=True)
    >>> config.offline
    True
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from vibewithai.config.models import (
    AnalysisSettings,
    AuthSettings,
    CacheSettings,
    Config,
    LoggingSettings,
    ProviderSettings,
)
from vibewithai.config.paths import (
    APP_NAME,
    find_project_config,
    find_project_root,
    user_config_file,
)
from vibewithai.core.logging import get_logger
from vibewithai.exceptions import ConfigurationError, InvalidConfigurationError

__all__ = ["ENV_PREFIX", "clear_config_cache", "load_config", "read_config_file"]

_log = get_logger(__name__)

#: Prefix for every environment variable this library reads.
ENV_PREFIX: Final = "VIBEWITHAI_"

#: Environment variables mapped to dotted configuration paths. Anything not
#: listed here is ignored, so a typo never silently changes behaviour.
_ENV_MAP: Final[dict[str, str]] = {
    "PROVIDER": "default_provider",
    "MODEL": "model",
    "OFFLINE": "offline",
    "CONFIRM_WRITES": "confirm_writes",
    "MAX_CONTEXT_TOKENS": "max_context_tokens",
    "PROJECT_ROOT": "project_root",
    "LOG_LEVEL": "logging.level",
    "LOG_FORMAT": "logging.format",
    "CACHE_ENABLED": "cache.enabled",
    "CACHE_TTL": "cache.ttl",
    "CACHE_MAX_ENTRIES": "cache.max_entries",
    "TIMEOUT": "timeout",
    "MAX_RETRIES": "max_retries",
    "TEMPERATURE": "temperature",
    "MAX_OUTPUT_TOKENS": "max_output_tokens",
    "BASE_URL": "base_url",
    "VERIFY_ON_LOGIN": "auth.verify_on_login",
    "VERIFY_TIMEOUT": "auth.verify_timeout",
    "FALLBACK": "auth.fallback",
    "MAX_FALLBACKS": "auth.max_fallbacks",
    "PROBE_UNKNOWN_KEYS": "auth.probe_unknown_keys",
    "ALLOW_LOCAL": "auth.allow_local",
    "PREFERRED_ORDER": "auth.preferred_order",
    "PROVIDER_POLICY": "auth.policy",
    "FAILURE_THRESHOLD": "auth.failure_threshold",
    "COOLDOWN": "auth.cooldown",
    "ANALYZERS": "analysis.analyzers",
    "DISABLE_ANALYZERS": "analysis.disable",
    "EXCLUDE": "analysis.exclude",
    "MAX_FILE_SIZE": "analysis.max_file_size",
    "MAX_FILES": "analysis.max_files",
    "BLOCKING_SEVERITY": "analysis.blocking_severity",
    "WORKERS": "analysis.workers",
}

#: Keys that live on the default provider's settings rather than on ``Config``.
_PROVIDER_LEVEL_KEYS: Final[frozenset[str]] = frozenset(
    {"model", "base_url", "timeout", "max_retries", "temperature", "max_output_tokens"}
)

_TRUE_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off", "n"})


# --------------------------------------------------------------------------- #
# File reading
# --------------------------------------------------------------------------- #


def read_config_file(path: Path) -> dict[str, Any]:
    """Read a TOML configuration file into a plain mapping.

    For ``pyproject.toml`` only the ``[tool.vibewithai]`` table is returned, so
    the rest of the build configuration is ignored.

    Args:
        path: File to read.

    Returns:
        The configuration mapping, or an empty mapping when the file is absent.

    Raises:
        ConfigurationError: If the file exists but cannot be parsed or read.
    """
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(
            f"Configuration file {path} contains invalid TOML: {exc}.",
            remediation="Fix the syntax error and re-run. See docs/configuration.md for examples.",
            context={"path": str(path), "line": getattr(exc, "lineno", None)},
            cause=exc,
        ) from exc
    except OSError as exc:
        raise ConfigurationError(
            f"Configuration file {path} could not be read.",
            remediation="Check file permissions and that the path is a regular file.",
            context={"path": str(path)},
            cause=exc,
        ) from exc

    if path.name == "pyproject.toml":
        table = data.get("tool", {}).get(APP_NAME, {})
        return dict(table) if isinstance(table, Mapping) else {}
    return data


# --------------------------------------------------------------------------- #
# Environment reading
# --------------------------------------------------------------------------- #


def _read_environment(env: Mapping[str, str]) -> dict[str, Any]:
    """Translate recognised ``VIBEWITHAI_*`` variables into a nested mapping.

    Args:
        env: Environment mapping, injected so tests need no monkeypatching.

    Returns:
        Nested configuration fragment. Unrecognised variables are skipped with a
        debug log rather than an error, since the namespace is also used for
        credentials and path overrides.
    """
    fragment: dict[str, Any] = {}
    for raw_key, raw_value in env.items():
        if not raw_key.startswith(ENV_PREFIX):
            continue
        suffix = raw_key[len(ENV_PREFIX) :]
        dotted = _ENV_MAP.get(suffix)
        if dotted is None:
            continue
        _assign(fragment, dotted, raw_value)
    return fragment


def _assign(target: dict[str, Any], dotted: str, value: Any) -> None:
    """Set ``dotted`` path within the nested mapping ``target``."""
    head, _, tail = dotted.partition(".")
    if not tail:
        target[head] = value
        return
    nested = target.setdefault(head, {})
    if not isinstance(nested, dict):  # pragma: no cover - defensive
        nested = {}
        target[head] = nested
    _assign(nested, tail, value)


# --------------------------------------------------------------------------- #
# Coercion
# --------------------------------------------------------------------------- #


def _as_bool(key: str, value: Any) -> bool:
    """Coerce a TOML or environment value to ``bool``.

    Raises:
        InvalidConfigurationError: If the value is not a recognised boolean.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE_VALUES:
            return True
        if lowered in _FALSE_VALUES:
            return False
    raise InvalidConfigurationError(key, value, "must be a boolean (true/false, 1/0, yes/no)")


def _as_int(key: str, value: Any) -> int:
    """Coerce a value to ``int``.

    Raises:
        InvalidConfigurationError: If the value is not an integer.
    """
    if isinstance(value, bool):
        raise InvalidConfigurationError(key, value, "must be an integer, not a boolean")
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise InvalidConfigurationError(key, value, "must be an integer") from exc


def _as_float(key: str, value: Any) -> float:
    """Coerce a value to ``float``.

    Raises:
        InvalidConfigurationError: If the value is not numeric.
    """
    if isinstance(value, bool):
        raise InvalidConfigurationError(key, value, "must be a number, not a boolean")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise InvalidConfigurationError(key, value, "must be a number") from exc


def _as_tuple(key: str, value: Any) -> tuple[str, ...]:
    """Coerce a value to a tuple of strings, accepting comma-separated text.

    Raises:
        InvalidConfigurationError: If the value is neither a string nor a list.
    """
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    raise InvalidConfigurationError(key, value, "must be a string or a list of strings")


def _as_optional_int(key: str, value: Any) -> int | None:
    """Coerce to ``int`` or ``None`` for values meaning "unlimited"."""
    if value is None or (isinstance(value, str) and value.strip().lower() in {"", "none", "null"}):
        return None
    return _as_int(key, value)


def _as_optional_float(key: str, value: Any) -> float | None:
    """Coerce to ``float`` or ``None`` for values meaning "never expire"."""
    if value is None or (isinstance(value, str) and value.strip().lower() in {"", "none", "null"}):
        return None
    return _as_float(key, value)


# --------------------------------------------------------------------------- #
# Merging and building
# --------------------------------------------------------------------------- #


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overlay`` onto ``base``, returning a new mapping.

    Nested tables merge key-by-key; scalars and lists are replaced wholesale, so
    a project setting a list fully overrides the user's list rather than
    appending to it (predictable, and the behaviour users expect).
    """
    merged = dict(base)
    for key, value in overlay.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge(existing, value)
        else:
            merged[key] = value
    return merged


def _build_providers(raw: Any, defaults: Mapping[str, Any]) -> dict[str, ProviderSettings]:
    """Build the per-provider settings map.

    Args:
        raw: The ``[providers]`` table, mapping provider name to its options.
        defaults: Top-level provider-shaped keys that apply to every provider.

    Returns:
        Provider name to :class:`ProviderSettings`.

    Raises:
        InvalidConfigurationError: If the table or an entry is malformed.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise InvalidConfigurationError("providers", raw, "must be a table of provider settings")

    built: dict[str, ProviderSettings] = {}
    for name, options in raw.items():
        if not isinstance(options, Mapping):
            raise InvalidConfigurationError(f"providers.{name}", options, "must be a table")
        merged = {**defaults, **options}
        key = str(name).strip().lower()
        built[key] = ProviderSettings(
            name=key,
            model=_optional_str(f"providers.{key}.model", merged.get("model")),
            base_url=_optional_str(f"providers.{key}.base_url", merged.get("base_url")),
            timeout=_as_float(f"providers.{key}.timeout", merged.get("timeout", 60.0)),
            max_retries=_as_int(f"providers.{key}.max_retries", merged.get("max_retries", 2)),
            temperature=_as_float(f"providers.{key}.temperature", merged.get("temperature", 0.1)),
            max_output_tokens=_as_int(
                f"providers.{key}.max_output_tokens", merged.get("max_output_tokens", 4096)
            ),
            extra={
                k: v for k, v in options.items() if k not in _PROVIDER_LEVEL_KEYS and k != "name"
            },
        )
    return built


def _optional_str(key: str, value: Any) -> str | None:
    """Coerce a value to a non-empty string, or ``None``.

    Raises:
        InvalidConfigurationError: If the value is present but not a string.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidConfigurationError(key, value, "must be a string")
    stripped = value.strip()
    return stripped or None


def _build_config(merged: Mapping[str, Any], sources: tuple[Path, ...]) -> Config:
    """Assemble a validated :class:`Config` from a merged raw mapping.

    Args:
        merged: Result of layering all configuration sources.
        sources: Files that contributed, for diagnostics.

    Returns:
        The validated configuration.

    Raises:
        InvalidConfigurationError: If any value fails coercion or validation.
    """
    logging_raw = _table(merged, "logging")
    cache_raw = _table(merged, "cache")
    analysis_raw = _table(merged, "analysis")
    auth_raw = _table(merged, "auth")

    provider_defaults = {k: v for k, v in merged.items() if k in _PROVIDER_LEVEL_KEYS}
    providers = _build_providers(merged.get("providers"), provider_defaults)

    default_provider = _optional_str("default_provider", merged.get("default_provider"))
    # Top-level provider-shaped keys must reach the default provider even when it
    # has no explicit `[providers.<name>]` table, otherwise
    # `VIBEWITHAI_MODEL=...` would be silently dropped.
    if default_provider and provider_defaults and default_provider.lower() not in providers:
        providers.update(_build_providers({default_provider: {}}, provider_defaults))

    raw_cache_dir = cache_raw.get("directory")
    cache_directory = Path(str(raw_cache_dir)).expanduser() if raw_cache_dir is not None else None

    return Config(
        project_root=Path(str(merged.get("project_root") or find_project_root())).expanduser(),
        default_provider=default_provider,
        providers=providers,
        auth=AuthSettings(
            verify_on_login=_as_bool("auth.verify_on_login", auth_raw.get("verify_on_login", True)),
            verify_timeout=_as_float("auth.verify_timeout", auth_raw.get("verify_timeout", 10.0)),
            fallback=_as_bool("auth.fallback", auth_raw.get("fallback", True)),
            max_fallbacks=_as_int("auth.max_fallbacks", auth_raw.get("max_fallbacks", 3)),
            probe_unknown_keys=_as_bool(
                "auth.probe_unknown_keys", auth_raw.get("probe_unknown_keys", True)
            ),
            allow_local=_as_bool("auth.allow_local", auth_raw.get("allow_local", True)),
            preferred_order=_as_tuple("auth.preferred_order", auth_raw.get("preferred_order", ())),
            policy=str(auth_raw.get("policy", "auto")),
            failure_threshold=_as_int(
                "auth.failure_threshold", auth_raw.get("failure_threshold", 3)
            ),
            cooldown=_as_float("auth.cooldown", auth_raw.get("cooldown", 60.0)),
        ),
        cache=CacheSettings(
            enabled=_as_bool("cache.enabled", cache_raw.get("enabled", True)),
            directory=cache_directory,
            ttl=_as_optional_float("cache.ttl", cache_raw.get("ttl", 86_400.0)),
            max_entries=_as_optional_int("cache.max_entries", cache_raw.get("max_entries", 5_000)),
        ),
        logging=LoggingSettings(
            level=logging_raw.get("level", "WARNING"),
            format=logging_raw.get("format", "text"),
        ),
        analysis=AnalysisSettings(
            analyzers=_as_tuple(
                "analysis.analyzers",
                analysis_raw.get("analyzers", ("ast", "ruff", "bandit", "radon")),
            ),
            disable=_as_tuple("analysis.disable", analysis_raw.get("disable", ())),
            exclude=_as_tuple(
                "analysis.exclude", analysis_raw.get("exclude", AnalysisSettings().exclude)
            ),
            max_file_size=_as_int(
                "analysis.max_file_size", analysis_raw.get("max_file_size", 512_000)
            ),
            max_files=_as_int("analysis.max_files", analysis_raw.get("max_files", 5_000)),
            blocking_severity=analysis_raw.get("blocking_severity", "high"),
            follow_symlinks=_as_bool(
                "analysis.follow_symlinks", analysis_raw.get("follow_symlinks", False)
            ),
            workers=_as_optional_int("analysis.workers", analysis_raw.get("workers")),
        ),
        confirm_writes=_as_bool("confirm_writes", merged.get("confirm_writes", True)),
        max_context_tokens=_as_int("max_context_tokens", merged.get("max_context_tokens", 12_000)),
        offline=_as_bool("offline", merged.get("offline", False)),
        source_files=sources,
    )


def _table(mapping: Mapping[str, Any], key: str) -> dict[str, Any]:
    """Return a nested table, raising if it is present but not a table.

    Raises:
        InvalidConfigurationError: If the value is not a mapping.
    """
    value = mapping.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise InvalidConfigurationError(key, value, "must be a table")
    return dict(value)


def load_config(
    *,
    project_root: Path | str | None = None,
    config_file: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    use_user_config: bool = True,
    **overrides: Any,
) -> Config:
    """Load configuration from every source and return the resolved result.

    Args:
        project_root: Root to analyse. Defaults to the detected project root.
        config_file: Explicit project configuration file, bypassing discovery.
        env: Environment mapping to read. Defaults to :data:`os.environ`;
            injectable for testing.
        use_user_config: Set ``False`` to ignore the user-level config file, as
            CI runs should to stay reproducible.
        **overrides: Highest-precedence values, matching :class:`Config` field
            names. ``None`` values are ignored so optional CLI flags can be
            forwarded directly.

    Returns:
        A fully validated :class:`Config`.

    Raises:
        ConfigurationError: If a configuration file is unreadable or malformed.
        InvalidConfigurationError: If any value fails validation.

    Example:
        >>> config = load_config(offline=True, use_user_config=False)
        >>> config.offline
        True
    """
    environment = os.environ if env is None else env
    root = Path(project_root).expanduser() if project_root is not None else find_project_root()

    layers: list[Mapping[str, Any]] = []
    sources: list[Path] = []

    if use_user_config:
        user_file = user_config_file()
        user_data = read_config_file(user_file)
        if user_data:
            layers.append(user_data)
            sources.append(user_file)

    project_file = (
        Path(config_file).expanduser() if config_file is not None else find_project_config(root)
    )
    if project_file is not None:
        project_data = read_config_file(project_file)
        if project_data:
            layers.append(project_data)
            sources.append(project_file)

    env_layer = _read_environment(environment)
    if env_layer:
        layers.append(env_layer)

    merged: dict[str, Any] = {"project_root": str(root)}
    for layer in layers:
        merged = _deep_merge(merged, layer)

    explicit = {key: value for key, value in overrides.items() if value is not None}
    if project_root is not None:
        explicit.setdefault("project_root", str(root))
    merged = _deep_merge(merged, explicit)

    config = _build_config(merged, tuple(sources))
    _log.debug(
        "configuration resolved",
        extra={
            "sources": [str(p) for p in sources],
            "default_provider": config.default_provider,
            "offline": config.offline,
        },
    )
    return config


def clear_config_cache() -> None:
    """Discard the process-wide active configuration.

    :func:`load_config` itself is intentionally not memoised — configuration is
    cheap to rebuild and stale config is a common source of confusing bugs. This
    clears only the *active session* configuration held by
    :mod:`vibewithai.config.session`, so the next access reloads from disk.
    """
    from vibewithai.config.session import reset_active_config

    reset_active_config()
