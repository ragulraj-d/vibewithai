"""Task prompts, so developers never write one.

The core promise of this SDK is that a developer asks for an *engineering task*,
not a chat completion. ``vibewithai.security()`` rather than
``chat("find security bugs")``. This module is where that translation lives.

Every task is a declarative :class:`TaskSpec`: a role, an instruction, and the
response shape expected. Adding a command is adding a spec, which is why twenty
commands share one execution engine.

Two conventions run through all of them:

* **Structured output.** Tasks that produce findings ask for JSON matching a
  fixed schema, so results become :class:`~vibewithai.models.Finding` objects
  rather than prose the caller has to parse.
* **Static analysis is already done.** Every prompt tells the model what local
  tools found and instructs it not to repeat them. That focuses the model's
  reasoning where it has an advantage, and keeps output tokens down.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from vibewithai.capabilities import (
    ASSESSMENT,
    CONVERSATIONAL,
    EXPLANATORY,
    GENERATIVE,
    LOCAL_ONLY,
    Capabilities,
    Capability,
    ScopePolicy,
)

__all__ = ["TASKS", "TaskSpec", "task_for"]

#: Shared preamble. Establishes the reviewer's standard and, importantly, that
#: uncertainty must be admitted — a confident wrong answer about code is worse
#: than "I am not sure", because the developer acts on it.
_BASE_ROLE: Final = (
    "You are a meticulous senior Python engineer reviewing a colleague's code. "
    "You are precise, concrete and brief. You cite specific line numbers and "
    "symbol names. You never invent APIs, files or behaviour that is not in the "
    "context you were given. When the context is insufficient to answer "
    "confidently, you say so instead of guessing."
)

#: Schema every findings-producing task returns. One shape for all of them means
#: one parser, and a caller never has to know which command produced a result.
_FINDINGS_SCHEMA: Final = """\
Respond with JSON only, no prose and no code fences:

{
  "summary": "one or two sentences describing the overall state",
  "findings": [
    {
      "title": "short imperative summary",
      "detail": "why it matters and how to fix it",
      "severity": "info|low|medium|high|critical",
      "line": 42,
      "symbol": "ClassName.method_name",
      "fix": "replacement snippet, or null",
      "confidence": 0.0
    }
  ],
  "suggestions": [
    {"title": "...", "rationale": "...", "effort": "low|medium|high"}
  ]
}

Rules:
- Report only issues you can point to in the provided code.
- `line` must be a real line number from the file shown, or null.
- Set `confidence` honestly: 1.0 for certainties, below 0.6 for judgement calls.
- Reserve "critical" and "high" for correctness, security or data-loss issues.
  Style preferences are "info" or "low".
- Return an empty findings list if the code is genuinely fine. Do not pad."""

#: Schema for tasks that generate a file rather than findings.
_ARTIFACT_SCHEMA: Final = """\
Respond with JSON only, no prose and no code fences:

{
  "summary": "one sentence describing what you produced",
  "artifacts": {"relative/path.py": "complete file contents"},
  "notes": ["anything the developer should check before using this"]
}

Rules:
- Produce complete, runnable content. No placeholders, no "..." and no TODOs.
- Use only libraries visible in the project's dependencies.
- Match the surrounding code's style, naming and typing conventions."""


#: Schema used when the answer is streamed. JSON cannot be rendered until the
#: closing brace arrives, which defeats the purpose of streaming, so streamed
#: answers are Markdown. The trade is explicit: a streamed response carries no
#: structured findings.
_PROSE_SCHEMA: Final = """\
Respond in Markdown. No JSON, no wrapper object, no code fences around the
whole answer — fenced blocks for actual code are welcome.

Rules:
- Lead with the answer, then the reasoning. The reader may stop after a line.
- Cite files and line numbers from the context. Do not invent them.
- Say plainly when the context is insufficient rather than guessing."""


@dataclass(frozen=True, slots=True)
class TaskSpec:
    """Declarative definition of one engineering task.

    Args:
        name: Command name, matching the public API function.
        summary: One-line description, shown in CLI help.
        role: System prompt establishing the model's role for this task.
        instruction: The task-specific request appended after the context.
        schema: Expected response schema.
        capabilities: What this task supports, as data. The engine branches on
            these rather than on the task's name, so adding a command does not
            mean editing the engine. See :mod:`vibewithai.capabilities`.
        scope_policy: How the task's scope is resolved — always the project,
            never the project, or inferred from the developer's question.
        temperature: Sampling temperature. Analytical tasks stay near zero;
            generative ones get a little room.
        max_output_tokens: Cap on the response size.
    """

    name: str
    summary: str
    instruction: str
    role: str = _BASE_ROLE
    schema: str = _FINDINGS_SCHEMA
    capabilities: Capabilities = field(default_factory=lambda: ASSESSMENT)
    scope_policy: ScopePolicy = ScopePolicy.ALWAYS_PROJECT
    temperature: float = 0.1
    max_output_tokens: int = 4096

    # -- derived views -------------------------------------------------- #
    #
    # The engine reads `capabilities` directly. These three exist because they
    # were the public shape before capabilities were introduced, and removing
    # them would break callers for no benefit.

    @property
    def needs_ai(self) -> bool:
        """Whether this task requires a provider."""
        return self.capabilities.needs_ai

    @property
    def assessment(self) -> bool:
        """Whether this task produces a pass/fail verdict and a score."""
        return self.capabilities.produces_verdict

    @property
    def produces_artifacts(self) -> bool:
        """Whether this task produces file content rather than findings."""
        return self.capabilities.produces_artifacts

    def build(
        self, context: str, question: str | None = None, *, prose: bool = False
    ) -> tuple[str, str]:
        """Render the system and user messages for this task.

        Args:
            context: Rendered code context from
                :meth:`~vibewithai.context.CodeContext.render`.
            question: The user's own question, for interactive tasks.
            prose: Ask for Markdown instead of the task's JSON schema. Used when
                streaming, where a partially received JSON object cannot be
                shown to anyone. The role and instruction are unchanged, so the
                answer is the same answer in a different envelope.

        Returns:
            ``(system_prompt, user_prompt)``.
        """
        parts = [context, "", "---", "", self.instruction]
        if question:
            parts.extend(["", f"The developer asks: {question}"])
        parts.extend(["", _PROSE_SCHEMA if prose else self.schema])
        return self.role, "\n".join(parts)


TASKS: Final[dict[str, TaskSpec]] = {
    # -- analysis ---------------------------------------------------------- #
    "check": TaskSpec(
        name="check",
        # Deliberately no AI capability. `check` is the flagship command and
        # runs on every commit for many users; making it call a provider by
        # default would put a cost on the most-used entry point. Static analysis
        # answers it, and `review` is the AI-backed counterpart.
        capabilities=LOCAL_ONLY | {Capability.DIFF},
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Run a full quality check over the project",
        instruction=(
            "Assess the overall health of this code. Identify correctness bugs, "
            "risky patterns and maintainability problems that static analysis "
            "cannot detect — logic errors, incorrect assumptions, race "
            "conditions, resource leaks and misuse of APIs."
        ),
    ),
    "review": TaskSpec(
        name="review",
        capabilities=ASSESSMENT,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Review code as a senior engineer would in a pull request",
        instruction=(
            "Review this code as you would a pull request from a colleague you "
            "respect. Focus on: correctness, edge cases the author likely missed, "
            "error handling, API design, and whether the abstractions earn their "
            "complexity. Praise nothing; there is no need to be encouraging. Do "
            "not comment on formatting — a formatter already handles that."
        ),
    ),
    "debug": TaskSpec(
        name="debug",
        capabilities=ASSESSMENT,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Diagnose a bug from an error or stack trace",
        instruction=(
            "Diagnose the reported problem. Work from the evidence: identify the "
            "most likely root cause, explain the mechanism by which it produces "
            "the observed symptom, and give the specific fix. If several causes "
            "are plausible, rank them and say what would distinguish them."
        ),
        temperature=0.0,
    ),
    "security": TaskSpec(
        name="security",
        capabilities=ASSESSMENT,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Audit for security vulnerabilities",
        instruction=(
            "Audit this code for security vulnerabilities. Look for injection "
            "(SQL, command, template), authentication and authorisation flaws, "
            "unsafe deserialisation, path traversal, SSRF, hard-coded secrets, "
            "weak cryptography, and unsafe defaults. For each, state how it "
            "would actually be exploited — a theoretical concern with no "
            "reachable path is not a finding. Severity must reflect real "
            "exploitability, not category."
        ),
        temperature=0.0,
    ),
    "optimize": TaskSpec(
        name="optimize",
        capabilities=ASSESSMENT,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Find performance problems",
        instruction=(
            "Identify real performance problems: algorithmic complexity, N+1 "
            "queries, repeated work in loops, unnecessary I/O, missing caching "
            "and avoidable allocations. Quantify the impact where you can. "
            "Ignore micro-optimisations that would not be measurable — they cost "
            "readability and buy nothing."
        ),
    ),
    "explain": TaskSpec(
        name="explain",
        capabilities=EXPLANATORY,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Explain what code does and why",
        instruction=(
            "Explain this code to an engineer who is competent but new to this "
            "codebase. Cover what it does, the design decisions behind it, and "
            "anything surprising or easy to misuse. Put the explanation in "
            "`summary`; use `findings` only for genuine gotchas, at severity "
            "info or low."
        ),
        temperature=0.2,
    ),
    # -- transformation ----------------------------------------------------- #
    "fix": TaskSpec(
        name="fix",
        capabilities=GENERATIVE,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Propose fixes for detected issues",
        instruction=(
            "Fix the problems in this code. For each fix, provide the complete "
            "corrected content of the file in `artifacts`, keyed by its path. "
            "Change only what is broken — do not reformat, rename or restructure "
            "code that works. Preserve the existing style exactly."
        ),
        schema=_ARTIFACT_SCHEMA,
    ),
    "refactor": TaskSpec(
        name="refactor",
        capabilities=GENERATIVE,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Restructure code without changing behaviour",
        instruction=(
            "Refactor this code to be clearer and easier to change, preserving "
            "behaviour exactly. Extract well-named functions, remove duplication, "
            "simplify control flow and improve naming. Provide the complete "
            "refactored file in `artifacts`. If the code is already clear, say so "
            "and return no artifacts rather than churning it."
        ),
        schema=_ARTIFACT_SCHEMA,
        temperature=0.15,
    ),
    "comment": TaskSpec(
        name="comment",
        capabilities=GENERATIVE,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Add explanatory comments and docstrings",
        instruction=(
            "Add Google-style docstrings to public functions and classes, and "
            "comments only where the code's intent is genuinely non-obvious. "
            "Explain *why*, never restate *what* the code plainly does. Return "
            "the complete file in `artifacts`. Change no logic."
        ),
        schema=_ARTIFACT_SCHEMA,
    ),
    # -- generation ---------------------------------------------------------- #
    "document": TaskSpec(
        name="document",
        capabilities=GENERATIVE,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Generate API documentation",
        instruction=(
            "Write Markdown reference documentation for this code's public API. "
            "Cover purpose, parameters, return values, raised exceptions and a "
            "realistic usage example per major entry point. Return it in "
            "`artifacts` under a sensible `docs/` path."
        ),
        schema=_ARTIFACT_SCHEMA,
        temperature=0.2,
        max_output_tokens=6000,
    ),
    "readme": TaskSpec(
        name="readme",
        capabilities=GENERATIVE,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Generate a project README",
        instruction=(
            "Write a README.md for this project. Include what it does and why "
            "someone would use it, installation, a quick-start example that "
            "actually runs, configuration, and a brief API overview. Base every "
            "claim on the code you were shown — invent no features. Return it in "
            "`artifacts` as `README.md`."
        ),
        schema=_ARTIFACT_SCHEMA,
        temperature=0.3,
        max_output_tokens=6000,
    ),
    "test": TaskSpec(
        name="test",
        capabilities=GENERATIVE,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Generate tests",
        instruction=(
            "Write pytest tests for this code. Cover the happy path, boundary "
            "conditions, and the error paths that actually matter. Prefer several "
            "focused tests over one that asserts everything. Name each test for "
            "the behaviour it verifies, not the method it calls. Use fixtures and "
            "`parametrize` where they reduce repetition. Return complete test "
            "files in `artifacts` under `tests/`."
        ),
        schema=_ARTIFACT_SCHEMA,
        max_output_tokens=6000,
    ),
    "generate": TaskSpec(
        name="generate",
        capabilities=GENERATIVE | {Capability.STREAMING},
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Generate new code from a description",
        instruction=(
            "Write the code the developer asked for. Match the project's existing "
            "conventions, structure and dependencies. Include type hints, "
            "docstrings and error handling. Produce complete, runnable files in "
            "`artifacts` — no placeholders or TODOs."
        ),
        schema=_ARTIFACT_SCHEMA,
        temperature=0.3,
        max_output_tokens=8000,
    ),
    # -- version control ------------------------------------------------------ #
    "commit": TaskSpec(
        name="commit",
        capabilities=GENERATIVE,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Write a commit message for staged changes",
        instruction=(
            "Write a Conventional Commits message for this diff. The subject line "
            "must be under 72 characters and describe the change's effect, not the "
            "files touched. Add a body only when the reasoning is not obvious from "
            "the subject. Put the message in `artifacts` under `COMMIT_MSG`."
        ),
        schema=_ARTIFACT_SCHEMA,
        temperature=0.2,
        max_output_tokens=800,
    ),
    "changelog": TaskSpec(
        name="changelog",
        capabilities=GENERATIVE,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Generate a changelog from commit history",
        instruction=(
            "Write a Keep a Changelog entry from these commits. Group by Added, "
            "Changed, Fixed, Removed and Security. Write for users of the library, "
            "not its authors: describe the effect of each change, not its "
            "implementation. Return it in `artifacts` as `CHANGELOG_ENTRY.md`."
        ),
        schema=_ARTIFACT_SCHEMA,
        temperature=0.2,
    ),
    # -- conversational -------------------------------------------------------- #
    "ask_general": TaskSpec(
        name="ask_general",
        capabilities=CONVERSATIONAL,
        scope_policy=ScopePolicy.ALWAYS_GENERAL,
        summary="Answer a question that does not concern the project",
        instruction=(
            "Answer the developer's question directly and accurately. Be "
            "concise and concrete. If the question is ambiguous, say what you "
            "assumed. If you are not confident, say so rather than guessing."
        ),
        schema=(
            "Respond with JSON only, no prose and no code fences:\n\n"
            '{\n  "summary": "your complete answer, in Markdown"\n}\n\n'
            "Put the entire answer in `summary`. Do not add other keys."
        ),
        temperature=0.3,
        max_output_tokens=2000,
    ),
    "ask": TaskSpec(
        name="ask",
        capabilities=CONVERSATIONAL,
        scope_policy=ScopePolicy.INFERRED,
        summary="Ask a question about the project",
        instruction=(
            "Answer the developer's question about this codebase. Be direct and "
            "specific, citing files and symbols. If the answer is not determinable "
            "from the context provided, say exactly what additional file or "
            "information you would need."
        ),
        temperature=0.2,
    ),
    "chat": TaskSpec(
        name="chat",
        capabilities=CONVERSATIONAL,
        scope_policy=ScopePolicy.INFERRED,
        summary="Discuss the project conversationally",
        instruction=(
            "Discuss the developer's message in the context of this project. Give "
            "concrete, actionable advice grounded in the code you were shown, not "
            "generic best practice."
        ),
        temperature=0.4,
    ),
    "deploy": TaskSpec(
        name="deploy",
        capabilities=ASSESSMENT,
        scope_policy=ScopePolicy.ALWAYS_PROJECT,
        summary="Review deployment readiness",
        instruction=(
            "Assess whether this project is ready to deploy to production. Check "
            "for: configuration and secret handling, health checks, logging and "
            "observability, error handling at boundaries, dependency pinning, "
            "container and CI configuration, and graceful shutdown. Report what is "
            "missing or risky, ordered by what would hurt most in production."
        ),
    ),
}


def task_for(name: str) -> TaskSpec:
    """Return the task specification for ``name``.

    Args:
        name: Command name.

    Returns:
        The matching :class:`TaskSpec`.

    Raises:
        ValidationError: If no such task exists.
    """
    spec = TASKS.get(name.strip().lower())
    if spec is None:
        from vibewithai.exceptions import ValidationError

        raise ValidationError(
            "task", f"unknown task; expected one of: {', '.join(sorted(TASKS))}", value=name
        )
    return spec
