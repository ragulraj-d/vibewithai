"""Live terminal feedback, driven by engine events.

Lives outside :mod:`vibewithai.reports` because it depends on ``rich``'s
progress machinery and on a live terminal, neither of which a JSON or SARIF
renderer needs. It subscribes to the event bus like any other sink: the engine
has no idea this exists.

Two guards keep it from corrupting output:

* It writes to **stderr**, so machine-readable output on stdout is untouched.
* It disables itself when stderr is not a terminal, so CI logs do not fill with
  spinner escape codes.

Both matter — this project has already shipped one bug where progress rendering
corrupted piped JSON.
"""

from __future__ import annotations

import sys
from typing import IO, TYPE_CHECKING

from vibewithai.events import Event, EventKind, EventSink

if TYPE_CHECKING:
    from types import TracebackType

    from rich.console import Console
    from rich.status import Status

__all__ = ["RichProgressSink", "live_progress"]

#: Human-readable label for each span-opening event.
_LABELS: dict[EventKind, str] = {
    EventKind.SCAN_START: "Scanning project",
    EventKind.ANALYSIS_START: "Analysing",
    EventKind.AI_START: "Asking the model",
}


class RichProgressSink:
    """Renders engine events as a live status line.

    Args:
        console: Destination console. Defaults to one bound to stderr.
        enabled: Force on or off. ``None`` enables only when stderr is a TTY.

    Example:
        >>> sink = RichProgressSink(enabled=False)
        >>> sink.emit(Event(EventKind.SCAN_START, "check"))
    """

    __slots__ = ("_console", "_current", "_enabled", "_status")

    def __init__(
        self,
        console: Console | None = None,
        *,
        enabled: bool | None = None,
        stream: IO[str] | None = None,
    ) -> None:
        from rich.console import Console as _Console

        target = stream if stream is not None else sys.stderr
        self._console = console if console is not None else _Console(file=target, stderr=True)
        self._enabled = self._console.is_terminal if enabled is None else enabled
        self._status: Status | None = None
        self._current: str = ""

    def emit(self, event: Event) -> None:
        """Update the status line from an event.

        Args:
            event: The event to render. Unrecognised kinds are ignored, so a
                future event kind cannot break an older sink.
        """
        if not self._enabled:
            return

        if event.kind in _LABELS:
            self._show(_LABELS[event.kind])
        elif event.kind is EventKind.SCAN_END:
            files = event.detail.get("files")
            self._show(f"Analysing {files} files" if files else "Analysing")
        elif event.kind is EventKind.FALLBACK:
            to = event.detail.get("to_provider")
            self._note(
                f"[yellow]{event.detail.get('from_provider')} unavailable"
                f"[/] → switching to [bold]{to}[/]"
            )
        elif event.kind is EventKind.RETRY:
            self._note(f"[dim]retrying ({event.detail.get('attempt')}/{event.detail.get('of')})[/]")
        elif event.kind is EventKind.COMMAND_END:
            self.close()

    def _show(self, message: str) -> None:
        """Replace the status line, starting one if needed."""
        if message == self._current:
            return
        self._current = message
        if self._status is None:
            self._status = self._console.status(message, spinner="dots")
            self._status.__enter__()
        else:
            self._status.update(message)

    def _note(self, message: str) -> None:
        """Print a line above the status, without disturbing it."""
        self._console.print(message)

    def close(self) -> None:
        """Stop the status line. Safe to call more than once."""
        if self._status is not None:
            self._status.__exit__(None, None, None)
            self._status = None
            self._current = ""

    def __repr__(self) -> str:
        """Return a debug representation."""
        return f"RichProgressSink(enabled={self._enabled})"


class live_progress:  # noqa: N801 - context managers read better in lowercase
    """Show live progress for the duration of a block.

    Subscribes a :class:`RichProgressSink` to the process-wide bus and removes
    it on exit, so progress never leaks into a later command.

    Args:
        enabled: Force on or off. ``None`` enables only on a TTY.

    Example:
        >>> with live_progress(enabled=False):
        ...     pass
    """

    __slots__ = ("_enabled", "_handle", "_sink")

    def __init__(self, *, enabled: bool | None = None) -> None:
        self._enabled = enabled
        self._sink: RichProgressSink | None = None
        self._handle: EventSink | None = None

    def __enter__(self) -> RichProgressSink | None:
        """Subscribe the sink, unless progress is disabled."""
        from vibewithai.events import get_event_bus

        sink = RichProgressSink(enabled=self._enabled)
        if not sink._enabled:  # noqa: SLF001 - same module, deliberate
            return None
        self._sink = sink
        self._handle = get_event_bus().subscribe(sink)
        return sink

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop the status line and unsubscribe, even if the block raised."""
        from vibewithai.events import get_event_bus

        if self._sink is not None:
            self._sink.close()
        if self._handle is not None:
            get_event_bus().unsubscribe(self._handle)
        self._sink = None
        self._handle = None
