"""Adapter for providers that speak the OpenAI chat-completions protocol.

Thirteen of the eighteen supported backends expose ``POST /chat/completions``
with OpenAI's request and response shape — OpenAI itself, xAI, DeepSeek,
Mistral, Cohere, Together, Fireworks, Perplexity, Groq, Hugging Face, GitHub
Models, Azure OpenAI and Ollama. One adapter serves them all, parameterised by
:class:`~vibewithai.providers.base.ProviderSpec`.

That is the payoff of keeping provider descriptions declarative: supporting a new
OpenAI-compatible service is a spec entry and zero new code.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import InvalidResponseError, ProviderError
from vibewithai.models import TokenUsage
from vibewithai.providers.base import AuthStyle, Completion, Message, ProviderSpec, Role
from vibewithai.providers.http import get_client, request_json
from vibewithai.providers.streaming import StreamChunk, stream_sse_text

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from vibewithai.config import ProviderSettings, Secret

__all__ = ["OpenAICompatibleProvider"]

_log = get_logger(__name__)


class OpenAICompatibleProvider:
    """Provider implementation for OpenAI-protocol endpoints.

    Args:
        spec: Static description of the backend.
        settings: Per-provider configuration (model, timeout, temperature, …).

    Example:
        >>> from vibewithai.providers.specs import PROVIDER_SPECS
        >>> provider = OpenAICompatibleProvider(PROVIDER_SPECS["openai"])
        >>> provider.name
        'openai'
    """

    def __init__(self, spec: ProviderSpec, settings: ProviderSettings | None = None) -> None:
        from vibewithai.config import ProviderSettings as _Settings

        self.spec = spec
        self.settings = settings or _Settings(name=spec.name)
        self._secret: Secret | None = None
        self._base_url = (self.settings.base_url or spec.base_url).rstrip("/")

    # -- identity ---------------------------------------------------------- #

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
        return f"{type(self).__name__}(name={self.name!r}, model={self.model!r})"

    # -- transport --------------------------------------------------------- #

    def _client(self) -> Any:
        """Return the pooled HTTP client bound to this provider's base URL.

        Raises:
            ProviderError: If no endpoint is configured. Azure has no universal
                host, so the per-resource URL must be supplied by the user.
        """
        if not self._base_url:
            raise ProviderError(
                f"Provider {self.spec.label} has no endpoint configured.",
                provider=self.name,
                remediation=(
                    f"Set it in your config:\n\n"
                    f"    [providers.{self.name}]\n"
                    f'    base_url = "https://your-resource.openai.azure.com"'
                ),
            )
        return get_client(self._base_url, self.settings.timeout)

    def _auth_headers(self) -> dict[str, str]:
        """Build authentication headers.

        The plaintext is revealed here and nowhere else, so it never lands in a
        long-lived local variable that a traceback might render.

        Returns:
            Headers appropriate to the provider's :class:`AuthStyle`.
        """
        if self.spec.auth is AuthStyle.NONE or self._secret is None:
            return {}
        token = self._secret.reveal()
        if self.spec.auth is AuthStyle.API_KEY_HEADER:
            return {"api-key": token}
        if self.spec.auth is AuthStyle.X_API_KEY:
            return {"x-api-key": token}
        return {"Authorization": f"Bearer {token}"}

    # -- lifecycle --------------------------------------------------------- #

    def bind(self, secret: Secret | None) -> None:
        """Attach ``secret`` without contacting the provider.

        Args:
            secret: The credential, or ``None`` for a local provider.
        """
        self._secret = secret

    def authenticate(self, secret: Secret | None) -> bool:
        """Attach ``secret`` and confirm the provider accepts it.

        Args:
            secret: Credential to use. May be ``None`` for local providers.

        Returns:
            ``True`` when the credential was accepted.

        Raises:
            MissingCredentialsError: If a credential is required but absent.
            InvalidCredentialsError: If the provider rejected it.
            ProviderError: On transport or service failure.
        """
        if secret is None and self.spec.auth is not AuthStyle.NONE:
            from vibewithai.exceptions import MissingCredentialsError

            raise MissingCredentialsError(self.name)
        self.bind(secret)
        return self.health_check()

    def health_check(self) -> bool:
        """Make a cheap authenticated request to confirm the provider works.

        Prefers listing models, which is free on every provider that offers it.
        Providers without a listing endpoint fall back to a one-token
        completion — still cheap, and it exercises the real inference path.

        Returns:
            ``True`` on success.

        Raises:
            InvalidCredentialsError: If the credential was rejected.
            ProviderError: On transport or service failure.
        """
        if self.spec.models_path == self.spec.chat_path:
            self.chat([Message.user("hi")], max_output_tokens=1)
            return True
        request_json(
            self._client(),
            "GET",
            self.spec.models_path,
            provider=self.name,
            headers=self._auth_headers(),
            timeout=min(self.settings.timeout, 15.0),
        )
        return True

    def close(self) -> None:
        """Release the credential reference.

        The HTTP client itself is pooled and shared, so it is deliberately not
        closed here — see :func:`vibewithai.providers.http.close_all_clients`.
        """
        self._secret = None

    # -- inference --------------------------------------------------------- #

    def chat(self, messages: Sequence[Message], **options: Any) -> Completion:
        """Generate a response to a conversation.

        Args:
            messages: Conversation history, oldest first.
            **options: ``model``, ``temperature``, ``max_output_tokens``.

        Returns:
            The normalised completion.

        Raises:
            ValidationError: If ``messages`` is empty.
            ProviderError: On any provider failure.
        """
        body, model = self._build_body(messages, options)
        payload = request_json(
            self._client(),
            "POST",
            self.spec.chat_path,
            provider=self.name,
            json_body=body,
            headers=self._auth_headers(),
        )
        return self._parse_completion(payload, model)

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
            ValidationError: If ``messages`` is empty.
        """
        if not messages:
            from vibewithai.exceptions import ValidationError

            raise ValidationError("messages", "at least one message is required")

        model = str(options.get("model") or self.model)
        body: dict[str, Any] = {
            "model": model,
            "messages": [m.to_dict() for m in messages],
            "temperature": float(options.get("temperature", self.settings.temperature)),
            "max_tokens": int(options.get("max_output_tokens", self.settings.max_output_tokens)),
        }
        if options.get("json_mode"):
            body["response_format"] = {"type": "json_object"}
        return body, model

    def stream(self, messages: Sequence[Message], **options: Any) -> Iterator[StreamChunk]:
        """Generate a response incrementally.

        Args:
            messages: Conversation history, oldest first.
            **options: As for :meth:`chat`. ``json_mode`` is ignored — a partial
                JSON object cannot be shown to anyone, so streaming callers get
                prose.

        Yields:
            Chunks of new text, in order.

        Raises:
            ValidationError: If ``messages`` is empty.
            ProviderError: On any provider failure.
        """
        options.pop("json_mode", None)
        body, model = self._build_body(messages, options)
        body["stream"] = True
        # Several OpenAI-compatible backends report usage only when asked.
        body["stream_options"] = {"include_usage": True}

        yield from stream_sse_text(
            self._client(),
            self.spec.chat_path,
            provider=self.name,
            model=model,
            json_body=body,
            headers=self._auth_headers(),
            extract=_delta_text,
        )

    def generate(self, prompt: str, **options: Any) -> Completion:
        """Generate a response to a single prompt.

        Args:
            prompt: Instruction text.
            **options: As for :meth:`chat`, plus ``system`` for a system prompt.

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

        Args:
            texts: Inputs to embed.
            **options: ``model`` to override the embedding model.

        Returns:
            One vector per input, in the same order.

        Raises:
            ProviderError: If the provider has no embeddings endpoint, or the
                response is malformed.
        """
        if self.spec.embeddings_path is None:
            raise ProviderError(
                f"Provider {self.spec.label} does not offer an embeddings API.",
                provider=self.name,
                remediation="Use a provider that supports embeddings, such as OpenAI or Cohere.",
            )
        payload = request_json(
            self._client(),
            "POST",
            self.spec.embeddings_path,
            provider=self.name,
            json_body={
                "model": options.get("model", "text-embedding-3-small"),
                "input": list(texts),
            },
            headers=self._auth_headers(),
        )
        data = payload.get("data")
        if not isinstance(data, list):
            raise InvalidResponseError(
                f"Provider {self.name!r} returned no embedding data.", provider=self.name
            )
        return [list(item.get("embedding", [])) for item in data if isinstance(item, dict)]

    # -- parsing ------------------------------------------------------------ #

    def _parse_completion(self, payload: dict[str, Any], model: str) -> Completion:
        """Convert an OpenAI-shaped response body into a :class:`Completion`.

        Args:
            payload: Decoded response body.
            model: Model that was requested, used when the response omits it.

        Returns:
            The normalised completion.

        Raises:
            InvalidResponseError: If no assistant message is present.
        """
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise InvalidResponseError(
                f"Provider {self.name!r} returned no completion choices.",
                provider=self.name,
                context={"keys": sorted(payload)},
            )

        first = choices[0]
        if not isinstance(first, dict):
            raise InvalidResponseError(
                f"Provider {self.name!r} returned an invalid completion choice.",
                provider=self.name,
            )
        message = first.get("message")
        if isinstance(message, dict):
            text = str(message.get("content") or "")
            if not text and isinstance(message.get("reasoning_content"), str):
                # Some reasoning models put the answer here when output is capped.
                text = message["reasoning_content"]
        else:
            text = str(first.get("text", ""))

        return Completion(
            text=text.strip(),
            provider=self.name,
            model=str(payload.get("model") or model),
            usage=_parse_usage(payload.get("usage")),
            finish_reason=first.get("finish_reason"),
        )


def _delta_text(frame: dict[str, Any]) -> str | None:
    """Pull the new text out of one OpenAI-style stream frame.

    Args:
        frame: A decoded ``data:`` payload.

    Returns:
        The delta text, or ``None`` for frames that carry only role
        announcements, finish reasons or usage.
    """
    choices = frame.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    delta = first.get("delta")
    if not isinstance(delta, dict):
        # Some backends echo the non-streaming shape in the final frame.
        message = first.get("message")
        return str(message.get("content") or "") or None if isinstance(message, dict) else None
    content = delta.get("content")
    return str(content) if isinstance(content, str) and content else None


def _parse_usage(raw: Any) -> TokenUsage:
    """Extract token accounting from a response, tolerating absence.

    Args:
        raw: The ``usage`` object, which many providers omit entirely.

    Returns:
        A populated :class:`~vibewithai.models.TokenUsage`, or a zeroed one.
    """
    if not isinstance(raw, dict):
        return TokenUsage()
    details = raw.get("prompt_tokens_details")
    cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
    return TokenUsage(
        prompt_tokens=int(raw.get("prompt_tokens") or 0),
        completion_tokens=int(raw.get("completion_tokens") or 0),
        cached_tokens=int(cached or 0),
    )
