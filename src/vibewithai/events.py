"""Observability as a stream of events the engine emits and others render.

The engine must never format output. A CLI wants progress bars, a CI job wants
JSON lines, an APM wants spans, and a Jupyter notebook wants nothing at all —
none of which the engine can know about. It emits facts; sinks decide what they
mean.

This is one mechanism rather than two. Progress reporting and telemetry are the
same stream at different verbosity, so a caller wiring up OpenTelemetry and a
caller drawing a spinner subscribe to the same events.

Safety
------
Every event is redacted before dispatch. A sink is arbitrary third-party code —
it may log to disk, ship to a vendor, or print to a terminal someone is sharing
— so an unredacted credential reaching one would be a leak with no bound on its
blast radius. Redaction happens once, in :meth:`EventBus.emit`, so a sink cannot
opt out of it.

A sink that raises is disabled rather than allowed to break the command. Losing
telemetry is a nuisance; losing the analysis is not.

Example:
    >>> from vibewithai.events import EventBus, EventKind, CallbackSink
    >>> seen = []
    >>> bus = EventBus()
    >>> bus.subscribe(CallbackSink(lambda e: seen.append(e.kind)))
    >>> bus.emit(EventKind.COMMAND_START, command="check")
    >>> seen
    [<EventKind.COMMAND_START: 'command_start'>]
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import IO, TYPE_CHECKING, Any, Protocol, runtime_checkable

from vibewithai.core.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "CallbackSink",
    "Event",
    "EventBus",
    "EventKind",
    "EventSink",
    "JSONSink",
    "NullSink",
    "get_event_bus",
    "subscribe",
]

_log = get_logger(__name__)


class EventKind(StrEnum):
    """Something the engine did, worth telling an observer about.

    Kinds are stable across releases: a sink written today keeps working. New
    kinds may be added, so a sink should ignore ones it does not recognise
    rather than assume the set is closed.

    Attributes:
        COMMAND_START: A command began.
        COMMAND_END: A command finished, successfully or not.
        SCOPE_RESOLVED: The scope router decided what the request needs to see.
        SCAN_START: The project scan began.
        SCAN_END: The project scan finished.
        ANALYSIS_START: Static analysis began.
        ANALYSIS_END: Static analysis finished.
        CACHE_HIT: A cached value was reused.
        CACHE_MISS: A cached value was absent and had to be computed.
        CONTEXT_BUILT: A prompt context was assembled.
        AI_START: A provider call began.
        AI_END: A provider call returned.
        RETRY: A transient failure is being retried.
        FALLBACK: The active provider was replaced by another.
        WARNING: A non-fatal problem worth surfacing.
    """

    COMMAND_START = "command_start"
    COMMAND_END = "command_end"
    SCOPE_RESOLVED = "scope_resolved"
    SCAN_START = "scan_start"
    SCAN_END = "scan_end"
    ANALYSIS_START = "analysis_start"
    ANALYSIS_END = "analysis_end"
    CACHE_HIT = "cache_hit"
    CACHE_MISS = "cache_miss"
    CONTEXT_BUILT = "context_built"
    AI_START = "ai_start"
    AI_END = "ai_end"
    RETRY = "retry"
    FALLBACK = "fallback"
    WARNING = "warning"

    @property
    def is_start(self) -> bool:
        """Whether this kind opens a span that a matching end will close."""
        return self.value.endswith("_start")

    @property
    def is_end(self) -> bool:
        """Whether this kind closes a span."""
        return self.value.endswith("_end")


@dataclass(frozen=True, slots=True)
class Event:
    """One thing that happened, with the detail an observer might want.

    Args:
        kind: What happened.
        command: The command that was running.
        detail: Structured facts about the event. Already redacted — see the
            module docstring.
        timestamp: Monotonic seconds, from :func:`time.perf_counter`. Monotonic
            rather than wall-clock so a system clock adjustment mid-run cannot
            produce a negative duration.
    """

    kind: EventKind
    command: str
    detail: Mapping[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.perf_counter)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping."""
        return {
            "kind": self.kind.value,
            "command": self.command,
            "timestamp": round(self.timestamp, 6),
            **dict(self.detail),
        }

    def __str__(self) -> str:
        """Render a compact single line, for debugging."""
        extra = " ".join(f"{k}={v}" for k, v in self.detail.items())
        return f"{self.kind.value} {self.command}" + (f" [{extra}]" if extra else "")


@runtime_checkable
class EventSink(Protocol):
    """Something that consumes events.

    Implementations must be cheap and must not raise: a sink runs inside the
    command's hot path. One that raises is disabled for the rest of the process
    rather than allowed to fail the command.
    """

    def emit(self, event: Event) -> None:
        """Handle one event."""
        ...


class NullSink:
    """Discards events.

    The default, so the engine can emit unconditionally without a branch at
    every call site (Null Object pattern).
    """

    def emit(self, event: Event) -> None:  # noqa: ARG002
        """Discard the event."""
        return

    def __repr__(self) -> str:
        """Return a debug representation."""
        return "NullSink()"


class CallbackSink:
    """Forwards events to a plain function.

    The simplest way to integrate an external system — OpenTelemetry,
    Prometheus, a progress widget — without implementing a class.

    Args:
        callback: Called once per event.
        kinds: Restrict to these kinds. ``None`` receives everything.

    Example:
        >>> sink = CallbackSink(print, kinds={EventKind.FALLBACK})
        >>> isinstance(sink, EventSink)
        True
    """

    __slots__ = ("_callback", "_kinds")

    def __init__(
        self,
        callback: Callable[[Event], None],
        *,
        kinds: set[EventKind] | None = None,
    ) -> None:
        self._callback = callback
        self._kinds = kinds

    def emit(self, event: Event) -> None:
        """Forward the event when it matches the filter."""
        if self._kinds is None or event.kind in self._kinds:
            self._callback(event)

    def __repr__(self) -> str:
        """Return a debug representation."""
        return f"CallbackSink({getattr(self._callback, '__name__', 'callable')})"


class JSONSink:
    """Writes one JSON object per line.

    Suitable for CI logs and anything that ingests JSON Lines. Writes to stderr
    by default so machine-readable command output on stdout stays uncontaminated
    — the same discipline the renderers follow.

    Args:
        stream: Destination. Defaults to :data:`sys.stderr`.
    """

    __slots__ = ("_stream",)

    def __init__(self, stream: IO[str] | None = None) -> None:
        import sys

        self._stream = stream if stream is not None else sys.stderr

    def emit(self, event: Event) -> None:
        """Write the event as a JSON line."""
        import json

        self._stream.write(json.dumps(event.to_dict(), default=str) + "\n")
        self._stream.flush()

    def __repr__(self) -> str:
        """Return a debug representation."""
        return "JSONSink()"


class EventBus:
    """Fans events out to subscribed sinks.

    Thread-safe: analysis runs across a thread pool, so events can be emitted
    concurrently.
    """

    __slots__ = ("_disabled", "_lock", "_sinks")

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sinks: list[EventSink] = []
        self._disabled: set[int] = set()

    def subscribe(self, sink: EventSink | Callable[[Event], None]) -> EventSink:
        """Register a sink, or a plain callable.

        A bare function is wrapped rather than rejected, so that this method and
        the module-level :func:`subscribe` accept the same things. They did not,
        and a callable passed here was appended raw and then failed on its first
        event — which the bus dutifully caught and reported as a broken sink,
        making the mistake look like the sink's fault.

        Args:
            sink: An :class:`EventSink`, or a callable taking one :class:`Event`.

        Returns:
            The registered sink, so it can be captured for later removal. Not
            necessarily the object passed in — a wrapped callable is a new
            object, and unsubscribing needs this one.
        """
        resolved = sink if isinstance(sink, EventSink) else CallbackSink(sink)
        with self._lock:
            self._sinks.append(resolved)
        return resolved

    def unsubscribe(self, sink: EventSink) -> bool:
        """Remove a sink.

        Args:
            sink: The sink to remove.

        Returns:
            Whether it was registered.
        """
        with self._lock:
            if sink not in self._sinks:
                return False
            self._sinks.remove(sink)
            self._disabled.discard(id(sink))
            return True

    def clear(self) -> None:
        """Remove every sink."""
        with self._lock:
            self._sinks.clear()
            self._disabled.clear()

    @property
    def active(self) -> bool:
        """Whether any sink is listening.

        Call sites check this before assembling expensive detail, so a run with
        no observers pays almost nothing.
        """
        with self._lock:
            return bool(self._sinks) and len(self._disabled) < len(self._sinks)

    def emit(self, kind: EventKind, command: str = "", /, **detail: Any) -> Event | None:
        """Redact, then dispatch an event to every subscribed sink.

        Args:
            kind: What happened.
            command: The command that was running.
            **detail: Structured facts. Redacted before dispatch, so a caller
                cannot accidentally hand a credential to a third-party sink.

        Returns:
            The dispatched event, or ``None`` when no sink is listening.
        """
        with self._lock:
            sinks = list(self._sinks)
        if not sinks:
            return None

        from vibewithai.core.logging import redact_value

        safe = {key: redact_value(key, value) for key, value in detail.items()}
        event = Event(kind=kind, command=command, detail=safe)

        for sink in sinks:
            if id(sink) in self._disabled:
                continue
            try:
                sink.emit(event)
            except Exception as exc:
                # Disable rather than propagate. Losing telemetry is a nuisance;
                # losing the analysis because a dashboard was down is not.
                self._disabled.add(id(sink))
                _log.warning(
                    "event sink failed and was disabled",
                    extra={"sink": repr(sink), "error": str(exc)},
                )
        return event

    def span(self, kind: EventKind, command: str = "", /, **detail: Any) -> _Span:
        """Emit a start event now and the matching end event on exit.

        Args:
            kind: The ``*_START`` kind opening the span.
            command: The command that is running.
            **detail: Facts attached to the start event.

        Returns:
            A context manager that emits the paired end event, carrying the
            elapsed duration.

        Example:
            >>> bus = EventBus()
            >>> with bus.span(EventKind.SCAN_START, "check"):
            ...     pass
        """
        return _Span(self, kind, command, detail)

    def __repr__(self) -> str:
        """Return a debug representation."""
        with self._lock:
            return f"EventBus(sinks={len(self._sinks)})"


class _Span:
    """Emits a start event on entry and its paired end event on exit."""

    __slots__ = ("_bus", "_command", "_detail", "_kind", "_started")

    def __init__(
        self, bus: EventBus, kind: EventKind, command: str, detail: Mapping[str, Any]
    ) -> None:
        self._bus = bus
        self._kind = kind
        self._command = command
        self._detail = dict(detail)
        self._started = 0.0

    def __enter__(self) -> _Span:
        """Emit the start event."""
        self._started = time.perf_counter()
        self._bus.emit(self._kind, self._command, **self._detail)
        return self

    def __exit__(self, *_exc: object) -> None:
        """Emit the paired end event with the elapsed duration."""
        end = _END_FOR.get(self._kind)
        if end is not None:
            self._bus.emit(
                end,
                self._command,
                duration=round(time.perf_counter() - self._started, 4),
                **self._detail,
            )

    def update(self, **detail: Any) -> None:
        """Add detail to be included on the end event.

        Args:
            **detail: Facts discovered during the span, such as a file count.
        """
        self._detail.update(detail)


#: Which end kind closes each start kind.
_END_FOR: dict[EventKind, EventKind] = {
    EventKind.COMMAND_START: EventKind.COMMAND_END,
    EventKind.SCAN_START: EventKind.SCAN_END,
    EventKind.ANALYSIS_START: EventKind.ANALYSIS_END,
    EventKind.AI_START: EventKind.AI_END,
}


# --------------------------------------------------------------------------- #
# Process-wide bus
# --------------------------------------------------------------------------- #

_bus = EventBus()


def get_event_bus() -> EventBus:
    """Return the process-wide event bus."""
    return _bus


def subscribe(sink: EventSink | Callable[[Event], None]) -> EventSink:
    """Subscribe a sink, or a plain function, to the process-wide bus.

    Args:
        sink: An :class:`EventSink`, or a callable taking one :class:`Event`.

    Returns:
        The registered sink, for later removal with
        :meth:`EventBus.unsubscribe`.

    Example:
        >>> handle = subscribe(lambda event: None)
        >>> get_event_bus().unsubscribe(handle)
        True
    """
    return _bus.subscribe(sink)


def reset_event_bus() -> None:
    """Remove every sink from the process-wide bus. Used by tests."""
    _bus.clear()


def collect(kinds: set[EventKind] | None = None) -> _Collector:
    """Return a context manager that captures events for inspection.

    Args:
        kinds: Restrict to these kinds. ``None`` captures everything.

    Returns:
        A context manager yielding the list events accumulate into.

    Example:
        >>> with collect() as captured:
        ...     get_event_bus().emit(EventKind.WARNING, "check", note="x")
        >>> [e.kind for e in captured]
        [<EventKind.WARNING: 'warning'>]
    """
    return _Collector(kinds)


class _Collector:
    """Captures events emitted inside a block."""

    __slots__ = ("_events", "_kinds", "_sink")

    def __init__(self, kinds: set[EventKind] | None) -> None:
        self._kinds = kinds
        self._events: list[Event] = []
        self._sink: EventSink | None = None

    def __enter__(self) -> list[Event]:
        """Subscribe and return the list events accumulate into."""
        self._sink = _bus.subscribe(CallbackSink(self._events.append, kinds=self._kinds))
        return self._events

    def __exit__(self, *_exc: object) -> None:
        """Unsubscribe."""
        if self._sink is not None:
            _bus.unsubscribe(self._sink)

    def __iter__(self) -> Iterator[Event]:
        """Iterate over captured events."""
        return iter(self._events)
