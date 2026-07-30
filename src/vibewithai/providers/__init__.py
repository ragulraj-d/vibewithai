"""AI provider abstraction: one interface, eighteen backends.

Import from this package rather than its submodules::

    from vibewithai.providers import create_provider, detect_provider

Adding a provider that speaks the OpenAI protocol requires only a
:class:`ProviderSpec` entry; anything else additionally supplies an adapter.
See ``docs/developer-guide.md``.
"""

from __future__ import annotations

from vibewithai.providers.anthropic import AnthropicProvider
from vibewithai.providers.base import (
    AuthStyle,
    Completion,
    Message,
    Provider,
    ProviderSpec,
    Role,
)
from vibewithai.providers.gemini import GeminiProvider
from vibewithai.providers.http import close_all_clients, get_client
from vibewithai.providers.openai_compat import OpenAICompatibleProvider
from vibewithai.providers.registry import (
    available_providers,
    create_provider,
    detect_provider,
    detect_providers,
    probe_order,
    register_provider,
    reset_registry,
    spec,
)
from vibewithai.providers.specs import PROVIDER_SPECS, spec_for, specs_by_priority

__all__ = [
    "PROVIDER_SPECS",
    "AnthropicProvider",
    "AuthStyle",
    "Completion",
    "GeminiProvider",
    "Message",
    "OpenAICompatibleProvider",
    "Provider",
    "ProviderSpec",
    "Role",
    "available_providers",
    "close_all_clients",
    "create_provider",
    "detect_provider",
    "detect_providers",
    "get_client",
    "probe_order",
    "register_provider",
    "reset_registry",
    "spec",
    "spec_for",
    "specs_by_priority",
]
