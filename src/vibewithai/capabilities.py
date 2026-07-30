"""What a task can do, expressed as data rather than as branching.

The execution engine serves every command. Historically it asked each task a set
of ad-hoc questions — ``spec.assessment``, ``spec.needs_ai``,
``spec.produces_artifacts`` — and branched on the answers. That works until the
fifth such flag, at which point the engine encodes a growing matrix of
command-specific behaviour and adding a command means editing the engine.

A capability set inverts that. A task *declares* what it supports; the engine
*asks*. Adding a command becomes a table entry, and the engine never learns a
command's name.

Example:
    >>> caps = Capabilities.of(Capability.PROJECT, Capability.AI, Capability.VERDICT)
    >>> Capability.VERDICT in caps
    True
    >>> caps.supports_streaming
    False
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from enum import StrEnum
from typing import Final

__all__ = ["Capabilities", "Capability", "ProviderPolicy", "ScopePolicy"]


class Capability(StrEnum):
    """A behaviour a task supports.

    Attributes:
        PROJECT: Needs the project scanned and statically analysed. Absent for
            tasks that answer from general knowledge.
        AI: Needs a provider. Absent for purely local tasks such as ``coverage``.
        OFFLINE: Produces a useful result with no provider connected. ``check``
            has this — static analysis alone is a real answer.
        VERDICT: Produces a pass/fail status and a score, and may fail a build.
            Absent for tasks that answer a question or generate a file, where a
            "failure" derived from unrelated lint findings is meaningless.
        STREAMING: Can emit its response incrementally. Mutually exclusive with
            structured findings in practice: a half-received JSON object of
            findings is not useful to anyone.
        CACHEABLE: Its provider response may be cached against the prompt.
            Absent where the result depends on state outside the prompt.
        ARTIFACT: Produces file content rather than findings.
        APPLY: May write to the workspace when explicitly authorised.
        DIFF: Can operate on a git diff rather than the whole project.
        SESSION: Can participate in a multi-turn chat session.
    """

    PROJECT = "project"
    AI = "ai"
    OFFLINE = "offline"
    VERDICT = "verdict"
    STREAMING = "streaming"
    CACHEABLE = "cacheable"
    ARTIFACT = "artifact"
    APPLY = "apply"
    DIFF = "diff"
    SESSION = "session"


class ScopePolicy(StrEnum):
    """How a task's scope is determined.

    Attributes:
        ALWAYS_PROJECT: The task is meaningless without the project — ``check``,
            ``security``, ``review``.
        ALWAYS_GENERAL: The task never needs project context.
        INFERRED: The scope router decides from the developer's question.
            ``ask`` and ``chat`` use this, which is what lets
            ``ask("What is Python")`` skip the scan entirely while
            ``ask("Where is auth handled?")`` does not.
    """

    ALWAYS_PROJECT = "always_project"
    ALWAYS_GENERAL = "always_general"
    INFERRED = "inferred"


class Capabilities(frozenset[Capability]):
    """An immutable set of capabilities with readable accessors.

    Subclasses :class:`frozenset`, so ``in``, ``|``, ``&`` and iteration all
    behave as expected. The named properties exist because
    ``caps.needs_project`` reads better at a call site than
    ``Capability.PROJECT in caps``, and call sites are where this is read most.

    Example:
        >>> caps = Capabilities.of(Capability.AI, Capability.STREAMING)
        >>> caps.needs_ai and caps.supports_streaming
        True
    """

    __slots__ = ()

    @classmethod
    def of(cls, *capabilities: Capability) -> Capabilities:
        """Build a capability set from individual members.

        Args:
            *capabilities: Members to include.

        Returns:
            The immutable set.
        """
        return cls(capabilities)

    @classmethod
    def parse(cls, values: Iterable[Capability | str]) -> Capabilities:
        """Build a capability set from members or their string names.

        Accepts strings so capabilities can come from configuration or from a
        plugin declared in TOML.

        Args:
            values: Members or their string names.

        Returns:
            The immutable set.

        Raises:
            ValidationError: If a name matches no capability.
        """
        parsed: list[Capability] = []
        for value in values:
            if isinstance(value, Capability):
                parsed.append(value)
                continue
            try:
                parsed.append(Capability(str(value).strip().lower()))
            except ValueError as exc:
                from vibewithai.exceptions import ValidationError

                known = ", ".join(c.value for c in Capability)
                raise ValidationError(
                    "capability", f"unknown capability; expected one of: {known}", value=value
                ) from exc
        return cls(parsed)

    # -- readable accessors ------------------------------------------------- #

    @property
    def needs_project(self) -> bool:
        """Whether the task requires the project to be scanned and analysed."""
        return Capability.PROJECT in self

    @property
    def needs_ai(self) -> bool:
        """Whether the task requires a provider."""
        return Capability.AI in self

    @property
    def works_offline(self) -> bool:
        """Whether the task produces a useful result with no provider."""
        return Capability.OFFLINE in self

    @property
    def produces_verdict(self) -> bool:
        """Whether the task yields a pass/fail status and a score."""
        return Capability.VERDICT in self

    @property
    def supports_streaming(self) -> bool:
        """Whether the task can emit its response incrementally."""
        return Capability.STREAMING in self

    @property
    def is_cacheable(self) -> bool:
        """Whether the task's provider response may be cached."""
        return Capability.CACHEABLE in self

    @property
    def produces_artifacts(self) -> bool:
        """Whether the task produces file content."""
        return Capability.ARTIFACT in self

    @property
    def can_apply(self) -> bool:
        """Whether the task may write to the workspace when authorised."""
        return Capability.APPLY in self

    @property
    def supports_diff(self) -> bool:
        """Whether the task can operate on a git diff."""
        return Capability.DIFF in self

    @property
    def supports_session(self) -> bool:
        """Whether the task can take part in a multi-turn session."""
        return Capability.SESSION in self

    def __or__(self, other: Iterable[Capability]) -> Capabilities:  # type: ignore[override]
        """Return the union as a :class:`Capabilities`, not a bare frozenset."""
        return Capabilities(frozenset(self) | frozenset(other))

    def __iter__(self) -> Iterator[Capability]:
        """Iterate in declaration order, so rendering is deterministic."""
        order = {member: index for index, member in enumerate(Capability)}
        return iter(sorted(super().__iter__(), key=lambda c: order[c]))

    def describe(self) -> str:
        """Return a human-readable list, for diagnostics and ``--help``."""
        return ", ".join(c.value for c in self) or "none"


#: Capability sets shared by several tasks. Named so that a task declares intent
#: ("this is an assessment") rather than restating the same five members.
ASSESSMENT: Final = Capabilities.of(
    Capability.PROJECT,
    Capability.AI,
    Capability.OFFLINE,
    Capability.VERDICT,
    Capability.CACHEABLE,
    Capability.DIFF,
)

#: Answers a question in prose. May or may not need the project — the scope
#: router decides — so PROJECT is absent and supplied per-invocation.
CONVERSATIONAL: Final = Capabilities.of(
    Capability.AI,
    Capability.STREAMING,
    Capability.CACHEABLE,
    Capability.SESSION,
)

#: Produces file content the developer may choose to write.
GENERATIVE: Final = Capabilities.of(
    Capability.PROJECT,
    Capability.AI,
    Capability.ARTIFACT,
    Capability.APPLY,
    Capability.CACHEABLE,
)

#: Explains existing code: needs the project, produces prose, no verdict.
EXPLANATORY: Final = Capabilities.of(
    Capability.PROJECT,
    Capability.AI,
    Capability.STREAMING,
    Capability.CACHEABLE,
)

#: Runs entirely locally — no provider involved at any point.
LOCAL_ONLY: Final = Capabilities.of(
    Capability.PROJECT,
    Capability.OFFLINE,
    Capability.VERDICT,
)


class ProviderPolicy(StrEnum):
    """How to order providers when several could serve a request.

    Attributes:
        AUTO: The catalogue's own priority, which reflects general suitability
            for code reasoning. The default, and the right answer when the
            developer has no opinion.
        FASTEST: Lowest observed latency first. For interactive use, where
            waiting is the cost that is felt.
        CHEAPEST: Lowest estimated price first. For bulk and CI runs, where
            spend is the cost that is felt. Unpriced providers sort last,
            because an unknown price is not a low one.
        BEST_QUALITY: Strongest models first, cost disregarded.
        LOCAL_ONLY: Only providers that run on this machine. For air-gapped or
            confidentiality-constrained work.
    """

    AUTO = "auto"
    FASTEST = "fastest"
    CHEAPEST = "cheapest"
    BEST_QUALITY = "best_quality"
    LOCAL_ONLY = "local_only"
