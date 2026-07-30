"""Provider interface and the data types that cross it.

Every AI backend implements :class:`Provider`. The interface is a
:class:`~typing.Protocol`, so a provider satisfies it structurally — no
inheritance required, and a user's in-house backend is a first-class citizen.

The types here are deliberately provider-neutral. Nothing above this layer ever
sees an OpenAI ``choices[0].message.content`` or an Anthropic ``content[0].text``;
translation happens inside each adapter, which is what makes swapping providers
mid-run possible.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, Self, runtime_checkable

from vibewithai.exceptions import ValidationError
from vibewithai.models import TokenUsage

if TYPE_CHECKING:
    from collections.abc import Sequence

    from vibewithai.config import Secret

__all__ = [
    "AuthStyle",
    "Completion",
    "Message",
    "Provider",
    "ProviderSpec",
    "Role",
]


class Role(StrEnum):
    """Speaker role in a chat exchange."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


class AuthStyle(StrEnum):
    """How a provider expects credentials to be presented.

    Attributes:
        BEARER: ``Authorization: Bearer <key>`` — the majority.
        X_API_KEY: ``x-api-key: <key>`` — Anthropic.
        QUERY: ``?key=<key>`` — Google AI Studio.
        API_KEY_HEADER: ``api-key: <key>`` — Azure OpenAI.
        NONE: No credential required — a local Ollama.
    """

    BEARER = "bearer"
    X_API_KEY = "x_api_key"
    QUERY = "query"
    API_KEY_HEADER = "api_key_header"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class Message:
    """A single turn in a conversation.

    Args:
        role: Who is speaking.
        content: The message text.

    Raises:
        ValidationError: If ``content`` is empty.
    """

    role: Role
    content: str

    def __post_init__(self) -> None:
        """Validate the message content."""
        if not self.content.strip():
            raise ValidationError(
                "content", "message content must not be empty", value=self.content
            )

    @classmethod
    def system(cls, content: str) -> Self:
        """Build a system message."""
        return cls(role=Role.SYSTEM, content=content)

    @classmethod
    def user(cls, content: str) -> Self:
        """Build a user message."""
        return cls(role=Role.USER, content=content)

    @classmethod
    def assistant(cls, content: str) -> Self:
        """Build an assistant message."""
        return cls(role=Role.ASSISTANT, content=content)

    def to_dict(self) -> dict[str, str]:
        """Return the OpenAI-style wire representation."""
        return {"role": self.role.value, "content": self.content}


@dataclass(frozen=True, slots=True)
class Completion:
    """A model response, normalised across providers.

    Args:
        text: The generated text.
        provider: Name of the provider that produced it.
        model: Model identifier actually used.
        usage: Token accounting, zeroed when the provider reports none.
        finish_reason: Why generation stopped, when reported.
    """

    text: str
    provider: str
    model: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    finish_reason: str | None = None

    @property
    def truncated(self) -> bool:
        """Whether generation stopped because the output limit was reached."""
        return self.finish_reason in {"length", "max_tokens", "MAX_TOKENS"}

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping."""
        return {
            "text": self.text,
            "provider": self.provider,
            "model": self.model,
            "usage": self.usage.to_dict(),
            "finish_reason": self.finish_reason,
        }


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """Static description of a provider.

    This is the single place a provider is described. Adding a backend means
    adding one spec and, when its wire format is not OpenAI-compatible, one
    adapter class — nothing else in the codebase changes.

    Args:
        name: Registry identifier, lowercase slug.
        label: Human-readable name for display.
        base_url: Default API root.
        default_model: Model used when the caller names none.
        auth: How credentials are presented.
        key_patterns: Regexes matching this provider's API keys. Used for
            zero-configuration detection in :func:`vibewithai.login`.
        chat_path: Path appended to ``base_url`` for chat completions.
        models_path: Cheap authenticated endpoint used for health checks.
        embeddings_path: Path for embeddings, or ``None`` if unsupported.
        env_vars: Conventional environment variables carrying this key.
        requires: Optional distribution needed, for providers that cannot be
            reached with a plain HTTP key.
        local: Whether this provider runs on the developer's machine.
        priority: Selection order when several providers verify. Lower wins.
    """

    name: str
    label: str
    base_url: str
    default_model: str
    auth: AuthStyle = AuthStyle.BEARER
    key_patterns: tuple[str, ...] = ()
    chat_path: str = "/chat/completions"
    models_path: str = "/models"
    embeddings_path: str | None = "/embeddings"
    env_vars: tuple[str, ...] = ()
    requires: str | None = None
    local: bool = False
    priority: int = 50

    def matches(self, api_key: str) -> bool:
        """Return whether ``api_key`` looks like a key for this provider.

        Args:
            api_key: Candidate credential.

        Returns:
            ``True`` if any registered pattern matches from the start.
        """
        return any(re.match(pattern, api_key) for pattern in self.key_patterns)

    def specificity(self, api_key: str) -> int:
        """Return how strongly ``api_key`` matches, for ranking candidates.

        A longer matched prefix is a stronger signal: ``sk-ant-`` identifies
        Anthropic definitively, while a bare ``sk-`` could be several providers.

        Args:
            api_key: Candidate credential.

        Returns:
            Length of the longest matching prefix, or ``0`` when nothing matches.
        """
        best = 0
        for pattern in self.key_patterns:
            match = re.match(pattern, api_key)
            if match:
                best = max(best, match.end())
        return best


@runtime_checkable
class Provider(Protocol):
    """Structural interface every AI backend implements.

    Implementations must translate all transport and vendor errors into the
    :class:`~vibewithai.exceptions.ProviderError` family. No ``httpx`` exception
    may escape a provider module: the retry layer and the CLI both dispatch on
    our own error types.
    """

    spec: ProviderSpec

    @property
    def name(self) -> str:
        """Registry identifier for this provider."""
        ...

    def bind(self, secret: Secret | None) -> None:
        """Attach credentials without contacting the provider.

        Separate from :meth:`authenticate` so that offline and air-gapped
        workflows can configure a provider with no network call; any credential
        problem then surfaces on first real use.

        Args:
            secret: The credential, or ``None`` for local providers.
        """
        ...

    def authenticate(self, secret: Secret | None) -> bool:
        """Attach credentials and confirm they are usable.

        Args:
            secret: The credential, or ``None`` for local providers.

        Returns:
            ``True`` when the credential was accepted.

        Raises:
            InvalidCredentialsError: If the provider rejected the credential.
            ProviderError: For transport or service failures.
        """
        ...

    def health_check(self) -> bool:
        """Perform a cheap authenticated request to confirm availability.

        Returns:
            ``True`` when the provider responded successfully.
        """
        ...

    def chat(self, messages: Sequence[Message], **options: Any) -> Completion:
        """Generate a response to a conversation.

        Args:
            messages: Conversation history, oldest first.
            **options: ``model``, ``temperature``, ``max_output_tokens``.

        Returns:
            The normalised completion.
        """
        ...

    def generate(self, prompt: str, **options: Any) -> Completion:
        """Generate a response to a single prompt.

        Args:
            prompt: The instruction text.
            **options: As for :meth:`chat`.

        Returns:
            The normalised completion.
        """
        ...

    def embeddings(self, texts: Sequence[str], **options: Any) -> list[list[float]]:
        """Return embedding vectors for ``texts``.

        Raises:
            ProviderError: If the provider does not support embeddings.
        """
        ...

    def close(self) -> None:
        """Release the underlying HTTP connection pool."""
        ...
