"""vibewithai — the intelligent developer SDK for Python.

The public surface is deliberately flat. Import the package and call a verb::

    import vibewithai

    vibewithai.login("sk-proj-...", "AIza...")
    result = vibewithai.check()

    print(result.score)     # 0–100
    print(result.summary)

Every command returns a :class:`~vibewithai.models.CommandResult`, never bare
printed text, so results are equally usable from a terminal, a CI job, a notebook
or a web service::

    result = vibewithai.review()
    if not result.passed:
        for finding in result.findings_at_or_above(vibewithai.Severity.HIGH):
            print(finding.location, finding.title)

Logging is silent until you opt in::

    vibewithai.configure_logging(level="INFO")

Import cost
-----------
Importing this package must stay fast enough to be invisible — the target is
**under 100 ms**, and CI enforces it. That is achieved with :pep:`562` lazy
attribute resolution: this module binds no submodules at import time, so the
interpreter only pays for what you actually touch. Reading
``vibewithai.Severity`` imports the models module and nothing else; calling
``vibewithai.security()`` is what pulls in the security engine.

Consequently, importing this package performs **no** I/O: it reads no
configuration, opens no network connections, and scans no project.

Note:
    Static type checkers and IDEs see the real imports through the
    ``TYPE_CHECKING`` block below, so autocompletion and ``mypy`` behave exactly
    as if the imports were eager.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any, Final

from vibewithai.__about__ import __version__

if TYPE_CHECKING:  # pragma: no cover - import-time cost avoided at runtime
    from vibewithai.analysis import AnalysisReport, register_analyzer
    from vibewithai.auth import AuthResult, login, logout
    from vibewithai.capabilities import Capabilities, Capability, ScopePolicy
    from vibewithai.commands import (
        ask,
        changelog,
        chat,
        check,
        comment,
        commit,
        coverage,
        debug,
        deploy,
        document,
        explain,
        fix,
        generate,
        optimize,
        readme,
        refactor,
        review,
        security,
        test,
    )
    from vibewithai.config import (
        Config,
        CredentialStore,
        Secret,
        get_active_config,
        load_config,
        set_active_config,
        using_config,
    )
    from vibewithai.core import (
        LogFormat,
        LogLevel,
        configure_logging,
        ensure_supported_python,
        get_logger,
        runtime_info,
    )
    from vibewithai.events import Event, EventKind, EventSink, subscribe
    from vibewithai.exceptions import (
        ConfigurationError,
        ConfirmationRequiredError,
        InvalidCredentialsError,
        MissingCredentialsError,
        NetworkError,
        ProviderError,
        RateLimitError,
        ValidationError,
        VibeError,
    )
    from vibewithai.models import (
        CommandResult,
        Finding,
        Severity,
        SourceLocation,
        Status,
        Suggestion,
        TokenUsage,
    )
    from vibewithai.plugins import discover_plugins, register
    from vibewithai.providers import (
        Completion,
        Message,
        ProviderSpec,
        available_providers,
        detect_provider,
        register_provider,
    )
    from vibewithai.routing import Scope
    from vibewithai.scanner import ProjectInfo, scan_project
    from vibewithai.session import ChatSession

#: Maps each public name to the submodule that defines it. This is the single
#: source of truth for the lazy loader; adding a public symbol means adding one
#: line here and one to ``__all__``.
_EXPORTS: Final[dict[str, str]] = {
    # exceptions
    "ConfigurationError": "vibewithai.exceptions",
    "ConfirmationRequiredError": "vibewithai.exceptions",
    "InvalidCredentialsError": "vibewithai.exceptions",
    "MissingCredentialsError": "vibewithai.exceptions",
    "NetworkError": "vibewithai.exceptions",
    "ProviderError": "vibewithai.exceptions",
    "RateLimitError": "vibewithai.exceptions",
    "ValidationError": "vibewithai.exceptions",
    "VibeError": "vibewithai.exceptions",
    # result models
    "CommandResult": "vibewithai.models",
    "Finding": "vibewithai.models",
    "Severity": "vibewithai.models",
    "SourceLocation": "vibewithai.models",
    "Status": "vibewithai.models",
    "Suggestion": "vibewithai.models",
    "TokenUsage": "vibewithai.models",
    # core infrastructure
    "LogFormat": "vibewithai.core.logging",
    "LogLevel": "vibewithai.core.logging",
    "configure_logging": "vibewithai.core.logging",
    "get_logger": "vibewithai.core.logging",
    "ensure_supported_python": "vibewithai.core.runtime",
    "runtime_info": "vibewithai.core.runtime",
    # authentication
    "AuthResult": "vibewithai.auth",
    "login": "vibewithai.auth",
    "logout": "vibewithai.auth",
    # commands
    "ask": "vibewithai.commands",
    "changelog": "vibewithai.commands",
    "chat": "vibewithai.commands",
    "check": "vibewithai.commands",
    "comment": "vibewithai.commands",
    "commit": "vibewithai.commands",
    "coverage": "vibewithai.commands",
    "debug": "vibewithai.commands",
    "deploy": "vibewithai.commands",
    "document": "vibewithai.commands",
    "explain": "vibewithai.commands",
    "fix": "vibewithai.commands",
    "generate": "vibewithai.commands",
    "optimize": "vibewithai.commands",
    "readme": "vibewithai.commands",
    "stream": "vibewithai.commands",
    "Check": "vibewithai.diagnostics",
    "Diagnosis": "vibewithai.diagnostics",
    "doctor": "vibewithai.diagnostics",
    "render": "vibewithai.reports",
    "render_sarif": "vibewithai.reports",
    "render_junit": "vibewithai.reports",
    "render_github": "vibewithai.reports",
    "ResultStream": "vibewithai.commands",
    "StreamChunk": "vibewithai.providers.streaming",
    "refactor": "vibewithai.commands",
    "review": "vibewithai.commands",
    "security": "vibewithai.commands",
    "test": "vibewithai.commands",
    # providers and extension points
    "Completion": "vibewithai.providers",
    "Message": "vibewithai.providers",
    "ProviderSpec": "vibewithai.providers",
    "available_providers": "vibewithai.providers",
    "detect_provider": "vibewithai.providers",
    "register_provider": "vibewithai.providers",
    "discover_plugins": "vibewithai.plugins",
    "register": "vibewithai.plugins",
    "AnalysisReport": "vibewithai.analysis",
    "Capabilities": "vibewithai.capabilities",
    "Event": "vibewithai.events",
    "EventKind": "vibewithai.events",
    "EventSink": "vibewithai.events",
    "ChatSession": "vibewithai.session",
    "Scope": "vibewithai.routing",
    "subscribe": "vibewithai.events",
    "Capability": "vibewithai.capabilities",
    "ScopePolicy": "vibewithai.capabilities",
    "register_analyzer": "vibewithai.analysis",
    # project scanning
    "ProjectInfo": "vibewithai.scanner",
    "scan_project": "vibewithai.scanner",
    # configuration
    "Config": "vibewithai.config",
    "CredentialStore": "vibewithai.config",
    "Secret": "vibewithai.config",
    "get_active_config": "vibewithai.config",
    "load_config": "vibewithai.config",
    "set_active_config": "vibewithai.config",
    "using_config": "vibewithai.config",
}

# Written out literally rather than derived from ``_EXPORTS`` so that static
# analysers, IDEs and documentation tools can read the public API without
# executing the module. ``test_all_matches_exports`` keeps the two in sync.
__all__ = [
    "AnalysisReport",
    "AuthResult",
    "Capabilities",
    "Capability",
    "ChatSession",
    "Check",
    "CommandResult",
    "Completion",
    "Config",
    "ConfigurationError",
    "ConfirmationRequiredError",
    "CredentialStore",
    "Diagnosis",
    "Event",
    "EventKind",
    "EventSink",
    "Finding",
    "InvalidCredentialsError",
    "LogFormat",
    "LogLevel",
    "Message",
    "MissingCredentialsError",
    "NetworkError",
    "ProjectInfo",
    "ProviderError",
    "ProviderSpec",
    "RateLimitError",
    "ResultStream",
    "Scope",
    "ScopePolicy",
    "Secret",
    "Severity",
    "SourceLocation",
    "Status",
    "StreamChunk",
    "Suggestion",
    "TokenUsage",
    "ValidationError",
    "VibeError",
    "__version__",
    "ask",
    "available_providers",
    "changelog",
    "chat",
    "check",
    "comment",
    "commit",
    "configure_logging",
    "coverage",
    "debug",
    "deploy",
    "detect_provider",
    "discover_plugins",
    "doctor",
    "document",
    "ensure_supported_python",
    "explain",
    "fix",
    "generate",
    "get_active_config",
    "get_logger",
    "load_config",
    "login",
    "logout",
    "optimize",
    "readme",
    "refactor",
    "register",
    "register_analyzer",
    "register_provider",
    "render",
    "render_github",
    "render_junit",
    "render_sarif",
    "review",
    "runtime_info",
    "scan_project",
    "security",
    "set_active_config",
    "stream",
    "subscribe",
    "test",
    "using_config",
]


def __getattr__(name: str) -> Any:
    """Resolve a public symbol on first access, importing its module lazily.

    Args:
        name: Attribute being looked up on the package.

    Returns:
        The resolved object, which is cached in the module namespace so
        subsequent lookups skip this function entirely.

    Raises:
        AttributeError: If ``name`` is not part of the public API.
    """
    module_name = _EXPORTS.get(name)
    if module_name is None:
        msg = f"module 'vibewithai' has no attribute {name!r}"
        raise AttributeError(msg)
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value  # cache: later lookups bypass __getattr__
    return value


def __dir__() -> list[str]:
    """Return the public API names so ``dir()`` and tab-completion work."""
    return list(__all__)
