"""Provider registry, factory and credential detection.

Three responsibilities, all centralised so that no other module needs to know
which providers exist:

* **Registry** — name → spec, plus registration of third-party providers.
* **Factory** — build a configured provider instance from a name.
* **Detection** — given an API key, rank the providers it could belong to.

Detection is deliberately a *ranking*, not a decision. Key prefixes are a fast
path that is right most of the time, but several providers share ``sk-`` and
vendors change formats without notice. Callers take the ranked candidates and
probe them with a real authenticated request; the network has the final say.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Protocol

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import ProviderNotFoundError, ValidationError
from vibewithai.providers.anthropic import AnthropicProvider
from vibewithai.providers.base import Provider, ProviderSpec
from vibewithai.providers.gemini import GeminiProvider
from vibewithai.providers.openai_compat import OpenAICompatibleProvider
from vibewithai.providers.specs import PROVIDER_SPECS, spec_for, specs_by_priority

if TYPE_CHECKING:
    from vibewithai.config import Config, ProviderSettings

__all__ = [
    "available_providers",
    "create_provider",
    "detect_provider",
    "detect_providers",
    "register_provider",
]

_log = get_logger(__name__)

_lock = threading.RLock()


class ProviderFactory(Protocol):
    """Callable that builds a provider from its spec and settings."""

    def __call__(self, spec: ProviderSpec, settings: ProviderSettings | None = None) -> Provider:
        """Construct a provider instance."""
        ...


#: Adapters for providers whose wire format is not OpenAI-compatible. Anything
#: absent here is served by :class:`OpenAICompatibleProvider`, which is why most
#: providers need no code at all.
_ADAPTERS: dict[str, ProviderFactory] = {
    "anthropic": AnthropicProvider,
    "gemini": GeminiProvider,
}

#: Providers contributed at runtime by plugins.
_CUSTOM_SPECS: dict[str, ProviderSpec] = {}


def register_provider(spec: ProviderSpec, factory: ProviderFactory | None = None) -> None:
    """Register a provider at runtime.

    This is the extension point plugins use. A provider that speaks the OpenAI
    protocol needs only a spec; anything else supplies a factory too.

    Args:
        spec: Description of the provider.
        factory: Callable building an instance. Defaults to the OpenAI-compatible
            adapter.

    Raises:
        ValidationError: If ``spec.name`` collides with a built-in provider.

    Example:
        >>> from vibewithai.providers import ProviderSpec, register_provider
        >>> register_provider(ProviderSpec(
        ...     name="mygateway",
        ...     label="Internal Gateway",
        ...     base_url="https://ai.internal/v1",
        ...     default_model="house-model",
        ... ))
        >>> "mygateway" in available_providers()
        True
    """
    key = spec.name.strip().lower()
    with _lock:
        if key in PROVIDER_SPECS:
            raise ValidationError(
                "spec.name",
                f"{key!r} is a built-in provider and cannot be replaced",
                value=spec.name,
            )
        _CUSTOM_SPECS[key] = spec
        if factory is not None:
            _ADAPTERS[key] = factory
    _log.debug("provider registered", extra={"provider": key})


def _all_specs() -> dict[str, ProviderSpec]:
    """Return built-in and plugin-registered specs merged into one mapping."""
    with _lock:
        return {**PROVIDER_SPECS, **_CUSTOM_SPECS}


def available_providers() -> list[str]:
    """Return the sorted names of every registered provider."""
    return sorted(_all_specs())


def create_provider(
    name: str,
    *,
    config: Config | None = None,
    settings: ProviderSettings | None = None,
) -> Provider:
    """Build a configured provider instance.

    Args:
        name: Registered provider identifier.
        config: Configuration to draw per-provider settings from.
        settings: Explicit settings, overriding ``config``.

    Returns:
        A ready-to-authenticate provider.

    Raises:
        ProviderNotFoundError: If ``name`` is not registered.

    Example:
        >>> create_provider("openai").name
        'openai'
    """
    key = name.strip().lower()
    spec = _all_specs().get(key)
    if spec is None:
        raise ProviderNotFoundError(name, available=available_providers())

    resolved = settings
    if resolved is None and config is not None:
        resolved = config.provider_settings(key)

    factory = _ADAPTERS.get(key, OpenAICompatibleProvider)
    return factory(spec, resolved)


def detect_providers(api_key: str) -> list[str]:
    """Rank the providers an API key might belong to.

    Ranking is by how much of the key a provider's pattern consumes: ``sk-ant-``
    beats a bare ``sk-``, so Anthropic is tried before OpenAI for a Claude key.
    Providers whose patterns do not match at all are excluded.

    When nothing matches — a new vendor format, or a provider with no
    distinctive prefix — an empty list is returned and the caller should fall
    back to probing by priority.

    Args:
        api_key: The credential to classify.

    Returns:
        Provider names, most likely first.

    Raises:
        ValidationError: If ``api_key`` is empty.

    Example:
        >>> detect_providers("sk-ant-api03-xxxxxxxxxxxx")[0]
        'anthropic'
        >>> detect_providers("AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ012345")[0]
        'gemini'
        >>> detect_providers("xai-abcdefghijklmnop")[0]
        'xai'
    """
    candidate = api_key.strip()
    if not candidate:
        raise ValidationError("api_key", "must not be empty", value=api_key)

    scored = [
        (spec.specificity(candidate), spec.priority, spec.name)
        for spec in _all_specs().values()
        if spec.matches(candidate)
    ]
    # Strongest prefix first; ties broken by the provider's own priority.
    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [name for _, _, name in scored]


def detect_provider(api_key: str) -> str | None:
    """Return the single most likely provider for ``api_key``.

    Args:
        api_key: The credential to classify.

    Returns:
        The best-matching provider name, or ``None`` when nothing matches.
    """
    candidates = detect_providers(api_key)
    return candidates[0] if candidates else None


def probe_order(api_key: str, preferred: tuple[str, ...] = ()) -> list[str]:
    """Return the full order in which providers should be tried for a key.

    Detected candidates come first, then every remaining non-local provider by
    priority. That second group is what makes keys with no distinctive prefix —
    Mistral, Cohere, Azure — work without the user naming a provider.

    Args:
        api_key: The credential to classify.
        preferred: User-configured provider preference.

    Returns:
        Provider names in the order they should be probed.
    """
    detected = detect_providers(api_key)
    seen = set(detected)
    remainder = [
        spec.name
        for spec in specs_by_priority(preferred)
        # Local providers need no key, so probing one with a credential is
        # pointless and would produce a misleading success.
        if spec.name not in seen and not spec.local and spec.requires is None
    ]
    return [*detected, *remainder]


def spec(name: str) -> ProviderSpec:
    """Return the spec for ``name``.

    Args:
        name: Provider identifier.

    Returns:
        The registered spec.

    Raises:
        ProviderNotFoundError: If ``name`` is not registered.
    """
    found = _all_specs().get(name.strip().lower()) or spec_for(name)
    if found is None:
        raise ProviderNotFoundError(name, available=available_providers())
    return found


def reset_registry() -> None:
    """Remove every plugin-registered provider.

    Used by tests to restore a clean registry between cases.
    """
    with _lock:
        for name in list(_CUSTOM_SPECS):
            _ADAPTERS.pop(name, None)
        _CUSTOM_SPECS.clear()
