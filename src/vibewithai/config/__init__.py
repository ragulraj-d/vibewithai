"""Configuration subsystem: models, layered loading, paths and credentials.

Import from this package rather than its submodules; the layout below is an
implementation detail and may be reorganised without a breaking change.

Example:
    >>> from vibewithai.config import load_config
    >>> config = load_config(use_user_config=False, offline=True)
    >>> config.offline
    True
"""

from __future__ import annotations

from vibewithai.config.loader import ENV_PREFIX, clear_config_cache, load_config, read_config_file
from vibewithai.config.models import (
    DEFAULT_EXCLUDES,
    AnalysisSettings,
    AuthSettings,
    CacheSettings,
    Config,
    LoggingSettings,
    ProviderSettings,
)
from vibewithai.config.paths import (
    APP_NAME,
    cache_dir,
    credentials_file,
    find_project_config,
    find_project_root,
    user_config_file,
    user_dir,
)
from vibewithai.config.secrets import CredentialStore, Secret, redact, redact_mapping
from vibewithai.config.session import (
    get_active_config,
    reset_active_config,
    set_active_config,
    update_active_config,
    using_config,
)

__all__ = [
    "APP_NAME",
    "DEFAULT_EXCLUDES",
    "ENV_PREFIX",
    "AnalysisSettings",
    "AuthSettings",
    "CacheSettings",
    "Config",
    "CredentialStore",
    "LoggingSettings",
    "ProviderSettings",
    "Secret",
    "cache_dir",
    "clear_config_cache",
    "credentials_file",
    "find_project_config",
    "find_project_root",
    "get_active_config",
    "load_config",
    "read_config_file",
    "redact",
    "redact_mapping",
    "reset_active_config",
    "set_active_config",
    "update_active_config",
    "user_config_file",
    "user_dir",
    "using_config",
]
