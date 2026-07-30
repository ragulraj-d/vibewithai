"""The provider catalogue.

Every supported backend is described by exactly one :class:`~vibewithai.providers.base.ProviderSpec`
here. Detection patterns, endpoints, default models and priorities all live in
this table — nothing about a provider is hard-coded anywhere else in the
codebase, which is what keeps "add a provider" a one-file change.

Key-shape detection
-------------------
Patterns are matched against the *start* of the key and ranked by how much of it
they consume, so a more specific prefix always wins over a vaguer one:

============================  ==========================
``sk-ant-api03-…``            Anthropic (7 chars matched)
``sk-or-v1-…``                OpenRouter (9 chars)
``sk-proj-…``                 OpenAI (8 chars)
``sk-…``                      OpenAI or DeepSeek (3 chars — ambiguous, probed)
============================  ==========================

Ambiguity is expected and handled: :mod:`vibewithai.providers.detect` returns an
ordered candidate list, and :func:`vibewithai.login` probes each candidate with a
cheap authenticated request until one succeeds. Prefixes are a fast path, never
the sole source of truth — vendors change them.

Priorities
----------
Lower numbers are preferred when several credentials verify. The ordering
reflects general code-reasoning quality and cost at the time of writing; users
override it with ``auth.preferred_order``.
"""

from __future__ import annotations

from typing import Final

from vibewithai.providers.base import AuthStyle, ProviderSpec

__all__ = ["PROVIDER_SPECS", "spec_for", "specs_by_priority"]

#: Every supported provider, keyed by registry name.
PROVIDER_SPECS: Final[dict[str, ProviderSpec]] = {
    # -- major frontier providers ----------------------------------------- #
    "anthropic": ProviderSpec(
        name="anthropic",
        label="Anthropic Claude",
        base_url="https://api.anthropic.com/v1",
        default_model="claude-sonnet-4-5",
        auth=AuthStyle.X_API_KEY,
        # `sk-ant-` is unambiguous, so it outranks the bare `sk-` of OpenAI.
        key_patterns=(r"sk-ant-",),
        chat_path="/messages",
        models_path="/models",
        embeddings_path=None,  # Anthropic has no first-party embeddings API
        env_vars=("ANTHROPIC_API_KEY", "CLAUDE_API_KEY"),
        priority=10,
    ),
    "openai": ProviderSpec(
        name="openai",
        label="OpenAI",
        base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
        key_patterns=(r"sk-proj-", r"sk-svcacct-", r"sk-(?!ant-|or-)"),
        env_vars=("OPENAI_API_KEY",),
        priority=20,
    ),
    "gemini": ProviderSpec(
        name="gemini",
        label="Google Gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        default_model="gemini-2.0-flash",
        auth=AuthStyle.QUERY,
        key_patterns=(r"AIza",),
        chat_path="/models/{model}:generateContent",
        models_path="/models",
        embeddings_path="/models/{model}:embedContent",
        env_vars=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        priority=30,
    ),
    "xai": ProviderSpec(
        name="xai",
        label="xAI Grok",
        base_url="https://api.x.ai/v1",
        default_model="grok-2-latest",
        key_patterns=(r"xai-",),
        env_vars=("XAI_API_KEY", "GROK_API_KEY"),
        priority=35,
    ),
    # -- OpenAI-compatible aggregators and hosts --------------------------- #
    "openrouter": ProviderSpec(
        name="openrouter",
        label="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        default_model="anthropic/claude-sonnet-4.5",
        key_patterns=(r"sk-or-v1-", r"sk-or-"),
        env_vars=("OPENROUTER_API_KEY",),
        priority=40,
    ),
    "deepseek": ProviderSpec(
        name="deepseek",
        label="DeepSeek",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
        # Shares OpenAI's `sk-` prefix, so it is only reachable by probing.
        key_patterns=(r"sk-(?!ant-|or-|proj-|svcacct-)",),
        env_vars=("DEEPSEEK_API_KEY",),
        priority=45,
    ),
    "mistral": ProviderSpec(
        name="mistral",
        label="Mistral AI",
        base_url="https://api.mistral.ai/v1",
        default_model="mistral-large-latest",
        key_patterns=(r"[A-Za-z0-9]{32}$",),  # no distinctive prefix
        env_vars=("MISTRAL_API_KEY",),
        priority=50,
    ),
    "cohere": ProviderSpec(
        name="cohere",
        label="Cohere",
        base_url="https://api.cohere.ai/compatibility/v1",
        default_model="command-r-plus",
        key_patterns=(r"[A-Za-z0-9]{40}$",),
        env_vars=("COHERE_API_KEY", "CO_API_KEY"),
        priority=55,
    ),
    "together": ProviderSpec(
        name="together",
        label="Together AI",
        base_url="https://api.together.xyz/v1",
        default_model="meta-llama/Llama-3.3-70B-Instruct-Turbo",
        key_patterns=(r"[0-9a-f]{64}$",),
        env_vars=("TOGETHER_API_KEY",),
        priority=60,
    ),
    "fireworks": ProviderSpec(
        name="fireworks",
        label="Fireworks AI",
        base_url="https://api.fireworks.ai/inference/v1",
        default_model="accounts/fireworks/models/llama-v3p3-70b-instruct",
        key_patterns=(r"fw_",),
        env_vars=("FIREWORKS_API_KEY",),
        priority=62,
    ),
    "perplexity": ProviderSpec(
        name="perplexity",
        label="Perplexity AI",
        base_url="https://api.perplexity.ai",
        default_model="sonar",
        key_patterns=(r"pplx-",),
        models_path="/chat/completions",  # Perplexity exposes no model listing
        embeddings_path=None,
        env_vars=("PERPLEXITY_API_KEY", "PPLX_API_KEY"),
        priority=65,
    ),
    "groq": ProviderSpec(
        name="groq",
        label="Groq",
        base_url="https://api.groq.com/openai/v1",
        default_model="llama-3.3-70b-versatile",
        key_patterns=(r"gsk_",),
        env_vars=("GROQ_API_KEY",),
        priority=66,
    ),
    "huggingface": ProviderSpec(
        name="huggingface",
        label="Hugging Face Inference",
        base_url="https://router.huggingface.co/v1",
        default_model="meta-llama/Llama-3.3-70B-Instruct",
        key_patterns=(r"hf_",),
        env_vars=("HF_TOKEN", "HUGGINGFACE_API_KEY", "HUGGING_FACE_HUB_TOKEN"),
        priority=70,
    ),
    "github": ProviderSpec(
        name="github",
        label="GitHub Models",
        base_url="https://models.github.ai/inference",
        default_model="openai/gpt-4o-mini",
        key_patterns=(r"github_pat_", r"ghp_", r"gho_", r"ghs_"),
        env_vars=("GITHUB_TOKEN", "GITHUB_MODELS_TOKEN"),
        priority=75,
    ),
    # -- cloud platforms --------------------------------------------------- #
    "azure": ProviderSpec(
        name="azure",
        label="Azure OpenAI",
        # Per-resource endpoint; must be supplied via `providers.azure.base_url`.
        base_url="",
        default_model="gpt-4o-mini",
        auth=AuthStyle.API_KEY_HEADER,
        key_patterns=(r"[0-9a-f]{32}$",),
        models_path="/openai/models",
        env_vars=("AZURE_OPENAI_API_KEY",),
        priority=80,
    ),
    # -- local -------------------------------------------------------------- #
    "ollama": ProviderSpec(
        name="ollama",
        label="Ollama (local)",
        base_url="http://localhost:11434/v1",
        default_model="llama3.2",
        auth=AuthStyle.NONE,
        models_path="/models",
        env_vars=("OLLAMA_HOST",),
        local=True,
        # Last resort: always available offline, but usually the weakest model.
        priority=100,
    ),
}


def spec_for(name: str) -> ProviderSpec | None:
    """Return the spec for ``name``, or ``None`` when unknown.

    Args:
        name: Provider identifier, case-insensitive.

    Returns:
        The matching :class:`~vibewithai.providers.base.ProviderSpec`.
    """
    return PROVIDER_SPECS.get(name.strip().lower())


def specs_by_priority(preferred: tuple[str, ...] = ()) -> list[ProviderSpec]:
    """Return every spec ordered by selection preference.

    Args:
        preferred: Explicit user ordering. Named providers come first, in the
            order given; the rest follow by their built-in priority.

    Returns:
        Specs, most preferred first.
    """
    ranked = sorted(PROVIDER_SPECS.values(), key=lambda s: (s.priority, s.name))
    if not preferred:
        return ranked
    index = {name.strip().lower(): position for position, name in enumerate(preferred)}
    return sorted(ranked, key=lambda s: (index.get(s.name, len(index)), s.priority, s.name))
