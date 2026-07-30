"""Adapter for the Google Gemini (AI Studio) generateContent API.

Gemini's wire format differs from OpenAI's in several ways:

* Authentication is a ``?key=`` query parameter, not a header.
* Turns are ``contents`` with ``parts``, and the assistant role is ``model``.
* The system prompt is a separate ``systemInstruction`` object.
* Generation options live under ``generationConfig``.
* The model name is part of the URL path, so the endpoint is templated.

The key being a query parameter is worth noting: it can end up in server access
logs, which is Google's design choice rather than ours. The library never logs
full URLs for this provider.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import InvalidResponseError, ProviderError, ValidationError
from vibewithai.models import TokenUsage
from vibewithai.providers.base import Completion, Message, ProviderSpec, Role
from vibewithai.providers.http import get_client, request_json
from vibewithai.providers.streaming import StreamChunk, stream_sse_text

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from vibewithai.config import ProviderSettings, Secret

__all__ = ["GeminiProvider"]

_log = get_logger(__name__)

#: Maps our neutral roles onto Gemini's vocabulary.
_ROLE_MAP = {Role.USER: "user", Role.ASSISTANT: "model"}


class GeminiProvider:
    """Provider implementation for Google Gemini.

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
        return f"GeminiProvider(model={self.model!r})"

    def _params(self) -> dict[str, str]:
        """Build query parameters carrying the API key."""
        return {"key": self._secret.reveal()} if self._secret is not None else {}

    def bind(self, secret: Secret | None) -> None:
        """Attach ``secret`` without contacting the provider.

        Args:
            secret: The credential, or ``None`` for a local provider.
        """
        self._secret = secret

    def authenticate(self, secret: Secret | None) -> bool:
        """Attach ``secret`` and confirm Gemini accepts it.

        Args:
            secret: The API key.

        Returns:
            ``True`` when accepted.

        Raises:
            MissingCredentialsError: If ``secret`` is ``None``.
            InvalidCredentialsError: If Google rejected the key.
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
            params=self._params(),
            timeout=min(self.settings.timeout, 15.0),
        )
        return True

    def close(self) -> None:
        """Release the credential reference."""
        self._secret = None

    def chat(self, messages: Sequence[Message], **options: Any) -> Completion:
        """Generate a response to a conversation.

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
            self.spec.chat_path.format(model=model),
            provider=self.name,
            json_body=body,
            params=self._params(),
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
        contents = [
            {"role": _ROLE_MAP[m.role], "parts": [{"text": m.content}]}
            for m in messages
            if m.role is not Role.SYSTEM
        ]
        if not contents:
            raise ValidationError("messages", "at least one user or assistant message is required")

        model = str(options.get("model") or self.model)
        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": float(options.get("temperature", self.settings.temperature)),
                "maxOutputTokens": int(
                    options.get("max_output_tokens", self.settings.max_output_tokens)
                ),
            },
        }
        if system_parts:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if options.get("json_mode"):
            body["generationConfig"]["responseMimeType"] = "application/json"
        return body, model

    def stream(self, messages: Sequence[Message], **options: Any) -> Iterator[StreamChunk]:
        """Generate a response incrementally.

        Gemini streams from a different method than it generates from, and
        defaults to a chunked JSON array rather than SSE. ``alt=sse`` selects
        the event-stream framing every other provider already uses, so one
        parser serves all three wire formats.

        Args:
            messages: Conversation history, oldest first.
            **options: As for :meth:`chat`. ``json_mode`` is ignored.

        Yields:
            Chunks of new text, in order.

        Raises:
            ValidationError: If no non-system message is present.
            ProviderError: On any provider failure.
        """
        options.pop("json_mode", None)
        body, model = self._build_body(messages, options)
        path = self.spec.chat_path.format(model=model).replace(
            ":generateContent", ":streamGenerateContent"
        )

        yield from stream_sse_text(
            get_client(self._base_url, self.settings.timeout),
            path,
            provider=self.name,
            model=model,
            json_body=body,
            params={**self._params(), "alt": "sse"},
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

    def embeddings(self, texts: Sequence[str], **options: Any) -> list[list[float]]:
        """Return embedding vectors for ``texts``.

        Gemini embeds one input per request, so this issues N calls over the
        pooled connection rather than a single batch.

        Args:
            texts: Inputs to embed.
            **options: ``model`` to override the embedding model.

        Returns:
            One vector per input, in the same order.

        Raises:
            ProviderError: If the endpoint is unavailable or a response is
                malformed.
        """
        if self.spec.embeddings_path is None:  # pragma: no cover - spec always sets it
            raise ProviderError("Gemini embeddings are not configured.", provider=self.name)
        model = str(options.get("model", "text-embedding-004"))
        client = get_client(self._base_url, self.settings.timeout)
        vectors: list[list[float]] = []
        for text in texts:
            payload = request_json(
                client,
                "POST",
                self.spec.embeddings_path.format(model=model),
                provider=self.name,
                json_body={"model": f"models/{model}", "content": {"parts": [{"text": text}]}},
                params=self._params(),
            )
            embedding = payload.get("embedding")
            values = embedding.get("values") if isinstance(embedding, dict) else None
            if not isinstance(values, list):
                raise InvalidResponseError(
                    "Gemini returned no embedding values.", provider=self.name
                )
            vectors.append([float(v) for v in values])
        return vectors

    def _parse(self, payload: dict[str, Any], model: str) -> Completion:
        """Convert a generateContent response into a :class:`Completion`.

        Args:
            payload: Decoded response body.
            model: Requested model.

        Returns:
            The normalised completion.

        Raises:
            InvalidResponseError: If no candidate is present. A safety block
                produces this too, with the reason surfaced in the message.
        """
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            feedback = payload.get("promptFeedback")
            reason = ""
            if isinstance(feedback, dict) and feedback.get("blockReason"):
                reason = f" The prompt was blocked: {feedback['blockReason']}."
            raise InvalidResponseError(
                f"Gemini returned no candidates.{reason}",
                provider=self.name,
                remediation=(
                    "Rephrase the request, or switch providers with --provider."
                    if reason
                    else "Retry the request; if it persists, report it with --verbose logs."
                ),
            )

        first = candidates[0]
        content = first.get("content") if isinstance(first, dict) else None
        parts = content.get("parts", []) if isinstance(content, dict) else []
        text = "\n".join(
            part["text"] for part in parts if isinstance(part, dict) and "text" in part
        )

        raw_usage = payload.get("usageMetadata")
        usage = TokenUsage()
        if isinstance(raw_usage, dict):
            usage = TokenUsage(
                prompt_tokens=int(raw_usage.get("promptTokenCount") or 0),
                completion_tokens=int(raw_usage.get("candidatesTokenCount") or 0),
                cached_tokens=int(raw_usage.get("cachedContentTokenCount") or 0),
            )
        return Completion(
            text=text.strip(),
            provider=self.name,
            model=str(payload.get("modelVersion") or model),
            usage=usage,
            finish_reason=first.get("finishReason") if isinstance(first, dict) else None,
        )


def _delta_text(frame: dict[str, Any]) -> str | None:
    """Pull the new text out of one Gemini stream frame.

    Args:
        frame: A decoded ``data:`` payload.

    Returns:
        The delta text, or ``None`` for frames carrying only safety ratings or
        a finish reason.
    """
    candidates = frame.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    first = candidates[0]
    if not isinstance(first, dict):
        return None
    content = first.get("content")
    if not isinstance(content, dict):
        return None
    parts = content.get("parts")
    if not isinstance(parts, list):
        return None
    text = "".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )
    return text or None
