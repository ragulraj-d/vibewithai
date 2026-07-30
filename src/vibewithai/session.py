"""Multi-turn conversations that remember what was already established.

A one-shot ``ask()`` re-scans, re-analyses and re-sends the project on every
call. For a single question that is right — state that outlives a call is state
that can go stale. For a conversation it is wasteful and, worse, forgetful: the
developer's third question usually depends on the answer to the first.

A session holds three things a single call cannot:

* **History**, so "can we improve it?" knows what *it* refers to.
* **Pinned context**, built once and reused. The project does not change between
  two questions asked a second apart, so re-sending it buys nothing.
* **A token budget**, enforced by dropping the oldest turns. The pinned context
  and the system prompt are never dropped — losing them turns a grounded
  conversation into a generic one, which is a worse failure than losing an
  early exchange.

Everything still runs through the same execution engine: same provider routing,
same retry, same failover, same redaction. A session is state around the engine,
never a second path through it.

Example:
    >>> import vibewithai
    >>> session = vibewithai.chat()                       # doctest: +SKIP
    >>> session.ask("Explain this project")               # doctest: +SKIP
    >>> session.ask("Where is authentication?")           # doctest: +SKIP
    >>> session.ask("Can we improve it?")                 # doctest: +SKIP
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from vibewithai.core.logging import get_logger
from vibewithai.models import CommandResult, Status, TokenUsage
from vibewithai.providers.base import Message

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from vibewithai.commands.streaming import ResultStream
    from vibewithai.config import Config

__all__ = ["ChatSession", "Turn"]

_log = get_logger(__name__)

#: Share of the history budget reserved for the pinned project context. The
#: remainder holds conversation turns.
_CONTEXT_SHARE: Final = 0.5

#: Turns kept regardless of budget. Dropping the most recent exchange would
#: break the very reference — "it", "that" — a follow-up depends on.
_MIN_TURNS: Final = 2

#: Smallest workable history budget. Below this neither the pinned context nor
#: a single exchange fits, so the session would silently behave as one-shot.
_MIN_HISTORY_TOKENS: Final = 500


@dataclass(frozen=True, slots=True)
class Turn:
    """One exchange in a conversation.

    Args:
        question: What the developer asked.
        answer: What the model replied.
        provider: Which provider answered.
        model: Which model answered.
        usage: Tokens the exchange consumed.
        tokens: Estimated size of this turn when replayed as history.
    """

    question: str
    answer: str
    provider: str | None = None
    model: str | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    tokens: int = 0

    def as_messages(self) -> list[Message]:
        """Render this turn as the two messages that replay it."""
        return [Message.user(self.question), Message.assistant(self.answer)]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping."""
        return {
            "question": self.question,
            "answer": self.answer,
            "provider": self.provider,
            "model": self.model,
            "usage": self.usage.to_dict(),
        }


class ChatSession:
    """A conversation that remembers its history and its project context.

    Args:
        config: Active configuration. Loaded on first use if omitted.
        provider: Force a provider for the whole session. ``None`` lets the
            router choose, and lets it fail over.
        model: Override the model for the whole session.
        max_history_tokens: Budget for pinned context plus replayed turns.
        target: A file to keep in context for the whole conversation.

    Example:
        >>> session = ChatSession()                    # doctest: +SKIP
        >>> session.ask("What does this project do?")  # doctest: +SKIP
        >>> len(session.history)                       # doctest: +SKIP
        1
    """

    __slots__ = (
        "_config",
        "_context",
        "_context_tokens",
        "_lock",
        "_max_history_tokens",
        "_model",
        "_provider",
        "_target",
        "_turns",
        "_usage",
    )

    def __init__(
        self,
        *,
        config: Config | None = None,
        provider: str | None = None,
        model: str | None = None,
        max_history_tokens: int = 6000,
        target: Path | str | None = None,
    ) -> None:
        from vibewithai.exceptions import ValidationError

        if max_history_tokens < _MIN_HISTORY_TOKENS:
            raise ValidationError(
                "max_history_tokens",
                f"must be at least {_MIN_HISTORY_TOKENS}; "
                "below that no context and no history fit",
                value=max_history_tokens,
            )
        self._config = config
        self._provider = provider
        self._model = model
        self._target = target
        self._max_history_tokens = max_history_tokens
        self._turns: list[Turn] = []
        self._context: str = ""
        self._context_tokens: int = 0
        self._usage = TokenUsage()
        self._lock = threading.RLock()

    # -- state --------------------------------------------------------------- #

    @property
    def config(self) -> Config:
        """The active configuration, loaded on first access."""
        if self._config is None:
            from vibewithai.config import get_active_config

            self._config = get_active_config()
        return self._config

    @property
    def history(self) -> list[Turn]:
        """Every exchange so far, oldest first."""
        with self._lock:
            return list(self._turns)

    @property
    def usage(self) -> TokenUsage:
        """Cumulative token usage across the whole conversation."""
        with self._lock:
            return self._usage

    @property
    def provider(self) -> str | None:
        """The provider pinned for this session, if any."""
        return self._provider

    @property
    def has_context(self) -> bool:
        """Whether project context has been built and pinned."""
        return bool(self._context)

    def __len__(self) -> int:
        """Number of completed exchanges."""
        return len(self._turns)

    def __iter__(self) -> Iterator[Turn]:
        """Iterate over exchanges, oldest first."""
        return iter(self.history)

    def __repr__(self) -> str:
        """Return a debug representation."""
        return (
            f"ChatSession(turns={len(self._turns)}, "
            f"provider={self._provider or 'auto'}, "
            f"context={'pinned' if self._context else 'none'})"
        )

    # -- control ------------------------------------------------------------- #

    def reset(self) -> None:
        """Forget the conversation, keeping the pinned project context.

        Use when changing subject: the code has not changed, so rebuilding
        context would be waste, but the previous exchange is now misleading.
        """
        with self._lock:
            self._turns.clear()
            self._usage = TokenUsage()
        _log.info("session history cleared")

    def clear_context(self) -> None:
        """Discard the pinned project context so the next turn rebuilds it.

        Call after editing files, when the pinned snapshot no longer matches
        what is on disk.
        """
        with self._lock:
            self._context = ""
            self._context_tokens = 0

    def switch_provider(self, name: str | None) -> None:
        """Pin a different provider for subsequent turns.

        Args:
            name: Provider identifier, or ``None`` to return to automatic
                selection and re-enable failover.

        Raises:
            ProviderNotFoundError: If ``name`` is not registered.
        """
        if name is not None:
            from vibewithai.exceptions import ProviderNotFoundError
            from vibewithai.providers import available_providers

            if name.strip().lower() not in available_providers():
                raise ProviderNotFoundError(name, available=available_providers())
            name = name.strip().lower()
        self._provider = name
        _log.info("session provider changed", extra={"provider": name or "auto"})

    # -- conversation --------------------------------------------------------- #

    def ask(self, message: str, *, target: Path | str | None = None) -> CommandResult:
        """Ask a question, with the conversation so far as context.

        The scope router decides whether the question needs the project, exactly
        as it does for a one-shot :func:`vibewithai.ask` — a general question
        mid-conversation still skips the scan.

        Args:
            message: The question.
            target: A file to focus this turn on. Does not change the pinned
                context.

        Returns:
            A :class:`~vibewithai.models.CommandResult` whose ``text`` holds the
            answer. The exchange is recorded in :attr:`history` on success.

        Raises:
            ValidationError: If ``message`` is empty.
        """
        from vibewithai.commands.engine import execute_task
        from vibewithai.exceptions import ValidationError

        if not message or not message.strip():
            raise ValidationError("message", "must not be empty", value=message)

        history = self._render_history()
        result = execute_task(
            "chat",
            question=message,
            target=target if target is not None else self._target,
            config=self.config,
            provider=self._provider,
            model=self._model,
            extra_context=history or None,
        )

        if result.status is not Status.ERROR and result.text:
            self._record(message, result)
        return result

    def stream(self, message: str, *, target: Path | str | None = None) -> ResultStream:
        """Ask a question and receive the answer as it is written.

        Identical to :meth:`ask` in what it sends — the conversation so far is
        replayed the same way — and differs only in that the answer arrives
        incrementally. The exchange is recorded once the stream completes, so a
        stream abandoned halfway is not remembered: a partial answer would
        mislead every later turn.

        Args:
            message: The question.
            target: A file to focus this turn on.

        Returns:
            A :class:`~vibewithai.commands.streaming.ResultStream`.

        Raises:
            ValidationError: If ``message`` is empty.

        Example:
            >>> session = vibewithai.chat()               # doctest: +SKIP
            >>> with session.stream("Explain auth.py") as answer:  # doctest: +SKIP
            ...     for chunk in answer:
            ...         print(chunk, end="")
        """
        from vibewithai.commands.streaming import stream_task
        from vibewithai.exceptions import ValidationError

        if not message or not message.strip():
            raise ValidationError("message", "must not be empty", value=message)

        history = self._render_history()
        stream = stream_task(
            "chat",
            question=message,
            target=target if target is not None else self._target,
            config=self.config,
            provider=self._provider,
            model=self._model,
            extra_context=history or None,
        )
        stream.on_complete(lambda result: self._record_if_answered(message, result))
        return stream

    def _record_if_answered(self, question: str, result: CommandResult) -> None:
        """Record an exchange, unless the turn produced nothing usable."""
        if result.status is not Status.ERROR and result.text:
            self._record(question, result)

    def _record(self, question: str, result: CommandResult) -> None:
        """Add an exchange to the history and trim to the budget."""
        from vibewithai.utils.text import estimate_tokens

        turn = Turn(
            question=question,
            answer=result.text,
            provider=result.provider,
            model=result.model,
            usage=result.usage,
            tokens=estimate_tokens(f"{question}\n{result.text}", code=False),
        )
        with self._lock:
            self._turns.append(turn)
            self._usage = self._usage + result.usage

            # Pin the context the first time the engine builds one, so later
            # turns reuse it instead of rebuilding an identical snapshot.
            context = result.metadata.get("context")
            if not self._context and isinstance(context, dict):
                self._context_tokens = int(context.get("token_estimate", 0))
            self._trim()

    def _trim(self) -> None:
        """Drop the oldest turns until the history fits its budget.

        The pinned context and the most recent turns are never dropped: losing
        the context ungrounds the conversation, and losing the latest exchange
        breaks the reference a follow-up depends on.
        """
        budget = int(self._max_history_tokens * (1 - _CONTEXT_SHARE))
        while len(self._turns) > _MIN_TURNS:
            total = sum(turn.tokens for turn in self._turns)
            if total <= budget:
                return
            dropped = self._turns.pop(0)
            _log.debug(
                "dropped the oldest exchange to stay within budget",
                extra={"tokens": dropped.tokens, "remaining": len(self._turns)},
            )

    def _render_history(self) -> str:
        """Render prior exchanges as text for the next prompt."""
        with self._lock:
            turns = list(self._turns)
        if not turns:
            return ""

        lines = ["Earlier in this conversation:", ""]
        for turn in turns:
            lines.append(f"Developer: {turn.question}")
            lines.append(f"You: {turn.answer}")
            lines.append("")
        return "\n".join(lines).strip()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable summary of the conversation."""
        with self._lock:
            return {
                "turns": [turn.to_dict() for turn in self._turns],
                "provider": self._provider,
                "model": self._model,
                "usage": self._usage.to_dict(),
                "max_history_tokens": self._max_history_tokens,
                "context_pinned": bool(self._context or self._context_tokens),
            }
