"""Builds compact, relevant prompts within a token budget.

The single most important thing this module does is *not* send the whole
repository. Uploading a project is slow, expensive, and actively harmful to
answer quality — a model given 200 files reasons worse about the one that
matters than a model given that file plus its three real collaborators.

Relevance ranking
-----------------
Given a target file, related code is scored and admitted in this order:

1. **The target itself** — always included, never truncated away entirely.
2. **Static-analysis findings** for the target — the model is told what local
   tools already know, so it spends its reasoning on what they cannot determine.
3. **Direct imports** from within the project — the definitions the target calls.
4. **Importers** of the target — its callers, which reveal expected behaviour.
5. **The matching test module** — the clearest available specification.
6. **Project summary** — frameworks and layout, a few dozen tokens.

Each candidate is included as a *signature-level skeleton* rather than full
source, unless it is the target. A skeleton costs roughly a tenth of the tokens
and carries almost all the information a reviewer needs about a collaborator.

Everything is measured against the budget as it is assembled, and admission stops
when the budget is reached — so a prompt is never rejected by the provider for
being too long.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import ContextBuildError
from vibewithai.utils.fs import read_text
from vibewithai.utils.text import estimate_tokens, truncate_lines

if TYPE_CHECKING:
    from collections.abc import Sequence

    from vibewithai.config import Config
    from vibewithai.models import Finding
    from vibewithai.scanner import ModuleInfo, ProjectInfo

__all__ = ["CodeContext", "build_context"]

_log = get_logger(__name__)

#: Share of the budget reserved for the target file itself. The rest is spent on
#: collaborators, so a large target never crowds out all supporting context.
_TARGET_SHARE: Final = 0.55

#: Maximum source lines kept from any single supporting file.
_SUPPORT_LINE_LIMIT: Final = 60

#: Maximum findings included. Beyond this the list stops being a signal.
_MAX_FINDINGS: Final = 25

#: In-project dependencies admitted per target. Beyond a handful, added files
#: dilute the target rather than explain it.
_MAX_LOCAL_IMPORTS: Final = 4


@dataclass(slots=True)
class CodeContext:
    """An assembled prompt context, ready to be rendered.

    Args:
        target: Path of the primary file, when the request is file-scoped.
        sections: Ordered ``(heading, body)`` pairs making up the context.
        findings: Static-analysis findings included for the model to build on.
        token_estimate: Conservative token count for the rendered text.
        files_included: Project-relative paths represented in the context.
        truncated: Whether the budget stopped further inclusion.
    """

    target: str | None = None
    sections: list[tuple[str, str]] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    token_estimate: int = 0
    files_included: list[str] = field(default_factory=list)
    truncated: bool = False

    def render(self) -> str:
        """Return the context as Markdown for inclusion in a prompt.

        Returns:
            The formatted context text.
        """
        parts = [f"## {heading}\n\n{body}" for heading, body in self.sections if body.strip()]
        return "\n\n".join(parts)

    def add(self, heading: str, body: str) -> int:
        """Append a section and return its token cost.

        Args:
            heading: Section title.
            body: Section content.

        Returns:
            Estimated tokens the section adds.
        """
        if not body.strip():
            return 0
        self.sections.append((heading, body))
        cost = estimate_tokens(f"## {heading}\n\n{body}")
        self.token_estimate += cost
        return cost

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable summary, excluding the source text itself."""
        return {
            "target": self.target,
            "sections": [heading for heading, _ in self.sections],
            "files_included": list(self.files_included),
            "findings": len(self.findings),
            "token_estimate": self.token_estimate,
            "truncated": self.truncated,
        }

    def __bool__(self) -> bool:
        """Whether any content was assembled."""
        return bool(self.sections)


def build_context(
    project: ProjectInfo,
    config: Config,
    *,
    target: Path | str | None = None,
    findings: Sequence[Finding] = (),
    question: str | None = None,
    budget: int | None = None,
) -> CodeContext:
    """Assemble a relevance-ranked context within a token budget.

    Args:
        project: The scanned project.
        config: Active configuration, supplying ``max_context_tokens``.
        target: File the request is about. ``None`` builds a project-level
            overview instead.
        findings: Static-analysis findings to hand to the model, so it does not
            re-derive what local tools already established.
        question: The user's question, used to bias which findings are included.
        budget: Token budget. Defaults to ``config.max_context_tokens``.

    Returns:
        The assembled :class:`CodeContext`.

    Raises:
        ContextBuildError: If ``target`` is given but is not part of the project.

    Example:
        >>> ctx = build_context(project, config, target="src/app.py")  # doctest: +SKIP
        >>> ctx.token_estimate <= config.max_context_tokens            # doctest: +SKIP
        True
    """
    limit = budget or config.max_context_tokens
    context = CodeContext()

    context.add("Project", _project_summary(project))

    if target is None:
        _add_project_overview(context, project, limit)
        context.findings = _select_findings(findings, None, question)
        _add_findings(context, context.findings)
        return context

    module = project.module_for(target)
    if module is None:
        raise ContextBuildError(
            f"{target} is not part of the scanned project.",
            remediation="Check the path, or widen `analysis.exclude` if it was skipped.",
            context={"target": str(target), "root": str(project.root)},
        )

    context.target = module.path
    context.findings = _select_findings(findings, module.path, question)

    target_budget = int(limit * _TARGET_SHARE)
    _add_target(context, module, target_budget)
    _add_findings(context, context.findings)

    remaining = limit - context.token_estimate
    if remaining > 0:
        context.truncated = _add_related(context, project, module, remaining)

    _log.debug(
        "context assembled",
        extra={
            "target": module.path,
            "files": len(context.files_included),
            "tokens": context.token_estimate,
            "budget": limit,
            "truncated": context.truncated,
        },
    )
    return context


def _project_summary(project: ProjectInfo) -> str:
    """Render a few lines describing the project. Costs ~40 tokens, worth it."""
    lines = [
        f"- Files: {project.total_files} Python modules, {project.total_lines} lines",
    ]
    if project.frameworks:
        lines.append(f"- Frameworks: {', '.join(sorted(project.frameworks))}")
    if project.packages:
        lines.append(f"- Packages: {', '.join(sorted(project.packages)[:8])}")
    if project.test_modules:
        lines.append(f"- Tests: {len(project.test_modules)} test modules")
    else:
        lines.append("- Tests: none found")
    return "\n".join(lines)


def _add_target(context: CodeContext, module: ModuleInfo, budget: int) -> None:
    """Add the target file's source, trimmed to ``budget`` tokens if needed."""
    try:
        source = read_text(module.absolute)
    except Exception as exc:
        _log.debug("target unreadable, using skeleton", extra={"error": str(exc)})
        context.add(f"File: {module.path} (structure only)", _skeleton(module))
        context.files_included.append(module.path)
        return

    if estimate_tokens(source, code=True) > budget:
        # Line-based truncation keeps the snippet parseable, which matters far
        # more for code than squeezing in a few extra characters.
        keep = max(20, int(budget * 3 / 40))
        source = truncate_lines(source, keep)

    context.add(f"File: {module.path}", f"```python\n{source}\n```")
    context.files_included.append(module.path)


def _skeleton(module: ModuleInfo) -> str:
    """Render a module as signatures only.

    Roughly a tenth the tokens of full source while preserving the interface,
    which is almost all a model needs about a collaborator.

    Args:
        module: Module to summarise.

    Returns:
        A Python-shaped outline.
    """
    lines: list[str] = []
    if module.docstring:
        lines.append(f'"""{module.docstring}"""')
    for name in sorted(module.top_level_imports)[:10]:
        lines.append(f"import {name}")
    if module.imports:
        lines.append("")

    for klass in module.classes:
        bases = f"({', '.join(klass.bases)})" if klass.bases else ""
        lines.append(f"class {klass.name}{bases}:")
        if klass.docstring:
            lines.append(f'    """{klass.docstring}"""')
        for method in klass.methods[:12]:
            prefix = "async def" if method.is_async else "def"
            lines.append(f"    {prefix} {method.name}({', '.join(method.args)}): ...")
        if not klass.methods:
            lines.append("    ...")
        lines.append("")

    for function in module.functions:
        prefix = "async def" if function.is_async else "def"
        lines.append(f"{prefix} {function.name}({', '.join(function.args)}): ...")
        if function.docstring:
            lines.append(f'    """{function.docstring}"""')

    return "\n".join(lines).strip() or "# (no top-level definitions)"


def _select_findings(
    findings: Sequence[Finding], target: str | None, question: str | None = None
) -> list[Finding]:
    """Pick the findings worth showing the model.

    Findings for the target file come first and are never crowded out by
    project-wide ones. Within each group, relevance to ``question`` breaks ties
    ahead of severity — when a developer asks about authentication, a medium
    auth finding is more useful than an unrelated high one.

    Args:
        findings: All available findings.
        target: Target path, or ``None`` for a project-level request.
        question: The developer's question, used to bias selection.

    Returns:
        At most :data:`_MAX_FINDINGS` findings.
    """
    if not findings:
        return []

    terms = _keywords(question)

    def rank(finding: Finding) -> tuple[int, int]:
        return (-_overlap(finding, terms), -finding.severity.rank)

    if target is None:
        return sorted(findings, key=rank)[:_MAX_FINDINGS]

    local = sorted((f for f in findings if f.location and f.location.path == target), key=rank)
    other = sorted(
        (f for f in findings if not (f.location and f.location.path == target)), key=rank
    )
    return [*local, *other][:_MAX_FINDINGS]


def _keywords(question: str | None) -> frozenset[str]:
    """Extract meaningful lowercase terms from a question.

    Args:
        question: The developer's question, if any.

    Returns:
        Terms of four characters or more, excluding common filler words.
    """
    if not question:
        return frozenset()
    import re as _re

    stop = {
        "what",
        "why",
        "how",
        "does",
        "this",
        "that",
        "with",
        "from",
        "have",
        "there",
        "where",
        "when",
        "which",
        "should",
        "would",
        "could",
        "about",
        "code",
        "file",
        "here",
        "into",
        "make",
        "need",
        "want",
        "using",
    }
    words = _re.findall(r"[a-z_]{4,}", question.lower())
    return frozenset(w for w in words if w not in stop)


def _overlap(finding: Finding, terms: frozenset[str]) -> int:
    """Return how many query terms appear in a finding's text.

    Args:
        finding: The finding to score.
        terms: Query terms from :func:`_keywords`.

    Returns:
        Match count; ``0`` when there is no question to compare against.
    """
    if not terms:
        return 0
    haystack = f"{finding.title} {finding.detail} {finding.location or ''}".lower()
    return sum(1 for term in terms if term in haystack)


def _add_findings(context: CodeContext, findings: Sequence[Finding]) -> None:
    """Add known static-analysis findings so the model builds on them."""
    if not findings:
        return
    lines = [
        "Local static analysis already found these. Do not repeat them; use them "
        "as evidence and focus on what static tools cannot determine.",
        "",
    ]
    lines.extend(f"- [{f.severity.value}] {f.location or 'project'}: {f.title}" for f in findings)
    context.add("Known findings", "\n".join(lines))


def _add_related(
    context: CodeContext, project: ProjectInfo, module: ModuleInfo, budget: int
) -> bool:
    """Add collaborators in relevance order until the budget is spent.

    Args:
        context: Context being assembled.
        project: The scanned project.
        module: The target module.
        budget: Tokens still available.

    Returns:
        ``True`` if candidates remained when the budget ran out.
    """
    spent = 0
    seen = {module.path}

    for label, candidate in _ranked_related(project, module):
        if candidate.path in seen:
            continue
        body = _skeleton(candidate)
        if not body:
            continue
        body = truncate_lines(body, _SUPPORT_LINE_LIMIT)
        cost = estimate_tokens(body, code=True)
        if spent + cost > budget:
            return True
        context.add(f"{label}: {candidate.path}", f"```python\n{body}\n```")
        context.files_included.append(candidate.path)
        seen.add(candidate.path)
        spent += cost
    return False


def _ranked_related(project: ProjectInfo, module: ModuleInfo) -> list[tuple[str, ModuleInfo]]:
    """Rank modules related to ``module``, most relevant first.

    Args:
        project: The scanned project.
        module: Target module.

    Returns:
        ``(label, module)`` pairs, ordered by usefulness to a reviewer.
    """
    ranked: list[tuple[str, ModuleInfo]] = []

    test = _matching_test(project, module)
    if test is not None:
        # A test is the clearest statement of intended behaviour available.
        ranked.append(("Test for this file", test))

    ranked.extend(("Imported by this file", dep) for dep in _local_imports(project, module))
    ranked.extend(("Imports this file", user) for user in project.importers_of(module.path)[:4])
    return ranked


def _local_imports(project: ProjectInfo, module: ModuleInfo) -> list[ModuleInfo]:
    """Return in-project modules that ``module`` imports.

    Third-party imports are excluded: the model already knows what ``requests``
    does, and including it would waste the budget.

    Args:
        project: The scanned project.
        module: Target module.

    Returns:
        Up to :data:`_MAX_LOCAL_IMPORTS` in-project dependencies.
    """
    by_stem: dict[str, ModuleInfo] = {}
    for candidate in project.modules:
        stem = Path(candidate.path).stem
        by_stem.setdefault(stem, candidate)
        dotted = candidate.path.replace("/", ".").removesuffix(".py")
        by_stem.setdefault(dotted, candidate)

    found: list[ModuleInfo] = []
    for name in module.imports:
        for part in (name, name.split(".")[-1]):
            imported_module = by_stem.get(part)
            if imported_module is not None and imported_module.path != module.path:
                if imported_module not in found:
                    found.append(imported_module)
                break
        if len(found) >= _MAX_LOCAL_IMPORTS:
            break
    return found


def _matching_test(project: ProjectInfo, module: ModuleInfo) -> ModuleInfo | None:
    """Return the test module that most likely covers ``module``."""
    if module.is_test:
        return None
    stem = Path(module.path).stem
    for test_module in project.test_modules:
        name = Path(test_module.path).stem
        if name in {f"test_{stem}", f"{stem}_test"}:
            return test_module
    return None


def _add_project_overview(context: CodeContext, project: ProjectInfo, budget: int) -> None:
    """Add a project-wide structural overview for requests with no target file.

    Args:
        context: Context being assembled.
        project: The scanned project.
        budget: Token budget for the overview.
    """
    entries: list[str] = []
    # Largest modules first: they carry the most behaviour and are what a
    # question about "the project" is usually really about.
    for module in sorted(project.source_modules, key=lambda m: -m.symbol_count)[:40]:
        symbols = [c.name for c in module.classes] + [f.name for f in module.functions]
        if not symbols:
            continue
        entries.append(f"- `{module.path}` ({module.lines} lines): {', '.join(symbols[:8])}")
        if estimate_tokens("\n".join(entries)) > budget * 0.4:
            context.truncated = True
            break
    if entries:
        context.add("Structure", "\n".join(entries))
        context.files_included.extend(line.split("`")[1] for line in entries if "`" in line)

    if project.entry_points:
        context.add("Entry points", "\n".join(f"- {p}" for p in project.entry_points[:8]))
