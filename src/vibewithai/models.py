"""Structured result and domain models shared across every subsystem.

Every public command in :mod:`vibewithai` returns a :class:`CommandResult`
instead of printing to stdout. This makes the library usable from CI pipelines,
web services and notebooks — the CLI is just one renderer among many.

The models are plain :mod:`dataclasses`: no third-party validation dependency,
zero runtime overhead, and trivially serialisable via :meth:`CommandResult.to_dict`.

Example:
    >>> result = CommandResult(
    ...     command="check",
    ...     status=Status.WARNING,
    ...     summary="2 issues found",
    ...     findings=[
    ...         Finding(
    ...             title="Unused import",
    ...             detail="`os` is imported but never used.",
    ...             severity=Severity.LOW,
    ...             location=SourceLocation(path="app.py", line=1),
    ...         )
    ...     ],
    ... )
    >>> result.ok
    True
    >>> result.counts_by_severity["low"]
    1
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Final, Self

from vibewithai.exceptions import ValidationError

__all__ = [
    "BLOCKING_SEVERITY",
    "CommandResult",
    "Finding",
    "ResultSource",
    "Severity",
    "SourceLocation",
    "Status",
    "Suggestion",
    "TokenUsage",
    "Usage",
    "merge_usage",
    "result_timer",
]


class Status(StrEnum):
    """Terminal outcome of a command.

    Attributes:
        SUCCESS: The command completed and found nothing that needs attention.
        WARNING: The command completed but surfaced non-blocking findings.
        FAILED: The command completed and surfaced blocking findings.
        ERROR: The command could not complete (provider, config or IO failure).
        SKIPPED: The command intentionally did no work (e.g. nothing changed).
    """

    SUCCESS = "success"
    WARNING = "warning"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"

    @property
    def exit_code(self) -> int:
        """Return the POSIX exit code the CLI should use for this status."""
        return _EXIT_CODES[self]


_EXIT_CODES: dict[Status, int] = {
    Status.SUCCESS: 0,
    Status.SKIPPED: 0,
    Status.WARNING: 0,
    Status.FAILED: 1,
    Status.ERROR: 2,
}


class ResultSource(StrEnum):
    """Where a result's content came from.

    Recorded so a caller can weigh a result without inspecting every finding.
    Deterministic analysis and model output are different kinds of evidence, and
    conflating them is how probabilistic guesses get treated as facts.

    Attributes:
        STATIC: Produced entirely by local static analysis. Reproducible.
        AI: Produced entirely by a model.
        MIXED: Both contributed — the usual case for an assessment.
        CACHE: Replayed from cache; no provider was called.
        NONE: No content was produced (an error, or a skipped command).
    """

    STATIC = "static"
    AI = "ai"
    MIXED = "mixed"
    CACHE = "cache"
    NONE = "none"


class Severity(StrEnum):
    """Severity of an individual finding, ordered from least to most serious."""

    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        """Return a sortable integer rank where higher means more severe."""
        return _SEVERITY_RANK[self]

    # ``StrEnum`` inherits ``str``'s lexicographic comparisons, which would order
    # ``critical`` before ``high``. All four operators are overridden so that
    # ordering always reflects severity rank, never spelling.

    def __lt__(self, other: object) -> bool:
        """Compare by :attr:`rank`."""
        if not isinstance(other, Severity):
            return NotImplemented
        return self.rank < other.rank

    def __le__(self, other: object) -> bool:
        """Compare by :attr:`rank`."""
        if not isinstance(other, Severity):
            return NotImplemented
        return self.rank <= other.rank

    def __gt__(self, other: object) -> bool:
        """Compare by :attr:`rank`."""
        if not isinstance(other, Severity):
            return NotImplemented
        return self.rank > other.rank

    def __ge__(self, other: object) -> bool:
        """Compare by :attr:`rank`."""
        if not isinstance(other, Severity):
            return NotImplemented
        return self.rank >= other.rank


_SEVERITY_RANK: dict[Severity, int] = {
    Severity.INFO: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}

#: Severities at or above this rank make a ``check``-style command fail.
BLOCKING_SEVERITY: Severity = Severity.HIGH

#: Score for a codebase with no findings, and the upper bound of the scale.
MAX_SCORE: Final = 100

#: Score penalty per finding, by severity. Used by
#: :meth:`CommandResult.derive_score`. Chosen so that a single critical issue is
#: worth more than a dozen low ones, and ``info`` never affects the score.
_SCORE_WEIGHTS: dict[Severity, int] = {
    Severity.INFO: 0,
    Severity.LOW: 2,
    Severity.MEDIUM: 5,
    Severity.HIGH: 12,
    Severity.CRITICAL: 25,
}


@dataclass(frozen=True, slots=True)
class SourceLocation:
    """Pointer to a position in a source file.

    Args:
        path: Path to the file, relative to the project root where possible.
        line: 1-indexed line number, or ``None`` for file-level findings.
        end_line: 1-indexed inclusive end line for multi-line ranges.
        column: 0-indexed column offset.
        symbol: Dotted name of the enclosing symbol (``module.Class.method``).

    Raises:
        ValidationError: If ``line`` or ``end_line`` is not positive, or if
            ``end_line`` precedes ``line``.
    """

    path: str
    line: int | None = None
    end_line: int | None = None
    column: int | None = None
    symbol: str | None = None

    def __post_init__(self) -> None:
        """Validate line and column bounds."""
        for name, value in (("line", self.line), ("end_line", self.end_line)):
            if value is not None and value < 1:
                raise ValidationError(
                    name, "line numbers are 1-indexed and must be >= 1", value=value
                )
        if self.column is not None and self.column < 0:
            raise ValidationError("column", "column offsets must be >= 0", value=self.column)
        if self.line is not None and self.end_line is not None and self.end_line < self.line:
            raise ValidationError("end_line", "end_line must not precede line", value=self.end_line)

    @classmethod
    def from_path(
        cls,
        path: Path | str,
        *,
        root: Path | None = None,
        line: int | None = None,
        symbol: str | None = None,
    ) -> Self:
        """Build a location, relativising ``path`` against ``root`` when possible.

        Args:
            path: Absolute or relative filesystem path.
            root: Project root used to shorten the displayed path.
            line: Optional 1-indexed line number.
            symbol: Optional dotted symbol name.

        Returns:
            A new :class:`SourceLocation`.
        """
        resolved = Path(path)
        if root is not None:
            with suppress(ValueError):
                resolved = resolved.relative_to(root)
        return cls(path=resolved.as_posix(), line=line, symbol=symbol)

    def __str__(self) -> str:
        """Render as ``path:line`` (editor- and CI-friendly)."""
        if self.line is None:
            return self.path
        return f"{self.path}:{self.line}"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping, omitting unset fields."""
        return {
            key: value
            for key, value in {
                "path": self.path,
                "line": self.line,
                "end_line": self.end_line,
                "column": self.column,
                "symbol": self.symbol,
            }.items()
            if value is not None
        }


@dataclass(frozen=True, slots=True)
class Finding:
    """A single observation about the codebase.

    Findings are produced both by local static analysis and by AI providers;
    :attr:`source` records which, so users can tell deterministic results from
    probabilistic ones.

    Args:
        title: Short one-line summary (imperative or noun phrase).
        detail: Full explanation, may span multiple lines and contain Markdown.
        severity: How serious the finding is.
        location: Where the finding applies, if it is code-local.
        rule_id: Stable identifier from the producing tool (``F401``, ``B101``).
        source: Producer name, e.g. ``"ruff"``, ``"bandit"``, ``"ai:openai"``.
        confidence: Producer confidence in ``[0.0, 1.0]``; ``1.0`` for
            deterministic static analysis.
        fix: Optional concrete replacement snippet or unified diff.

    Raises:
        ValidationError: If ``title`` is blank or ``confidence`` is out of range.
    """

    title: str
    detail: str = ""
    severity: Severity = Severity.INFO
    location: SourceLocation | None = None
    rule_id: str | None = None
    source: str = "vibewithai"
    confidence: float = 1.0
    fix: str | None = None
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Validate the title and confidence score."""
        if not self.title.strip():
            raise ValidationError("title", "must be a non-empty string", value=self.title)
        if not 0.0 <= self.confidence <= 1.0:
            raise ValidationError(
                "confidence", "must be within the inclusive range [0.0, 1.0]", value=self.confidence
            )

    @property
    def is_blocking(self) -> bool:
        """Whether this finding should fail a quality gate."""
        return self.severity >= BLOCKING_SEVERITY

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping."""
        return {
            "title": self.title,
            "detail": self.detail,
            "severity": self.severity.value,
            "location": self.location.to_dict() if self.location else None,
            "rule_id": self.rule_id,
            "source": self.source,
            "confidence": round(self.confidence, 4),
            "fix": self.fix,
            "tags": list(self.tags),
        }


@dataclass(frozen=True, slots=True)
class Suggestion:
    """An actionable recommendation, optionally carrying a patch.

    Args:
        title: Short description of the recommended change.
        rationale: Why the change is worth making.
        diff: Unified diff that applies the change, when available.
        location: Where the change applies.
        effort: Rough implementation cost — ``"low"``, ``"medium"`` or ``"high"``.
    """

    title: str
    rationale: str = ""
    diff: str | None = None
    location: SourceLocation | None = None
    effort: str = "low"

    def __post_init__(self) -> None:
        """Validate the title and effort estimate."""
        if not self.title.strip():
            raise ValidationError("title", "must be a non-empty string", value=self.title)
        if self.effort not in {"low", "medium", "high"}:
            raise ValidationError(
                "effort", "must be one of 'low', 'medium', 'high'", value=self.effort
            )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping."""
        return {
            "title": self.title,
            "rationale": self.rationale,
            "diff": self.diff,
            "location": self.location.to_dict() if self.location else None,
            "effort": self.effort,
        }


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Token accounting for a single provider call.

    Args:
        prompt_tokens: Tokens consumed by the request.
        completion_tokens: Tokens produced in the response.
        cached_tokens: Prompt tokens served from the provider's prompt cache.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        """Return the sum of prompt and completion tokens."""
        return self.prompt_tokens + self.completion_tokens

    def __add__(self, other: TokenUsage) -> TokenUsage:
        """Combine two usage records field-wise."""
        if not isinstance(other, TokenUsage):
            return NotImplemented
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
        )

    def to_dict(self) -> dict[str, int]:
        """Return a JSON-serialisable mapping including the derived total."""
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "total_tokens": self.total_tokens,
        }


#: Backwards-compatible alias; :class:`TokenUsage` is the canonical name.
Usage = TokenUsage


@dataclass(slots=True)
class CommandResult:
    """Structured outcome of a ``vibewithai`` command.

    This is the single return type of the public API. It is mutable during
    construction (commands append findings as they work) and snapshot-serialisable
    once returned.

    Args:
        command: Name of the command that produced this result, e.g. ``"review"``.
        status: Terminal outcome. Prefer :meth:`derive_status` over hard-coding.
        summary: One-paragraph human-readable summary.
        findings: Observations about the code.
        suggestions: Recommended follow-up actions.
        confidence: Overall confidence in ``[0.0, 1.0]``.
        score: Quality score from ``0`` (worst) to ``100`` (clean). ``None`` when
            the command is not an assessment, e.g. ``generate`` or ``ask``.
            Prefer :meth:`derive_score` over assigning by hand.
        metrics: Named numeric measurements, e.g. ``{"files_scanned": 42,
            "avg_complexity": 3.1}``. Consumed by report renderers and dashboards.
        execution_time: Wall-clock seconds spent, excluding import time.
        provider: Name of the AI provider used, or ``None`` for local-only runs.
        model: Model identifier used, when applicable.
        usage: Aggregate token accounting.
        artifacts: Generated content keyed by destination path. Never written to
            disk without explicit confirmation.
        metadata: Free-form extra detail for advanced consumers.
        error: Serialised :class:`~vibewithai.exceptions.VibeError`, when status
            is :attr:`Status.ERROR`.
        warnings: Non-fatal problems worth surfacing — a skipped analyzer, a
            truncated context, a provider that had to be replaced. Distinct from
            findings, which are statements about the user's code.
        source: Whether the content came from static analysis, a model, both, or
            a cache.
        cache_hit: Whether the provider response was replayed from cache.
        estimated_cost: Approximate USD cost, or ``None`` when the model is
            unpriced. Never guessed — see :mod:`vibewithai.providers.pricing`.
    """

    command: str
    status: Status = Status.SUCCESS
    summary: str = ""
    findings: list[Finding] = field(default_factory=list)
    suggestions: list[Suggestion] = field(default_factory=list)
    confidence: float = 1.0
    score: int | None = None
    metrics: dict[str, float] = field(default_factory=dict)
    execution_time: float = 0.0
    provider: str | None = None
    model: str | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    artifacts: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    source: ResultSource = ResultSource.NONE
    cache_hit: bool = False
    estimated_cost: Decimal | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        """Validate the command name and confidence score."""
        if not self.command.strip():
            raise ValidationError("command", "must be a non-empty string", value=self.command)
        if not 0.0 <= self.confidence <= 1.0:
            raise ValidationError(
                "confidence", "must be within the inclusive range [0.0, 1.0]", value=self.confidence
            )
        if self.score is not None and not 0 <= self.score <= MAX_SCORE:
            raise ValidationError(
                "score", f"must be within the inclusive range [0, {MAX_SCORE}]", value=self.score
            )

    # -- queries ----------------------------------------------------------- #

    @property
    def ok(self) -> bool:
        """Whether the command ran to completion without an execution error.

        ``True`` for every status except :attr:`Status.ERROR`. A command that
        ran correctly and *found blocking problems* still worked — that is a
        successful analysis with a bad verdict, not a failed analysis.

        Use :attr:`passed` for quality-gate decisions; use this to distinguish
        "the tool broke" from "the tool found something".
        """
        return self.status is not Status.ERROR

    @property
    def passed(self) -> bool:
        """Whether the command found nothing blocking. Suitable for CI gating."""
        return self.status in {Status.SUCCESS, Status.SKIPPED}

    @property
    def exit_code(self) -> int:
        """POSIX exit code corresponding to :attr:`status`."""
        return self.status.exit_code

    @property
    def counts_by_severity(self) -> dict[str, int]:
        """Return a ``{severity: count}`` histogram over :attr:`findings`."""
        counts = dict.fromkeys((s.value for s in Severity), 0)
        for finding in self.findings:
            counts[finding.severity.value] += 1
        return counts

    @property
    def highest_severity(self) -> Severity | None:
        """Return the most severe finding's severity, or ``None`` if there are none."""
        if not self.findings:
            return None
        return max(f.severity for f in self.findings)

    def findings_at_or_above(self, severity: Severity) -> list[Finding]:
        """Return findings whose severity is at least ``severity``.

        Args:
            severity: Inclusive lower bound.

        Returns:
            Findings sorted most-severe first, then by location.
        """
        selected = [f for f in self.findings if f.severity >= severity]
        return sorted(selected, key=lambda f: (-f.severity.rank, str(f.location or "")))

    def __iter__(self) -> Iterator[Finding]:
        """Iterate over :attr:`findings` so results work in ``for`` loops."""
        return iter(self.findings)

    def __len__(self) -> int:
        """Return the number of findings."""
        return len(self.findings)

    def __bool__(self) -> bool:
        """Return :attr:`ok` so ``if result:`` reads naturally."""
        return self.ok

    # -- mutation ---------------------------------------------------------- #

    def add_finding(self, finding: Finding) -> None:
        """Append a single finding.

        Args:
            finding: The finding to record.
        """
        self.findings.append(finding)

    def extend_findings(self, findings: Sequence[Finding]) -> None:
        """Append several findings.

        Args:
            findings: The findings to record.
        """
        self.findings.extend(findings)

    def add_suggestion(self, suggestion: Suggestion) -> None:
        """Append a single suggestion.

        Args:
            suggestion: The suggestion to record.
        """
        self.suggestions.append(suggestion)

    def derive_status(self, *, blocking: Severity = BLOCKING_SEVERITY) -> Status:
        """Compute and assign :attr:`status` from the recorded findings.

        Does nothing when the status is already :attr:`Status.ERROR`, so an
        execution failure is never masked by a findings-based verdict.

        Args:
            blocking: Minimum severity that constitutes a failure.

        Returns:
            The resulting :attr:`status`.
        """
        # Recorded so renderers apply the same threshold the verdict used.
        # A JUnit report that failed different findings than the exit code did
        # is worse than no report: it makes the gate look arbitrary.
        self.metadata["blocking_severity"] = blocking.value
        if self.status is Status.ERROR:
            return self.status
        highest = self.highest_severity
        if highest is None:
            self.status = Status.SUCCESS
        elif highest >= blocking:
            self.status = Status.FAILED
        else:
            self.status = Status.WARNING
        return self.status

    def derive_score(self, *, baseline: int = MAX_SCORE) -> int:
        """Compute and assign :attr:`score` from the recorded findings.

        Each finding deducts a weight proportional to its severity, so one
        critical issue costs far more than a dozen informational notes. The scale
        is deliberately simple and stable — a score that shifts between releases
        for the same code would be useless for tracking a trend.

        Weights: ``critical`` 25, ``high`` 12, ``medium`` 5, ``low`` 2, ``info`` 0.

        Args:
            baseline: Score for a codebase with no findings.

        Returns:
            The resulting score, clamped to ``[0, 100]``.

        Example:
            >>> result = CommandResult(command="check")
            >>> result.add_finding(Finding(title="SQL injection", severity=Severity.CRITICAL))
            >>> result.derive_score()
            75
        """
        penalty = sum(_SCORE_WEIGHTS[finding.severity] for finding in self.findings)
        self.score = max(0, min(MAX_SCORE, baseline - penalty))
        return self.score

    def add_metric(self, name: str, value: float) -> None:
        """Record a named numeric measurement.

        Args:
            name: Metric name, e.g. ``"files_scanned"``.
            value: Numeric value.

        Raises:
            ValidationError: If ``name`` is blank or ``value`` is not numeric.
        """
        if not name.strip():
            raise ValidationError("name", "metric names must not be blank", value=name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValidationError("value", "metric values must be numeric", value=value)
        self.metrics[name] = float(value)

    @classmethod
    def from_error(cls, command: str, error: Exception, *, execution_time: float = 0.0) -> Self:
        """Build an errored result from an exception.

        Args:
            command: Name of the command that failed.
            error: The exception to serialise. :class:`~vibewithai.exceptions.VibeError`
                instances contribute their code and remediation hint.
            execution_time: Seconds elapsed before the failure.

        Returns:
            A result with :attr:`Status.ERROR` and a populated :attr:`error` field.
        """
        from vibewithai.exceptions import VibeError  # local import: avoids cycles

        if isinstance(error, VibeError):
            payload = error.to_dict()
            summary = error.message
        else:
            payload = {
                "code": "unexpected_error",
                "message": str(error),
                "remediation": "Please report this with --verbose output.",
                "context": {"type": type(error).__name__},
            }
            summary = f"{type(error).__name__}: {error}"
        return cls(
            command=command,
            status=Status.ERROR,
            summary=summary,
            confidence=0.0,
            execution_time=execution_time,
            error=payload,
        )

    # -- serialisation ----------------------------------------------------- #

    def to_dict(self, *, include_artifacts: bool = True) -> dict[str, Any]:
        """Return a JSON-serialisable representation of the result.

        Args:
            include_artifacts: Set ``False`` to omit potentially large generated
                content, e.g. when writing summary logs.

        Returns:
            A nested mapping of built-in types only.
        """
        payload: dict[str, Any] = {
            "command": self.command,
            "status": self.status.value,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "suggestions": [s.to_dict() for s in self.suggestions],
            "counts_by_severity": self.counts_by_severity,
            "score": self.score,
            "metrics": dict(self.metrics),
            "confidence": round(self.confidence, 4),
            "execution_time": round(self.execution_time, 6),
            "provider": self.provider,
            "model": self.model,
            "usage": self.usage.to_dict(),
            "source": self.source.value,
            "cache_hit": self.cache_hit,
            "estimated_cost": self.cost_usd,
            "warnings": list(self.warnings),
            "files": self.files,
            "duration": round(self.duration, 6),
            "metadata": self.metadata,
            "error": self.error,
            "created_at": self.created_at.isoformat(),
        }
        if include_artifacts:
            payload["artifacts"] = dict(self.artifacts)
        return payload

    def to_json(self, *, indent: int | None = 2) -> str:
        """Serialise the result to a JSON string.

        Args:
            indent: Indentation passed to :func:`json.dumps`; ``None`` for compact.

        Returns:
            JSON text.
        """
        import json

        return json.dumps(self.to_dict(), indent=indent, sort_keys=False, default=str)

    @property
    def duration(self) -> float:
        """Wall-clock seconds the command took.

        An alias for :attr:`execution_time`, which is retained for compatibility.
        """
        return self.execution_time

    @property
    def files(self) -> int:
        """Number of files the command examined."""
        return int(self.metrics.get("files", 0))

    @property
    def cost_usd(self) -> float | None:
        """:attr:`estimated_cost` as a float, for display and serialisation.

        Use :attr:`estimated_cost` for arithmetic — it is a
        :class:`~decimal.Decimal`, and money should not be added in binary
        floating point.
        """
        return float(self.estimated_cost) if self.estimated_cost is not None else None

    def add_warning(self, message: str) -> None:
        """Record a non-fatal problem.

        Args:
            message: What went wrong and what it means for this result.
        """
        if message and message not in self.warnings:
            self.warnings.append(message)

    def derive_source(self) -> ResultSource:
        """Compute and assign :attr:`source` from what actually contributed.

        Returns:
            The resulting :attr:`source`.
        """
        if self.cache_hit:
            self.source = ResultSource.CACHE
            return self.source

        used_ai = self.provider is not None
        used_static = bool(self.metrics) or any(
            not f.source.startswith("ai:") for f in self.findings
        )

        if used_ai and used_static:
            self.source = ResultSource.MIXED
        elif used_ai:
            self.source = ResultSource.AI
        elif used_static:
            self.source = ResultSource.STATIC
        else:
            self.source = ResultSource.NONE
        return self.source

    @property
    def text(self) -> str:
        """The answer or summary as plain text.

        Provided because ``ask``, ``chat`` and ``explain`` return prose, and
        ``print(result.text)`` should show it without the surrounding report
        furniture.
        """
        return self.summary

    def __str__(self) -> str:
        """Render a compact one-line summary.

        The findings tally is omitted when there are none — a question that was
        answered should not be reported as "0 findings".
        """
        head = f"[{self.status.value}] {self.command}: {self.summary or 'no summary'}"
        if self.findings:
            return f"{head} ({len(self.findings)} findings, {self.execution_time:.2f}s)"
        return f"{head} ({self.execution_time:.2f}s)"


class result_timer:  # noqa: N801 - context managers read better in lowercase
    """Context manager that measures wall-clock time and stamps a result.

    Uses :func:`time.perf_counter`, which is monotonic and unaffected by system
    clock adjustments.

    Example:
        >>> result = CommandResult(command="check")
        >>> with result_timer() as timer:
        ...     pass
        >>> timer.apply(result)
        >>> result.execution_time >= 0.0
        True
    """

    __slots__ = ("_start", "elapsed")

    def __init__(self) -> None:
        self._start: float = 0.0
        self.elapsed: float = 0.0

    def __enter__(self) -> Self:
        """Start the timer."""
        self._start = time.perf_counter()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop the timer, recording :attr:`elapsed` even when an error occurred."""
        self.elapsed = time.perf_counter() - self._start

    def apply(self, result: CommandResult) -> None:
        """Write the measured duration onto ``result``.

        Args:
            result: Result whose :attr:`~CommandResult.execution_time` to set.
        """
        result.execution_time = self.elapsed or (time.perf_counter() - self._start)


def merge_usage(usages: Mapping[str, TokenUsage] | Sequence[TokenUsage]) -> TokenUsage:
    """Sum several token-usage records into one.

    Args:
        usages: Either a sequence of usages or a mapping whose values are usages.

    Returns:
        The field-wise sum, or a zeroed :class:`TokenUsage` when empty.
    """
    values = usages.values() if isinstance(usages, Mapping) else usages
    total = TokenUsage()
    for usage in values:
        total = total + usage
    return total
