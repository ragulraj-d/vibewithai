"""Adapter for the Anthropic Messages API.

Anthropic differs from the OpenAI protocol in three ways that matter here:

* The system prompt is a top-level ``system`` field, not a message with
  ``role: "system"``.
* Responses carry a ``content`` array of typed blocks rather than a single
  string, so text is joined from the ``text`` blocks.
* Usage is reported as ``input_tokens``/``output_tokens``, with cache
  read/creation counted separately.

Everything else — pooling, error translation, retry classification — is shared.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import InvalidResponseError, ProviderError, ValidationError
from vibewithai.models import TokenUsage
from vibewithai.providers.base import Completion, Message, ProviderSpec, Role
from vibewithai.providers.http import get_client, request_json
from vibewithai.providers.streaming import StreamChunk, stream_sse_text

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from vibewithai.config import ProviderSettings, Secret

__all__ = ["AnthropicProvider"]

_log = get_logger(__name__)

#: Messages API version. Pinned deliberately: an unpinned date header means the
#: wire format can change under us without a release on our side.
ANTHROPIC_VERSION: Final = "2023-06-01"


class AnthropicProvider:
    """Provider implementation for Anthropic Claude.

    Args:
        spec: Static description of the backend.
        settings: Per-provider configuration.
    """

    def __init__(self, spec: ProviderSpec, settings: ProviderSettings | None = None) -> None:
        from vibewithai.config import ProviderSettings as _Settings

        self.spec = spec
        self.settings = settings or _Settings(name=spec.name)
        self._secret: Secret | None = None
        self._base_url = (self.settings.base_url or spec.base_url).rstrip("/")

    @property
    def name(self) -> str:
        """Registry identifier for this provider."""
        return self.spec.name

    @property
    def model(self) -> str:
        """Model this provider will use unless a call overrides it."""
        return self.settings.model or self.spec.default_model

    def __repr__(self) -> str:
        """Return a debug representation that never includes the credential."""
        return f"AnthropicProvider(model={self.model!r})"

    def _headers(self) -> dict[str, str]:
        """Build request headers, revealing the credential at the last moment."""
        headers = {"anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
        if self._secret is not None:
            headers["x-api-key"] = self._secret.reveal()
        return headers

    def bind(self, secret: Secret | None) -> None:
        """Attach ``secret`` without contacting the provider.

        Args:
            secret: The credential, or ``None`` for a local provider.
        """
        self._secret = secret

    def authenticate(self, secret: Secret | None) -> bool:
        """Attach ``secret`` and confirm Anthropic accepts it.

        Args:
            secret: The API key.

        Returns:
            ``True`` when accepted.

        Raises:
            MissingCredentialsError: If ``secret`` is ``None``.
            InvalidCredentialsError: If Anthropic rejected the key.
        """
        if secret is None:
            from vibewithai.exceptions import MissingCredentialsError

            raise MissingCredentialsError(self.name)
        self.bind(secret)
        return self.health_check()

    def health_check(self) -> bool:
        """List models to confirm the credential works.

        Returns:
            ``True`` on success.
        """
        request_json(
            get_client(self._base_url, self.settings.timeout),
            "GET",
            self.spec.models_path,
            provider=self.name,
            headers=self._headers(),
            timeout=min(self.settings.timeout, 15.0),
        )
        return True

    def close(self) -> None:
        """Release the credential reference."""
        self._secret = None

    def chat(self, messages: Sequence[Message], **options: Any) -> Completion:
        """Generate a response to a conversation.

        System messages are hoisted into the top-level ``system`` field, as the
        Messages API requires; multiple system messages are concatenated.

        Args:
            messages: Conversation history, oldest first.
            **options: ``model``, ``temperature``, ``max_output_tokens``.

        Returns:
            The normalised completion.

        Raises:
            ValidationError: If no non-system message is present.
        """
        body, model = self._build_body(messages, options)
        payload = request_json(
            get_client(self._base_url, self.settings.timeout),
            "POST",
            self.spec.chat_path,
            provider=self.name,
            json_body=body,
            headers=self._headers(),
        )
        return self._parse(payload, model)

    def _build_body(
        self, messages: Sequence[Message], options: dict[str, Any]
    ) -> tuple[dict[str, Any], str]:
        """Render the request body shared by streaming and non-streaming calls.

        Args:
            messages: Conversation history, oldest first.
            options: Per-call overrides.

        Returns:
            ``(body, model)``.

        Raises:
            ValidationError: If no non-system message is present.
        """
        system_parts = [m.content for m in messages if m.role is Role.SYSTEM]
        turns = [m.to_dict() for m in messages if m.role is not Role.SYSTEM]
        if not turns:
            raise ValidationError("messages", "at least one user or assistant message is required")

        model = str(options.get("model") or self.model)
        body: dict[str, Any] = {
            "model": model,
            "messages": turns,
            "max_tokens": int(options.get("max_output_tokens", self.settings.max_output_tokens)),
            "temperature": float(options.get("temperature", self.settings.temperature)),
        }
        if system_parts:
            body["system"] = "\n\n".join(system_parts)
        return body, model

    def stream(self, messages: Sequence[Message], **options: Any) -> Iterator[StreamChunk]:
        """Generate a response incrementally.

        Args:
            messages: Conversation history, oldest first.
            **options: As for :meth:`chat`.

        Yields:
            Chunks of new text, in order.

        Raises:
            ValidationError: If no non-system message is present.
            ProviderError: On any provider failure.
        """
        body, model = self._build_body(messages, options)
        body["stream"] = True

        yield from stream_sse_text(
            get_client(self._base_url, self.settings.timeout),
            self.spec.chat_path,
            provider=self.name,
            model=model,
            json_body=body,
            headers=self._headers(),
            extract=_delta_text,
        )

    def generate(self, prompt: str, **options: Any) -> Completion:
        """Generate a response to a single prompt.

        Args:
            prompt: Instruction text.
            **options: As for :meth:`chat`, plus ``system``.

        Returns:
            The normalised completion.
        """
        messages = []
        system = options.pop("system", None)
        if system:
            messages.append(Message(role=Role.SYSTEM, content=str(system)))
        messages.append(Message.user(prompt))
        return self.chat(messages, **options)

    def embeddings(self, texts: Sequence[str], **options: Any) -> list[list[float]]:  # noqa: ARG002
        """Raise: Anthropic offers no first-party embeddings API.

        Raises:
            ProviderError: Always.
        """
        raise ProviderError(
            "Anthropic does not provide an embeddings API.",
            provider=self.name,
            remediation="Use OpenAI, Cohere or a local model for embeddings.",
        )

    def _parse(self, payload: dict[str, Any], model: str) -> Completion:
        """Convert a Messages API response into a :class:`Completion`.

        Args:
            payload: Decoded response body.
            model: Requested model, used when the response omits it.

        Returns:
            The normalised completion.

        Raises:
            InvalidResponseError: If the content array is missing or malformed.
        """
        blocks = payload.get("content")
        if not isinstance(blocks, list):
            raise InvalidResponseError(
                "Anthropic returned no content blocks.",
                provider=self.name,
                context={"keys": sorted(payload)},
            )
        text = "\n".join(
            block["text"]
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text" and "text" in block
        )
        raw_usage = payload.get("usage")
        usage = TokenUsage()
        if isinstance(raw_usage, dict):
            usage = TokenUsage(
                prompt_tokens=int(raw_usage.get("input_tokens") or 0),
                completion_tokens=int(raw_usage.get("output_tokens") or 0),
                cached_tokens=int(raw_usage.get("cache_read_input_tokens") or 0),
            )
        return Completion(
            text=text.strip(),
            provider=self.name,
            model=str(payload.get("model") or model),
            usage=usage,
            finish_reason=payload.get("stop_reason"),
        )


def _delta_text(frame: dict[str, Any]) -> str | None:
    """Pull the new text out of one Anthropic stream frame.

    Args:
        frame: A decoded ``data:`` payload.

    Returns:
        The delta text, or ``None`` for the lifecycle frames
        (``message_start``, ``content_block_stop``, ``message_delta``) that
        carry no text.
    """
    delta = frame.get("delta")
    if isinstance(delta, dict):
        text = delta.get("text")
        if isinstance(text, str) and text:
            return text
    # `content_block_start` carries the first fragment of a text block.
    block = frame.get("content_block")
    if isinstance(block, dict) and block.get("type") == "text":
        text = block.get("text")
        if isinstance(text, str) and text:
            return text
    return None
