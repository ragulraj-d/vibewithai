"""The public command API.

Each function here is one engineering task. They are thin by design: all of them
delegate to :func:`~vibewithai.commands.engine.execute_task`, which owns scanning,
analysis, context building, provider fallback and response parsing. What each
function contributes is its *signature* — the vocabulary a developer uses.

Every function returns a :class:`~vibewithai.models.CommandResult` and never
raises for ordinary failure; inspect ``result.error`` instead.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any, Final, overload

from vibewithai.commands.engine import execute_task
from vibewithai.core.logging import get_logger
from vibewithai.models import (
    CommandResult,
    Finding,
    Severity,
    SourceLocation,
    Status,
    result_timer,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from vibewithai.commands.streaming import ResultStream
    from vibewithai.config import Config
    from vibewithai.session import ChatSession

__all__ = [
    "ask",
    "changelog",
    "chat",
    "check",
    "comment",
    "commit",
    "coverage",
    "debug",
    "deploy",
    "document",
    "explain",
    "fix",
    "generate",
    "optimize",
    "readme",
    "refactor",
    "review",
    "security",
    "stream",
    "test",
]

_log = get_logger(__name__)

#: Ceiling on any git or pytest subprocess.
_SUBPROCESS_TIMEOUT: Final = 300.0


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #


def check(
    target: Path | str | None = None,
    *,
    config: Config | None = None,
    provider: str | None = None,
    paths: Sequence[Path | str] | None = None,
) -> CommandResult:
    """Run a full quality check over the project.

    Static analysis always runs; the AI layer adds reasoning about correctness
    and design when a provider is connected. Without one, this still returns real
    findings rather than an error — deterministic analysis is the foundation, not
    a fallback.

    Args:
        target: File to check. ``None`` checks the whole project.
        config: Active configuration. Loaded if omitted.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.
        paths: Optional project-relative paths to scan instead of the whole project.

    Returns:
        A result whose ``score`` (0–100) and ``findings`` summarise code health.

    Example:
        >>> result = vibewithai.check()          # doctest: +SKIP
        >>> print(result.score, result.summary)  # doctest: +SKIP
    """
    return execute_task("check", target=target, config=config, provider=provider, paths=paths)


def review(
    target: Path | str | None = None,
    *,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
    paths: Sequence[Path | str] | None = None,
) -> CommandResult:
    """Review code the way a senior engineer would in a pull request.

    Args:
        target: File to review. ``None`` reviews the whole project.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.
        paths: Restrict the scan to these project-relative paths. Reviewing only
            what changed is what makes a per-pull-request review affordable.

    Returns:
        Findings about correctness, edge cases, error handling and API design.
    """
    return execute_task(
        "review",
        target=target,
        config=config,
        provider=provider,
        model=model,
        temperature=temperature,
        paths=paths,
    )


def security(
    target: Path | str | None = None,
    *,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
    paths: Sequence[Path | str] | None = None,
) -> CommandResult:
    """Audit for security vulnerabilities.

    Combines Bandit, the built-in secret scanner and AI reasoning about
    exploitability. Severity reflects whether a flaw is actually reachable, not
    merely which category it falls into.

    Args:
        target: File to audit. ``None`` audits the whole project.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.
        paths: Restrict the scan to these project-relative paths.

    Returns:
        Security findings, most severe first.
    """
    return execute_task(
        "security",
        target=target,
        config=config,
        provider=provider,
        model=model,
        temperature=temperature,
        paths=paths,
    )


def optimize(
    target: Path | str | None = None,
    *,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Find performance problems worth fixing.

    Args:
        target: File to analyse. ``None`` analyses the whole project.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        Findings about algorithmic complexity, redundant work and I/O patterns.
    """
    return execute_task(
        "optimize",
        target=target,
        config=config,
        provider=provider,
        model=model,
        temperature=temperature,
    )


def explain(
    target: Path | str,
    *,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Explain what a piece of code does and why.

    Args:
        target: File to explain.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``summary`` holds the explanation.
    """
    return execute_task(
        "explain",
        target=target,
        config=config,
        provider=provider,
        model=model,
        temperature=temperature,
    )


def debug(
    error: str | None = None,
    *,
    target: Path | str | None = None,
    traceback: str | None = None,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Diagnose a bug from an error message or stack trace.

    Args:
        error: The error message or a description of the symptom.
        target: File the problem is believed to be in.
        traceback: Full stack trace. Strongly improves the diagnosis, because it
            names the actual call path rather than a guessed one.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``summary`` gives the likely root cause and fix.

    Example:
        >>> result = vibewithai.debug(          # doctest: +SKIP
        ...     "KeyError: 'user_id'",
        ...     traceback=tb,
        ... )
    """
    extra = f"```\n{traceback}\n```" if traceback else None
    return execute_task(
        "debug",
        target=target,
        question=error,
        config=config,
        provider=provider,
        model=model,
        temperature=temperature,
        extra_context=extra,
    )


def deploy(
    *,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Assess production readiness.

    Checks configuration handling, observability, error boundaries, dependency
    pinning and container/CI setup. Reports what is missing — it never deploys
    anything.

    Args:
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        Findings ordered by production impact.
    """
    return execute_task(
        "deploy", config=config, provider=provider, model=model, temperature=temperature
    )


# --------------------------------------------------------------------------- #
# Transformation
# --------------------------------------------------------------------------- #


def fix(
    target: Path | str | None = None,
    *,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Propose fixes for detected problems.

    Nothing is written unless ``apply=True``. The proposed content is always
    available in ``result.artifacts`` so you can review it first, and any file
    that is replaced is backed up.

    Args:
        target: File to fix. ``None`` considers the whole project.
        apply: Write the fixes to disk.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts`` map paths to corrected file contents.

    Example:
        >>> result = vibewithai.fix("src/app.py")        # doctest: +SKIP
        >>> print(result.artifacts["src/app.py"])        # doctest: +SKIP
        >>> vibewithai.fix("src/app.py", apply=True)     # doctest: +SKIP
    """
    return execute_task(
        "fix",
        target=target,
        config=config,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
    )


def refactor(
    target: Path | str,
    *,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Restructure code for clarity without changing behaviour.

    Args:
        target: File to refactor.
        apply: Write the result to disk.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts`` hold the refactored file.
    """
    return execute_task(
        "refactor",
        target=target,
        config=config,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
    )


def comment(
    target: Path | str,
    *,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Add docstrings and explanatory comments.

    Args:
        target: File to annotate.
        apply: Write the result to disk.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts`` hold the annotated file.
    """
    return execute_task(
        "comment",
        target=target,
        config=config,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
    )


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #


def document(
    target: Path | str | None = None,
    *,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Generate API reference documentation.

    Args:
        target: File to document. ``None`` documents the project's public API.
        apply: Write the documentation to disk.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts`` hold Markdown documentation.
    """
    return execute_task(
        "document",
        target=target,
        config=config,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
    )


def readme(
    *,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Generate a project README.

    Args:
        apply: Write ``README.md`` to disk. An existing README is backed up.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts["README.md"]`` holds the generated content.
    """
    return execute_task(
        "readme",
        config=config,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
    )


def test(
    target: Path | str | None = None,
    *,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Generate pytest tests.

    Args:
        target: File to write tests for. ``None`` targets untested modules.
        apply: Write the test files to disk.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts`` hold test files.
    """
    return execute_task(
        "test",
        target=target,
        config=config,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
    )


def generate(
    description: str,
    *,
    target: Path | str | None = None,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Generate new code from a description.

    The generated code is returned as data and is **never executed**.

    Args:
        description: What to build, in plain language.
        target: File the new code relates to, for style and context.
        apply: Write the generated files to disk.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts`` map paths to generated file contents.

    Example:
        >>> result = vibewithai.generate("a FastAPI CRUD API for users")  # doctest: +SKIP
        >>> for path, code in result.artifacts.items():                   # doctest: +SKIP
        ...     print(path)
    """
    return execute_task(
        "generate",
        target=target,
        question=description,
        config=config,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
    )


# --------------------------------------------------------------------------- #
# Conversational
# --------------------------------------------------------------------------- #


def ask(
    question: str,
    *,
    target: Path | str | None = None,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Ask a question about the project.

    Args:
        question: What you want to know.
        target: File to focus on, when the question is about one.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``summary`` holds the answer.

    Example:
        >>> vibewithai.ask("Why is authentication failing?").summary  # doctest: +SKIP
    """
    return execute_task(
        "ask",
        target=target,
        question=question,
        config=config,
        provider=provider,
        model=model,
        temperature=temperature,
    )


def stream(
    question: str,
    *,
    task: str = "ask",
    target: Path | str | None = None,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> ResultStream:
    """Ask a question and receive the answer as it is written.

    The same pipeline as :func:`ask` — scope routing, scanning, analysis,
    context building, provider failover — differing only in that the answer
    arrives incrementally. Because a partial JSON object cannot be displayed,
    a streamed answer is Markdown prose and carries no structured findings; use
    :func:`ask` or :func:`review` when you need those.

    Args:
        question: What you want to know.
        task: Which prose task to run. ``ask``, ``chat`` and ``explain``
            support streaming; a task that returns findings does not.
        target: File to focus on.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A :class:`~vibewithai.commands.streaming.ResultStream`: iterate it for the
        answer, then read ``.result`` for the usual
        :class:`~vibewithai.models.CommandResult`.

    Raises:
        ValidationError: If ``task`` cannot stream.

    Example:
        >>> with vibewithai.stream("What does this project do?") as answer:  # doctest: +SKIP
        ...     for chunk in answer:
        ...         print(chunk, end="", flush=True)
        >>> answer.result.cost_usd                                           # doctest: +SKIP
    """
    from vibewithai.commands.streaming import stream_task

    return stream_task(
        task,
        question=question,
        target=target,
        config=config,
        provider=provider,
        model=model,
        temperature=temperature,
    )


@overload
def chat(
    message: str,
    *,
    config: Config | None = ...,
    provider: str | None = ...,
    model: str | None = ...,
    temperature: float | None = ...,
    max_history_tokens: int = ...,
) -> CommandResult: ...


@overload
def chat(
    message: None = ...,
    *,
    config: Config | None = ...,
    provider: str | None = ...,
    model: str | None = ...,
    temperature: float | None = ...,
    max_history_tokens: int = ...,
) -> ChatSession: ...


def chat(
    message: str | None = None,
    *,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
    max_history_tokens: int = 6000,
) -> CommandResult | ChatSession:
    """Discuss the project, once or as a conversation.

    With a message, answers it and returns a result — the one-shot form. Without
    one, returns a :class:`~vibewithai.session.ChatSession` that remembers
    history and reuses project context across turns.

    Args:
        message: What you want to talk about. Omit to start a session.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model.
        temperature: Override sampling temperature.
        max_history_tokens: Session only. Budget for context plus history.

    Returns:
        A :class:`~vibewithai.models.CommandResult` when ``message`` is given,
        otherwise a :class:`~vibewithai.session.ChatSession`.

    Example:
        >>> vibewithai.chat("How should I structure this?")   # doctest: +SKIP
        >>> session = vibewithai.chat()                       # doctest: +SKIP
        >>> session.ask("Explain this project")               # doctest: +SKIP
        >>> session.ask("Can we improve it?")                 # doctest: +SKIP
    """
    if message is None:
        from vibewithai.session import ChatSession

        return ChatSession(
            config=config,
            provider=provider,
            model=model,
            max_history_tokens=max_history_tokens,
        )
    return execute_task(
        "chat",
        question=message,
        config=config,
        provider=provider,
        model=model,
        temperature=temperature,
    )


# --------------------------------------------------------------------------- #
# Version control
# --------------------------------------------------------------------------- #


def commit(
    *,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Write a commit message for the staged changes.

    Reads ``git diff --staged``. Nothing is committed; the message is returned
    for you to use.

    Args:
        apply: Write the message to ``.git/COMMIT_EDITMSG`` so ``git commit``
            picks it up as the default.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts["COMMIT_MSG"]`` holds the message, or an
        errored result when there is nothing staged.
    """
    from vibewithai.config import get_active_config

    active = config or get_active_config()
    diff = _git(["diff", "--staged", "--no-color"], active.project_root)

    if diff is None:
        return _local_error(
            "commit",
            "Not a git repository, or git is not installed.",
            "Run this inside a git repository with git available on PATH.",
        )
    if not diff.strip():
        result = CommandResult(command="commit", status=Status.SKIPPED)
        result.summary = "Nothing is staged. Use `git add` first, then run this again."
        return result

    return execute_task(
        "commit",
        config=active,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
        extra_context=f"Staged diff:\n\n```diff\n{diff[:20000]}\n```",
    )


def changelog(
    *,
    since: str | None = None,
    apply: bool = False,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Generate a changelog entry from commit history.

    Args:
        since: Git ref to start from, e.g. ``"v1.2.0"``. Defaults to the most
            recent tag, or the last 50 commits when the repository has no tags.
        apply: Write the entry to ``CHANGELOG_ENTRY.md``.
        config: Active configuration.
        provider: Force a specific AI provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        A result whose ``artifacts`` hold the changelog entry.
    """
    from vibewithai.config import get_active_config

    active = config or get_active_config()
    start = since or _git(["describe", "--tags", "--abbrev=0"], active.project_root)
    span = f"{start.strip()}..HEAD" if start and start.strip() else "-50"
    log = _git(["log", span, "--no-color", "--pretty=format:%s%n%b%n---"], active.project_root)

    if log is None:
        return _local_error(
            "changelog",
            "Not a git repository, or git is not installed.",
            "Run this inside a git repository with git available on PATH.",
        )
    if not log.strip():
        result = CommandResult(command="changelog", status=Status.SKIPPED)
        result.summary = f"No commits found in range {span}."
        return result

    return execute_task(
        "changelog",
        config=active,
        apply=apply,
        provider=provider,
        model=model,
        temperature=temperature,
        extra_context=f"Commits since {span}:\n\n```\n{log[:20000]}\n```",
    )


# --------------------------------------------------------------------------- #
# Coverage
# --------------------------------------------------------------------------- #


def coverage(
    *,
    config: Config | None = None,
    min_percent: float = 80.0,
) -> CommandResult:
    """Measure test coverage by running the project's test suite.

    Purely local: it runs ``pytest --cov`` and reports the result. No AI is
    involved, and no code is generated — use :func:`test` for that.

    Args:
        config: Active configuration.
        min_percent: Coverage below this is reported as a blocking finding.

    Returns:
        A result whose ``metrics["coverage_percent"]`` holds the total, with a
        finding per under-covered file.
    """
    from vibewithai.config import get_active_config

    active = config or get_active_config()
    result = CommandResult(command="coverage")

    with result_timer() as timer:
        payload = _run_coverage(active)
    timer.apply(result)

    if payload is None:
        return _local_error(
            "coverage",
            "Could not run pytest with coverage.",
            "Install it with `pip install pytest pytest-cov`, then re-run.",
        )

    totals = payload.get("totals", {})
    percent = float(totals.get("percent_covered", 0.0))
    result.add_metric("coverage_percent", round(percent, 2))
    result.add_metric("statements", float(totals.get("num_statements", 0)))
    result.add_metric("missing_lines", float(totals.get("missing_lines", 0)))
    result.score = int(min(100, max(0, percent)))

    for path, data in sorted(payload.get("files", {}).items()):
        file_percent = float(data.get("summary", {}).get("percent_covered", 100.0))
        if file_percent >= min_percent:
            continue
        result.add_finding(
            Finding(
                title=f"{path} is {file_percent:.0f}% covered",
                detail=(
                    f"{data.get('summary', {}).get('missing_lines', 0)} statements are never "
                    f"executed by the test suite, so their behaviour is unverified."
                ),
                severity=Severity.MEDIUM if file_percent >= min_percent / 2 else Severity.HIGH,
                location=_location(path),
                rule_id="COV001",
                source="coverage",
                tags=("testing",),
            )
        )

    result.summary = (
        f"Total coverage {percent:.1f}% "
        f"({len(result.findings)} files below {min_percent:.0f}%)."
    )
    result.status = Status.SUCCESS if percent >= min_percent else Status.FAILED
    return result


def _run_coverage(config: Config) -> dict[str, Any] | None:
    """Run pytest with coverage and return the parsed JSON report."""
    import json
    import sys
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "coverage.json"
        try:
            subprocess.run(  # noqa: S603 - fixed argv, shell=False
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "--cov",
                    f"--cov-report=json:{report}",
                    "-q",
                ],
                cwd=str(config.project_root),
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            _log.warning("coverage run failed", extra={"error": str(exc)})
            return None

        try:
            payload = json.loads(report.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else None
        except (OSError, json.JSONDecodeError):
            return None


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _git(args: list[str], cwd: Path) -> str | None:
    """Run a read-only git command and return stdout, or ``None`` on failure."""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            ["git", *args],  # noqa: S607 - git is resolved from PATH by design
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    return completed.stdout if completed.returncode == 0 else None


def _location(path: str) -> SourceLocation:
    """Build a source location for a coverage path."""
    return SourceLocation(path=path)


def _local_error(command: str, message: str, remediation: str) -> CommandResult:
    """Build an errored result for a failure that needs no exception."""
    result = CommandResult(command=command, status=Status.ERROR, confidence=0.0)
    result.summary = message
    result.error = {
        "code": f"{command}_unavailable",
        "message": message,
        "remediation": remediation,
        "context": {},
    }
    return result
