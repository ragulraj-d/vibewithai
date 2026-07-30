"""Decides how much of the world a request needs to see.

The engine's Decision Engine answers *"do we need AI?"*. This answers the
question that comes before it: *"do we need the project?"*.

Without it, ``ask("What is Python")`` scans the repository, runs four analysers,
builds a context of unrelated code, and gets back a model politely explaining
that the question is not about the codebase. That is slow, expensive and wrong.

How the decision is made
------------------------
Deterministically wherever possible, in three tiers, stopping at the first that
is confident:

============  ==========================================================
**Tier 0**    Structural — an explicit target, or a task whose policy is
              fixed. Free, and correct by construction.
**Tier 1**    Lexical — weighted signals in the question itself. Free.
**Tier 2**    Symbolic — does the question name something that exists in
              this project? Uses the cached symbol index, so ~1 ms warm.
============  ==========================================================

**Ambiguity resolves to PROJECT.** The two failure modes are not symmetric: a
general question answered *with* project context is merely wasteful, because the
model ignores what it does not need. A project question answered *without*
context produces "I cannot see your code", which is useless. When unsure, pay
the scan.

Every decision carries a :attr:`ScopeDecision.reason`, surfaced in
``result.metadata``, so a surprising route can always be explained rather than
guessed at.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final

from vibewithai.capabilities import ScopePolicy
from vibewithai.core.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Collection

    from vibewithai.prompts import TaskSpec

__all__ = ["Scope", "ScopeDecision", "route"]

_log = get_logger(__name__)


class Scope(StrEnum):
    """How much of the project a request operates on.

    Attributes:
        GENERAL: No project involvement. The question stands on its own.
        PROJECT: The whole project is scanned and analysed.
        FILE: One file and its immediate collaborators.
        DIFF: Only what changed against a git ref — the CI shape.
        MODULE: Reserved. One importable module and its dependents.
        PACKAGE: Reserved. One package subtree.
        SELECTION: Reserved. A snippet supplied directly, for editor plugins.
    """

    GENERAL = "general"
    PROJECT = "project"
    FILE = "file"
    DIFF = "diff"
    MODULE = "module"
    PACKAGE = "package"
    SELECTION = "selection"

    @property
    def implemented(self) -> bool:
        """Whether this scope is usable today.

        Reserved members exist so the enum is stable across releases; selecting
        one raises rather than silently degrading to a different scope.
        """
        return self in _IMPLEMENTED

    @property
    def needs_project(self) -> bool:
        """Whether resolving this scope requires scanning the project."""
        return self is not Scope.GENERAL


_IMPLEMENTED: Final[frozenset[Scope]] = frozenset(
    {Scope.GENERAL, Scope.PROJECT, Scope.FILE, Scope.DIFF}
)


@dataclass(frozen=True, slots=True)
class ScopeDecision:
    """The chosen scope, with enough detail to explain it.

    Args:
        scope: What the request will operate on.
        confidence: How sure the router is, in ``[0.0, 1.0]``. Tier 0 decisions
            are ``1.0``; a lexical tie is around ``0.5``.
        reason: A short human-readable explanation, recorded in
            ``result.metadata["scope"]``.
        tier: Which tier decided — ``0`` structural, ``1`` lexical, ``2`` symbolic.
    """

    scope: Scope
    confidence: float
    reason: str
    tier: int = 1

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serialisable mapping for result metadata."""
        return {
            "scope": self.scope.value,
            "confidence": round(self.confidence, 2),
            "reason": self.reason,
            "tier": self.tier,
        }


# --------------------------------------------------------------------------- #
# Tier 1 — lexical signals
# --------------------------------------------------------------------------- #

#: Words that point at something present: "this project", "my code", "here".
#: The single strongest project signal in practice — a question containing a
#: deictic is almost always about the thing in front of the developer.
_DEICTIC: Final = re.compile(
    r"\b(this|these|those|my|our|mine|ours|here|current|above|below)\b", re.I
)

#: Nouns that name parts of a codebase.
_PROJECT_NOUN: Final = re.compile(
    r"\b(codebase|code|repo|repository|project|module|package|file|function|"
    r"method|class|endpoint|route|handler|import|dependency|dependencies|test|"
    r"tests|config|configuration|schema|migration|api|app|service|component)s?\b",
    re.I,
)

#: Investigative phrasings — asking about behaviour of something that exists.
_INVESTIGATIVE: Final = re.compile(
    r"\b(where\s+(is|are|does|do|should)|why\s+(is|are|does|do|did|am|isn't|"
    r"doesn't|won't)|what\s+(calls|uses|imports|breaks|happens\s+when)|"
    r"who\s+calls|how\s+(is|are|does)\s+\w+\s+(implemented|handled|used|wired)|"
    r"find|locate|list\s+all|show\s+me|refactor|improve|fix|optimi[sz]e|"
    r"dead\s+code|unused|duplicate)\b",
    re.I,
)

#: Definitional phrasings — asking what a thing *is*, in general.
_DEFINITIONAL: Final = re.compile(
    r"^\s*(what(\s+is|'s|\s+are)|explain|describe|define|tell\s+me\s+about|"
    r"how\s+(does|do)\s+[\w\s]{2,40}?\s+work|when\s+should\s+i\s+use|"
    r"difference\s+between|pros\s+and\s+cons|compare)\b",
    re.I,
)

#: A path-like token: `src/app.py`, `./main.py`, `vibewithai/core/cache.py`.
_PATH_LIKE: Final = re.compile(r"[\w./-]+\.(py|toml|cfg|ini|yaml|yml|json|md|txt)\b")

#: A dotted import path: `vibewithai.core.cache`, `os.path`. Segments must be at
#: least two characters so that "e.g." and "i.e." are not mistaken for modules.
_DOTTED: Final = re.compile(r"\b[a-z_][a-z0-9_]+(\.[a-z_][a-z0-9_]+){1,}\b")

#: A code identifier: snake_case or CamelCase. Both are near-absent from
#: ordinary prose, so their presence is strong evidence the question is about
#: code that exists rather than about a concept. Without this,
#: "How does scan_project work?" scores as a definitional question and misses.
_SNAKE_IDENTIFIER: Final = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b")

#: CamelCase. Weaker evidence than snake_case, because product and technology
#: names share the shape: GraphQL, PostgreSQL, JavaScript, TypeScript.
_CAMEL_IDENTIFIER: Final = re.compile(r"\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*\b")

#: Weight of each signal. Tuned so a single deictic outweighs a single
#: definitional opener, because "explain this project" must route to PROJECT.
_WEIGHTS: Final[dict[str, float]] = {
    "deictic": 2.5,
    "snake": 2.5,
    "investigative": 1.5,
    "camel": 1.0,
    "project_noun": 0.75,
    "definitional": -2.5,
}

#: Score above which the router is confident enough to skip Tier 2.
_DECISIVE: Final = 1.5

#: Shortest symbol name treated as evidence. Below this, names such as `io` or
#: `run` collide with ordinary words too often to mean anything.
_MIN_SYMBOL_LENGTH: Final = 4

#: Words too common to treat as evidence that a question names project code.
#: Symbol names too ordinary to be evidence. A project containing a module named
#: `project` or a function named `explain` must not make every sentence
#: containing those words look project-specific.
_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "main",
        "test",
        "tests",
        "app",
        "apps",
        "config",
        "utils",
        "util",
        "core",
        "api",
        "run",
        "get",
        "set",
        "data",
        "value",
        "values",
        "name",
        "names",
        "type",
        "types",
        "list",
        "lists",
        "dict",
        "str",
        "int",
        "float",
        "bool",
        "self",
        "init",
        "setup",
        "base",
        "model",
        "models",
        "user",
        "users",
        "item",
        "items",
        "file",
        "files",
        "path",
        "paths",
        "text",
        "code",
        "error",
        "errors",
        "result",
        "results",
        "check",
        "explain",
        "project",
        "projects",
        "review",
        "search",
        "find",
        "make",
        "build",
        "create",
        "update",
        "delete",
        "read",
        "write",
        "open",
        "close",
        "start",
        "stop",
        "load",
        "save",
        "parse",
        "format",
        "render",
        "print",
        "log",
        "logs",
        "logging",
        "cache",
        "session",
        "client",
        "server",
        "request",
        "response",
        "message",
        "messages",
        "status",
        "source",
        "target",
        "scope",
        "task",
        "tasks",
        "command",
        "commands",
        "provider",
        "providers",
        "module",
        "modules",
        "package",
        "packages",
        "class",
        "function",
        "method",
        "object",
        "string",
        "number",
        "index",
        "key",
        "keys",
        "version",
        "info",
        "help",
        "docs",
        "doc",
        "line",
        "lines",
    }
)


def route(
    question: str | None,
    *,
    task: TaskSpec,
    target: Path | str | None = None,
    diff: bool = False,
    symbols: Collection[str] | None = None,
) -> ScopeDecision:
    """Decide what a request needs to see.

    Args:
        question: The developer's question, if the task takes one.
        task: The task being run. Its :attr:`~vibewithai.prompts.TaskSpec.scope_policy`
            can settle the decision outright.
        target: An explicit file, which settles it outright.
        diff: Whether the caller asked to operate on changed files only.
        symbols: Project symbol names for Tier 2. Omit to skip that tier —
            callers pass :func:`vibewithai.scanner.symbol_index` when they have
            it cached.

    Returns:
        The decision, with the reasoning attached.

    Example:
        >>> from vibewithai.prompts import task_for
        >>> route("What is Python?", task=task_for("ask")).scope
        <Scope.GENERAL: 'general'>
        >>> route("Where is auth handled?", task=task_for("ask")).scope
        <Scope.PROJECT: 'project'>
        >>> route(None, task=task_for("check")).scope
        <Scope.PROJECT: 'project'>
    """
    structural = _tier_zero(question, task=task, target=target, diff=diff)
    if structural is not None:
        return structural

    score, signals = _lexical_score(question or "")

    lexical = _tier_one(question or "", score, signals, symbols=symbols)
    if lexical is not None:
        return lexical

    return _tier_two(question or "", score, symbols=symbols)


def _tier_zero(  # noqa: PLR0911 - a guard cascade; each return is a distinct fact
    question: str | None,
    *,
    task: TaskSpec,
    target: Path | str | None,
    diff: bool,
) -> ScopeDecision | None:
    """Resolve structurally, from facts rather than from wording.

    Returns:
        A decision when one is certain, otherwise ``None``.
    """
    if diff:
        return ScopeDecision(Scope.DIFF, 1.0, "restricted to changed files", tier=0)

    if target is not None:
        return ScopeDecision(Scope.FILE, 1.0, f"an explicit target was given: {target}", tier=0)

    if task.scope_policy is ScopePolicy.ALWAYS_PROJECT:
        return ScopeDecision(
            Scope.PROJECT, 1.0, f"{task.name} always operates on the project", tier=0
        )

    if task.scope_policy is ScopePolicy.ALWAYS_GENERAL:
        return ScopeDecision(Scope.GENERAL, 1.0, f"{task.name} never needs project context", tier=0)

    if not question or not question.strip():
        return ScopeDecision(
            Scope.PROJECT, 0.6, "no question given, so the project is assumed", tier=0
        )

    # A file path or dotted module path names something specific, so it is as
    # unambiguous as an explicit target rather than one signal among several.
    if _PATH_LIKE.search(question):
        return ScopeDecision(
            Scope.PROJECT, 1.0, "the question names a file in this project", tier=0
        )
    if _DOTTED.search(question):
        return ScopeDecision(Scope.PROJECT, 0.95, "the question names a dotted module path", tier=0)
    return None


def _tier_one(
    question: str,
    score: float,
    signals: list[str],
    *,
    symbols: Collection[str] | None,
) -> ScopeDecision | None:
    """Resolve from the wording of the question alone.

    Returns:
        A decision when the signals are decisive, otherwise ``None``.
    """
    if score >= _DECISIVE:
        return ScopeDecision(
            Scope.PROJECT,
            min(1.0, 0.6 + score / 10),
            f"the question refers to this project ({', '.join(signals)})",
            tier=1,
        )

    # Only short-circuit to GENERAL when nothing cheap is left to check. A
    # question naming an identifier, with a symbol index available, has decisive
    # evidence one tier away: "Explain AuthManager" reads as definitional, but
    # AuthManager either exists here or it does not.
    checkable = symbols and (
        _SNAKE_IDENTIFIER.search(question) or _CAMEL_IDENTIFIER.search(question)
    )
    if score <= -_DECISIVE and not checkable:
        return ScopeDecision(
            Scope.GENERAL,
            min(1.0, 0.6 + abs(score) / 10),
            "the question asks for general knowledge, not about this project",
            tier=1,
        )
    return None


def _tier_two(question: str, score: float, *, symbols: Collection[str] | None) -> ScopeDecision:
    """Resolve by asking whether the question names anything in this project.

    Only worth running if it can decide *both* ways: a tier that only ever
    confirms PROJECT changes nothing and is pure cost.

    Returns:
        The final decision. Ambiguity resolves to PROJECT.
    """
    if symbols:
        matched = _matching_symbols(question, symbols)
        if matched:
            shown = ", ".join(sorted(matched)[:3])
            return ScopeDecision(Scope.PROJECT, 0.85, f"names project symbols ({shown})", tier=2)
        if score <= 0:
            return ScopeDecision(
                Scope.GENERAL,
                0.75,
                "general phrasing, and no symbol in the question exists here",
                tier=2,
            )

    # The failure modes are not symmetric: a general question answered with
    # project context is merely wasteful, while a project question answered
    # without it produces "I cannot see your code".
    return ScopeDecision(
        Scope.PROJECT,
        0.5,
        "ambiguous, so project context was included as the safer default",
        tier=2 if symbols else 1,
    )


def _lexical_score(question: str) -> tuple[float, list[str]]:
    """Score a question's project-ness from its wording.

    Args:
        question: The developer's question.

    Returns:
        ``(score, signal_names)``. Positive means project-specific, negative
        means general. Signal names are for the human-readable reason.
    """
    found: dict[str, bool] = {
        "deictic": bool(_DEICTIC.search(question)),
        "snake": bool(_SNAKE_IDENTIFIER.search(question)),
        "investigative": bool(_INVESTIGATIVE.search(question)),
        "camel": bool(_CAMEL_IDENTIFIER.search(question)),
        "project_noun": bool(_PROJECT_NOUN.search(question)),
        "definitional": bool(_DEFINITIONAL.search(question)),
    }
    score = sum(_WEIGHTS[name] for name, present in found.items() if present)
    signals = [name for name, present in found.items() if present and _WEIGHTS[name] > 0]
    return score, signals


def _matching_symbols(question: str, symbols: Collection[str]) -> set[str]:
    """Return project symbol names the question mentions.

    Args:
        question: The developer's question.
        symbols: Known project symbol and module names.

    Returns:
        Matching names, excluding words too generic to be evidence.
    """
    words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", question)}
    words -= _STOPWORDS
    lookup = {
        s.lower(): s
        for s in symbols
        if s.lower() not in _STOPWORDS and len(s) >= _MIN_SYMBOL_LENGTH
    }
    return {lookup[w] for w in words & lookup.keys()}
