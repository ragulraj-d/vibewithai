"""Streaming entry point, built on the same pipeline as every other command.

Scope routing, scanning, analysis, context building, provider selection, retry
and failover are the engine's, unchanged and uncopied. The only thing that
differs is the provider call: :meth:`Provider.stream` instead of
:meth:`Provider.chat`, and a Markdown envelope instead of a JSON one, because a
partially received JSON object cannot be shown to anybody.

Two consequences follow, and both are deliberate:

* **A streamed answer has no structured findings.** Streaming and structure are
  mutually exclusive at the wire level. The capability registry marks which
  tasks may stream; asking to stream anything else is refused rather than
  silently downgraded.
* **A streamed answer is not cached.** The engine caches the model's response
  text, and the text here is prose rather than the schema the non-streaming
  path stores under the same prompt. Sharing a cache between the two would let
  a streamed call poison a structured one.

Example:
    >>> import vibewithai
    >>> with vibewithai.stream("What does this project do?") as stream:  # doctest: +SKIP
    ...     for chunk in stream:
    ...         print(chunk, end="", flush=True)
    >>> stream.result.ok                                                 # doctest: +SKIP
    True
"""

from __future__ import annotations

from itertools import islice
from typing import TYPE_CHECKING, Any, cast

from vibewithai.commands.engine import (
    PreparedPrompt,
    build_prompt_for_stream,
    finish_stream,
)
from vibewithai.core.logging import get_logger, log_context
from vibewithai.events import EventKind, get_event_bus
from vibewithai.exceptions import VibeError
from vibewithai.models import CommandResult, Status, result_timer
from vibewithai.providers.streaming import StreamChunk

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path
    from types import TracebackType
    from typing import Self

    from vibewithai.config import Config
    from vibewithai.providers.base import Message, Provider
    from vibewithai.providers.streaming import StreamingProvider

__all__ = ["ResultStream", "stream_task"]

_log = get_logger(__name__)


class ResultStream:
    """An answer arriving in pieces, with the finished result available after.

    Iterate to consume the answer as it is generated; read :attr:`result`
    afterwards for the same :class:`~vibewithai.models.CommandResult` a
    non-streaming call would have returned.

    Use it as a context manager. Leaving the block closes the underlying HTTP
    response, which matters when a caller stops reading early — an abandoned
    generator would otherwise hold the connection until it was collected.

    Args:
        chunks: The underlying chunk generator.
        result: Result to populate as the stream completes.

    Example:
        >>> with vibewithai.stream("Explain auth.py") as answer:  # doctest: +SKIP
        ...     for chunk in answer:
        ...         print(chunk, end="")
    """

    __slots__ = ("_chunks", "_closed", "_done", "_parts", "_result", "_started")

    def __init__(self, chunks: Iterator[StreamChunk], result: CommandResult) -> None:
        self._chunks = chunks
        self._result = result
        self._parts: list[str] = []
        self._started = False
        self._closed = False
        self._done: list[Callable[[CommandResult], None]] = []

    def on_complete(self, callback: Callable[[CommandResult], None]) -> Self:
        """Register a callback to run once the stream is fully consumed.

        Not called for a stream that was abandoned partway, which is what lets
        a session record only complete exchanges.

        Args:
            callback: Receives the finished result.

        Returns:
            This stream, for chaining.
        """
        self._done.append(callback)
        return self

    @property
    def result(self) -> CommandResult:
        """The finished result.

        Complete only once the stream is exhausted. Reading it earlier returns
        the partial result assembled so far rather than raising, so a caller who
        stopped early can still inspect what arrived.
        """
        return self._result

    @property
    def text(self) -> str:
        """Everything received so far, joined."""
        return "".join(self._parts)

    def __iter__(self) -> Iterator[StreamChunk]:
        """Yield chunks as they arrive, accumulating them for :attr:`text`."""
        if self._started:
            raise RuntimeError(
                "This stream has already been consumed. Read `.text` or "
                "`.result` for what it produced."
            )
        self._started = True
        for chunk in self._chunks:
            self._parts.append(chunk.text)
            yield chunk
        self._closed = True
        self._notify()

    def collect(self) -> CommandResult:
        """Consume the whole stream and return the finished result.

        The escape hatch for a caller who wanted streaming for its progress
        events rather than for incremental display.
        """
        for _ in self:
            pass
        return self._result

    def _notify(self) -> None:
        """Run the completion callbacks, exactly once.

        A callback that raises must not turn a delivered answer into a failure:
        the developer has already read the text, so the answer succeeded.
        """
        callbacks, self._done = self._done, []
        for callback in callbacks:
            try:
                callback(self._result)
            except Exception as exc:  # pragma: no cover - defensive
                _log.warning("stream completion callback failed", extra={"error": str(exc)})

    def close(self) -> None:
        """Stop the stream and release the connection."""
        if not self._closed:
            self._closed = True
            self._chunks.close() if hasattr(self._chunks, "close") else None

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the stream, whether it was fully consumed or abandoned."""
        self.close()

    def __repr__(self) -> str:
        """Return a debug representation."""
        state = "closed" if self._closed else ("open" if self._started else "pending")
        return f"ResultStream(command={self._result.command!r}, state={state})"


def stream_task(
    name: str,
    *,
    question: str | None = None,
    target: Path | str | None = None,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
    extra_context: str | None = None,
) -> ResultStream:
    """Run a prose task, returning its answer as a stream.

    Args:
        name: Task name. Must declare the ``streaming`` capability.
        question: The developer's question.
        target: File to focus on.
        config: Active configuration. Loaded if omitted.
        provider: Force a specific provider.
        model: Override the model.
        temperature: Override sampling temperature.
        extra_context: Additional text, such as a stack trace.

    Returns:
        A :class:`ResultStream`. Nothing has been sent yet — the request is made
        on first iteration, so a caller may construct one and discard it freely.

    Raises:
        ValidationError: If the task does not support streaming.
        TaskNotFoundError: If ``name`` is not a registered task.
    """
    from vibewithai.exceptions import ValidationError
    from vibewithai.prompts import task_for

    spec = task_for(name)
    if not spec.capabilities.supports_streaming:
        raise ValidationError(
            "name",
            (
                f"task {name!r} cannot stream: it returns structured findings, "
                f"and half a JSON object is not showable. Use vibewithai.{name}()."
            ),
            value=name,
        )

    result = CommandResult(command=name)
    return ResultStream(
        _generate(
            name,
            result,
            question=question,
            target=target,
            config=config,
            provider=provider,
            model=model,
            temperature=temperature,
            extra_context=extra_context,
        ),
        result,
    )


def _generate(
    name: str,
    result: CommandResult,
    *,
    question: str | None,
    target: Path | str | None,
    config: Config | None,
    provider: str | None,
    model: str | None,
    temperature: float | None,
    extra_context: str | None,
) -> Iterator[StreamChunk]:
    """Run the pipeline lazily and yield the model's output as it arrives.

    Failures are turned into an errored result and end the stream rather than
    propagating, matching :func:`~vibewithai.commands.engine.execute_task`: a
    caller inspects ``result.error`` instead of wrapping the loop in ``try``.
    """
    bus = get_event_bus()
    chunks: list[StreamChunk] = []
    with (
        result_timer() as timer,
        log_context(command=name),
        bus.span(EventKind.COMMAND_START, name, streaming=True),
    ):
        try:
            prepared = build_prompt_for_stream(
                name,
                result,
                question=question,
                target=target,
                config=config,
                extra_context=extra_context,
            )
            with bus.span(
                EventKind.AI_START, name, provider=provider or "auto", streaming=True
            ) as span:
                for chunk in _invoke_stream(
                    prepared,
                    provider=provider,
                    model=model,
                    temperature=temperature,
                ):
                    chunks.append(chunk)
                    yield chunk
                span.update(chunks=len(chunks))
            finish_stream(result, chunks, prepared)
        except VibeError as exc:
            _log.error("stream failed", extra={"error": exc.code, "detail": exc.message})
            _fail(result, CommandResult.from_error(name, exc))
        except Exception as exc:  # pragma: no cover - defensive, matches execute_task
            _log.exception("unexpected stream failure")
            _fail(result, CommandResult.from_error(name, exc))
    timer.apply(result)


def _fail(result: CommandResult, errored: CommandResult) -> None:
    """Copy an errored result onto the one the caller already holds.

    The caller was handed ``result`` before the request was made, so it must be
    mutated in place — replacing the object would leave them holding an empty
    one.
    """
    result.status = Status.ERROR
    result.summary = errored.summary
    result.error = errored.error


def _invoke_stream(
    prepared: PreparedPrompt,
    *,
    provider: str | None,
    model: str | None,
    temperature: float | None,
) -> Iterator[StreamChunk]:
    """Open a stream against the best available provider and yield its chunks.

    Failover happens only before the first chunk. Once text has reached the
    developer, switching providers would replay content they have already read,
    so a mid-stream failure is raised rather than retried — the loss is visible
    and correctable, where silent duplication would not be.

    A provider that does not implement streaming is not an error: its ordinary
    response is delivered as a single chunk, so a caller's loop works
    identically against every backend.

    Args:
        prepared: The rendered prompt and its task, from the engine.
        provider: Force a specific provider, disabling failover.
        model: Override the model.
        temperature: Override sampling temperature.

    Yields:
        Chunks of new text, in order.
    """
    from vibewithai.auth import get_auth_manager
    from vibewithai.providers.base import Message

    manager = get_auth_manager()
    messages = [Message.system(prepared.system), Message.user(prepared.user)]

    def open_stream(instance: Provider) -> tuple[Iterator[StreamChunk], list[StreamChunk]]:
        """Start a stream and pull its first chunk, proving the provider works."""
        return _start(instance, messages, prepared, model=model, temperature=temperature)

    # `execute` retries and falls back; because the operation pulls the first
    # chunk before returning, a provider that fails to start is replaced rather
    # than surfaced.
    if provider:
        chunks, first = open_stream(manager.provider(provider))
    else:
        chunks, first = manager.execute(open_stream, label=f"{prepared.spec.name}:stream")

    yield from first
    yield from chunks


def _start(
    instance: Provider,
    messages: list[Message],
    prepared: PreparedPrompt,
    *,
    model: str | None,
    temperature: float | None,
) -> tuple[Iterator[StreamChunk], list[StreamChunk]]:
    """Begin a response and return the remainder plus whatever arrived first.

    Args:
        instance: The provider to call.
        messages: The rendered conversation.
        prepared: The prepared prompt, annotated with the provider and model.
        model: Override the model.
        temperature: Override sampling temperature.

    Returns:
        ``(remaining_chunks, first_chunks)``. The first chunks are returned
        separately because pulling them is what proves the provider is working.
    """
    from vibewithai.providers.streaming import supports_streaming

    settings = prepared.config.provider_settings(instance.name)
    options: dict[str, Any] = {
        "model": model or settings.model,
        "temperature": prepared.spec.temperature if temperature is None else temperature,
        "max_output_tokens": min(prepared.spec.max_output_tokens, settings.max_output_tokens),
    }
    prepared.provider_name = instance.name

    if not supports_streaming(instance):
        _log.info(
            "provider cannot stream; delivering the response in one piece",
            extra={"provider": instance.name},
        )
        completion = instance.chat(messages, **options)
        prepared.model_name = completion.model
        prepared.usage = completion.usage
        whole = StreamChunk(
            text=completion.text, provider=completion.provider, model=completion.model
        )
        return iter(()), [whole]

    streamer = cast("StreamingProvider", instance)
    prepared.model_name = str(options["model"] or getattr(instance, "model", ""))
    chunks = streamer.stream(messages, **options)
    # Pulling one chunk forces the request to be sent and its status checked,
    # which is what turns a lazy generator into a testable success or failure.
    return chunks, list(islice(chunks, 1))
