"""Server-sent-event transport shared by every streaming provider.

Waiting eight seconds in silence for an explanation feels broken; watching it
arrive does not. The tokens are the same either way — what changes is whether
the developer can start reading, and abandon early when the answer is obviously
not the one they wanted.

Three wire formats are in play. OpenAI-compatible backends send
``data: {"choices":[{"delta":{"content":"..."}}]}``; Anthropic sends named
events with the text under ``delta.text``; Gemini sends a JSON array of
candidate chunks. All three are framed as SSE, so the framing is parsed once
here and each adapter supplies only the small function that pulls text out of
one decoded frame.

Streaming deliberately gives up two things:

* **Structured output.** A half-received JSON object cannot be parsed, so only
  prose tasks stream. The capability registry decides which those are; nothing
  here branches on a command name.
* **Token accounting from the provider.** Most backends report usage only in a
  final frame, and several omit it entirely. Usage is estimated rather than
  invented, and marked as such.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from vibewithai.core.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    import httpx

    from vibewithai.providers.base import Completion, Message

__all__ = [
    "StreamChunk",
    "StreamingProvider",
    "iter_sse",
    "stream_sse_text",
    "supports_streaming",
]

_log = get_logger(__name__)

#: SSE payload marking the end of an OpenAI-style stream.
_DONE = "[DONE]"


@dataclass(frozen=True, slots=True)
class StreamChunk:
    """One incremental piece of a streamed response.

    Args:
        text: The new text, to be appended to what came before. Never the
            accumulated total — a consumer that printed the total each time
            would render the answer quadratically.
        index: Position of this chunk in the stream, starting at zero.
        provider: Provider producing the stream.
        model: Model producing the stream.
    """

    text: str
    index: int = 0
    provider: str = ""
    model: str = ""

    def __str__(self) -> str:
        """Return the delta text, so ``print(chunk, end="")`` works."""
        return self.text

    def __bool__(self) -> bool:
        """Whether this chunk carries any text."""
        return bool(self.text)


@runtime_checkable
class StreamingProvider(Protocol):
    """A provider that can emit its response incrementally.

    Separate from :class:`~vibewithai.providers.base.Provider` so that streaming
    stays optional: a third-party backend that implements only ``chat`` remains
    a valid provider, and the engine falls back to a single-chunk stream for it.
    """

    def stream(self, messages: Sequence[Message], **options: Any) -> Iterator[StreamChunk]:
        """Yield the response in pieces as it is generated.

        Args:
            messages: Conversation history, oldest first.
            **options: As for :meth:`Provider.chat`.

        Yields:
            Chunks of new text, in order.
        """
        ...


def supports_streaming(provider: object) -> bool:
    """Return whether ``provider`` can stream.

    Args:
        provider: Any provider instance.

    Returns:
        ``True`` if it implements :class:`StreamingProvider`.
    """
    return isinstance(provider, StreamingProvider)


def iter_sse(response: httpx.Response) -> Iterator[dict[str, Any]]:
    """Decode an SSE response into its JSON frames.

    Non-JSON frames, comments and keep-alives are skipped rather than raised on:
    a heartbeat is not an error, and dropping one malformed frame loses less
    than aborting a response that is otherwise arriving correctly.

    Args:
        response: An open streaming response.

    Yields:
        Each decoded ``data:`` payload, in order.
    """
    for raw in response.iter_lines():
        line = raw.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            # Anthropic sends `event:` lines naming the frame type; the payload
            # that follows carries the same name, so these add nothing.
            continue
        payload = line[len("data:") :].strip()
        if not payload or payload == _DONE:
            if payload == _DONE:
                return
            continue
        try:
            frame = json.loads(payload)
        except ValueError:
            _log.debug("skipping malformed stream frame", extra={"length": len(payload)})
            continue
        if isinstance(frame, dict):
            yield frame
        elif isinstance(frame, list):
            # Gemini frames each item of a JSON array separately.
            for item in frame:
                if isinstance(item, dict):
                    yield item


def stream_sse_text(
    client: httpx.Client,
    url: str,
    *,
    provider: str,
    model: str,
    json_body: Mapping[str, Any],
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, str] | None = None,
    extract: Callable[[dict[str, Any]], str | None],
) -> Iterator[StreamChunk]:
    """Open a streaming request and yield its text deltas.

    Errors are translated by the same :func:`~vibewithai.providers.http.
    raise_for_status` every non-streaming call uses, so a rate limit looks
    identical whether or not the caller asked to stream.

    Args:
        client: Pooled client from :func:`~vibewithai.providers.http.get_client`.
        url: Path relative to the client's base URL.
        provider: Provider name, for errors and chunk attribution.
        model: Model name, for chunk attribution.
        json_body: Request body.
        headers: Extra headers, typically authentication.
        params: Query-string parameters.
        extract: Pulls the new text out of one decoded frame, or returns
            ``None`` for frames that carry no text.

    Yields:
        Chunks of new text, in order.

    Raises:
        TimeoutError: If the connection or a read exceeded its deadline.
        NetworkError: On connection, DNS, TLS or protocol failures.
        InvalidCredentialsError: On 401 or 403.
        RateLimitError: On 429.
        ProviderError: On other error statuses.
    """
    import httpx

    from vibewithai.exceptions import (
        NetworkError,
        TimeoutError,  # noqa: A004 - vibewithai's TimeoutError, not the builtin
    )
    from vibewithai.providers.http import raise_for_status

    index = 0
    try:
        with client.stream(
            "POST",
            url,
            json=dict(json_body),
            headers=dict(headers or {}),
            params=dict(params or {}),
        ) as response:
            if not response.is_success:
                # The body has not been read yet, and the error translator needs
                # it to produce a useful message.
                response.read()
                raise_for_status(response, provider)
            for frame in iter_sse(response):
                text = extract(frame)
                if text:
                    yield StreamChunk(text=text, index=index, provider=provider, model=model)
                    index += 1
    except httpx.TimeoutException as exc:
        raise TimeoutError(provider, client.timeout.read or 60.0) from exc
    except httpx.TransportError as exc:
        raise NetworkError(
            f"Could not reach provider {provider!r} while streaming: {exc}.",
            provider=provider,
            remediation="Check your network connection, proxy settings and the base URL.",
            cause=exc,
        ) from exc


def completion_from_chunks(
    chunks: Sequence[StreamChunk],
    *,
    provider: str,
    model: str,
    prompt_text: str = "",
) -> Completion:
    """Assemble a :class:`~vibewithai.providers.base.Completion` from a stream.

    Streams rarely carry usage, so it is estimated from the text. The estimate
    is marked by leaving ``finish_reason`` as ``"stream"``, which callers use to
    decide whether a reported cost is trustworthy.

    Args:
        chunks: Every chunk received, in order.
        provider: Provider that produced the stream.
        model: Model that produced the stream.
        prompt_text: The prompt, for estimating input tokens.

    Returns:
        The assembled completion.
    """
    from vibewithai.models import TokenUsage
    from vibewithai.providers.base import Completion as _Completion
    from vibewithai.utils.text import estimate_tokens

    text = "".join(chunk.text for chunk in chunks)
    return _Completion(
        text=text.strip(),
        provider=provider,
        model=model,
        usage=TokenUsage(
            prompt_tokens=estimate_tokens(prompt_text) if prompt_text else 0,
            completion_tokens=estimate_tokens(text, code=False),
        ),
        finish_reason="stream",
    )
