"""Renderers for the formats CI systems already understand.

A result that only renders to a terminal is a result a pipeline cannot use.
These three formats are the ones that make findings appear where a developer is
already looking, without anyone building an integration:

* **SARIF 2.1.0** — GitHub Code Scanning, Azure DevOps and most IDE security
  panels. Findings become entries in the Security tab, annotated on the exact
  lines of a pull request, and are tracked across runs rather than re-reported.
* **JUnit XML** — every CI system's test-report view. A failing quality gate
  shows up beside failing tests instead of buried in a log.
* **GitHub workflow commands** — inline annotations from a plain ``run:`` step,
  with no token, no permissions and no upload.

All three are pure functions over :class:`~vibewithai.models.CommandResult`, so
one run feeds all of them. None of them raises for an odd result: a report that
crashes the pipeline that was meant to report on the code is worse than a report
that says less than it could.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Final
from xml.sax.saxutils import escape, quoteattr

from vibewithai.models import Severity, Status

if TYPE_CHECKING:
    from collections.abc import Iterable

    from vibewithai.models import CommandResult, Finding

__all__ = ["render_github", "render_junit", "render_sarif"]

#: SARIF is versioned, and consumers validate against the declared schema.
SARIF_VERSION: Final = "2.1.0"
SARIF_SCHEMA: Final = (
    "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/Schemata/sarif-schema-2.1.0.json"
)

#: SARIF defines exactly four levels. Anything finer has to be expressed through
#: ``security-severity`` below.
_SARIF_LEVELS: Final[dict[Severity, str]] = {
    Severity.CRITICAL: "error",
    Severity.HIGH: "error",
    Severity.MEDIUM: "warning",
    Severity.LOW: "note",
    Severity.INFO: "note",
}

#: GitHub Code Scanning sorts and filters on this rather than on ``level``, which
#: only has four values. Without it, a critical finding and a low one both
#: appear as "error" with no way to tell them apart in the Security tab.
_SECURITY_SEVERITY: Final[dict[Severity, str]] = {
    Severity.CRITICAL: "9.5",
    Severity.HIGH: "7.5",
    Severity.MEDIUM: "5.0",
    Severity.LOW: "3.0",
    Severity.INFO: "1.0",
}

#: GitHub workflow commands have three levels and no others.
_GITHUB_LEVELS: Final[dict[Severity, str]] = {
    Severity.CRITICAL: "error",
    Severity.HIGH: "error",
    Severity.MEDIUM: "warning",
    Severity.LOW: "notice",
    Severity.INFO: "notice",
}

#: Characters XML 1.0 cannot represent at all. A tool that emitted one would
#: otherwise produce a file every JUnit parser rejects, losing the whole report
#: over one stray byte.
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _tool_version() -> str:
    """Return the running version, recorded in every report."""
    from vibewithai.__about__ import __version__

    return __version__


# --------------------------------------------------------------------------- #
# SARIF
# --------------------------------------------------------------------------- #


def render_sarif(result: CommandResult) -> str:
    """Render a result as SARIF 2.1.0.

    Findings become results; the distinct rules behind them become the tool's
    rule set, so a consumer can describe a rule once and reference it many
    times. Each result carries a partial fingerprint, which is what lets GitHub
    recognise the same finding across runs instead of reporting it as new every
    time the line numbers shift.

    Args:
        result: The result to render.

    Returns:
        SARIF JSON. Valid even when there are no findings — an empty run is how
        a consumer learns that previously reported problems are now fixed.

    Example:
        >>> import json, vibewithai
        >>> report = vibewithai.render(vibewithai.check(), "sarif")  # doctest: +SKIP
        >>> json.loads(report)["version"]                            # doctest: +SKIP
        '2.1.0'
    """
    findings = list(result.findings)
    rules = _sarif_rules(findings)
    index = {rule["id"]: position for position, rule in enumerate(rules)}

    return json.dumps(
        {
            "$schema": SARIF_SCHEMA,
            "version": SARIF_VERSION,
            "runs": [
                {
                    "tool": {
                        "driver": {
                            "name": "vibewithai",
                            "version": _tool_version(),
                            "informationUri": "https://github.com/ragulraj-d/vibewithai",
                            "rules": rules,
                        }
                    },
                    "results": [_sarif_result(f, index) for f in findings],
                    "invocations": [
                        {
                            "executionSuccessful": result.status is not Status.ERROR,
                            "exitCode": result.exit_code,
                        }
                    ],
                    "properties": {
                        "command": result.command,
                        "status": result.status.value,
                        "summary": result.summary,
                        **({"score": result.score} if result.score is not None else {}),
                    },
                }
            ],
        },
        indent=2,
    )


def _rule_id(finding: Finding) -> str:
    """Return a stable rule identifier for ``finding``.

    A tool's own identifier is used when it has one. Otherwise the producer and
    a slug of the title stand in, which keeps AI findings groupable without
    inventing an identifier that looks more authoritative than it is.

    Args:
        finding: The finding to identify.

    Returns:
        A rule id containing no whitespace.
    """
    if finding.rule_id:
        return f"{finding.source}/{finding.rule_id}"
    slug = re.sub(r"[^a-z0-9]+", "-", finding.title.lower()).strip("-")[:48]
    return f"{finding.source}/{slug or 'finding'}"


def _sarif_rules(findings: Iterable[Finding]) -> list[dict[str, Any]]:
    """Build the deduplicated rule set referenced by the results."""
    rules: dict[str, dict[str, Any]] = {}
    for finding in findings:
        identifier = _rule_id(finding)
        if identifier in rules:
            continue
        rules[identifier] = {
            "id": identifier,
            "name": finding.rule_id or finding.source,
            "shortDescription": {"text": finding.title},
            "fullDescription": {"text": finding.detail or finding.title},
            "defaultConfiguration": {"level": _SARIF_LEVELS[finding.severity]},
            "properties": {
                "tags": [finding.source, *finding.tags],
                "security-severity": _SECURITY_SEVERITY[finding.severity],
            },
        }
    return list(rules.values())


def _sarif_result(finding: Finding, index: dict[str, int]) -> dict[str, Any]:
    """Convert one finding into a SARIF result."""
    identifier = _rule_id(finding)
    entry: dict[str, Any] = {
        "ruleId": identifier,
        "ruleIndex": index[identifier],
        "level": _SARIF_LEVELS[finding.severity],
        "message": {"text": finding.detail or finding.title},
        "properties": {
            "severity": finding.severity.value,
            "confidence": finding.confidence,
            "source": finding.source,
        },
    }

    location = finding.location
    if location is not None:
        region: dict[str, Any] = {}
        if location.line is not None:
            region["startLine"] = location.line
            if location.end_line is not None:
                region["endLine"] = location.end_line
            if location.column is not None:
                # SARIF columns are 1-indexed; ours are 0-indexed offsets.
                region["startColumn"] = location.column + 1
        physical: dict[str, Any] = {
            "artifactLocation": {"uri": _uri(location.path), "uriBaseId": "%SRCROOT%"}
        }
        if region:
            physical["region"] = region
        entry["locations"] = [{"physicalLocation": physical}]

    entry["partialFingerprints"] = {"vibewithai/v1": _fingerprint(finding)}
    if finding.fix:
        entry["properties"]["fix"] = finding.fix
    return entry


def _fingerprint(finding: Finding) -> str:
    """Return a hash identifying this finding across runs.

    Deliberately excludes the line number. Editing a file above a problem
    changes every line number below it, and a fingerprint that moved with them
    would make GitHub close and reopen the same alert on every unrelated commit.

    Args:
        finding: The finding to fingerprint.

    Returns:
        A short hex digest.
    """
    import hashlib

    path = finding.location.path if finding.location else ""
    symbol = finding.location.symbol if finding.location else None
    material = f"{_rule_id(finding)}|{path}|{symbol or ''}|{finding.title}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _uri(path: str) -> str:
    """Return a path as a SARIF-safe relative URI."""
    return path.replace("\\", "/").lstrip("/")


# --------------------------------------------------------------------------- #
# JUnit
# --------------------------------------------------------------------------- #


def render_junit(result: CommandResult) -> str:
    """Render a result as JUnit XML.

    Each finding becomes a test case that failed, grouped into a suite per
    source file, so a CI test-report view shows quality problems beside failing
    tests rather than in a log nobody opens.

    Findings below the blocking severity are recorded as skipped rather than
    failed: they are worth seeing, but they should not turn a build red on their
    own. That decision belongs to the quality gate, which has already been
    applied to :attr:`~vibewithai.models.CommandResult.status`.

    Args:
        result: The result to render.

    Returns:
        JUnit XML text.
    """
    findings = sorted(result.findings, key=lambda f: (_file_of(f), -f.severity.rank))
    failures = sum(1 for f in findings if _is_failure(f, result))
    skipped = len(findings) - failures

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<testsuites"
        f" name={quoteattr('vibewithai ' + result.command)}"
        f" tests={quoteattr(str(max(len(findings), 1)))}"
        f" failures={quoteattr(str(failures))}"
        f" skipped={quoteattr(str(skipped))}"
        f" errors={quoteattr('1' if result.status is Status.ERROR else '0')}"
        f" time={quoteattr(f'{result.duration:.3f}')}>",
    ]

    if result.status is Status.ERROR:
        lines.extend(_junit_error_suite(result))
    elif not findings:
        lines.extend(_junit_clean_suite(result))
    else:
        for path, group in _grouped(findings):
            lines.extend(_junit_suite(path, group, result))

    lines.append("</testsuites>")
    return "\n".join(lines) + "\n"


def _junit_suite(path: str, findings: list[Finding], result: CommandResult) -> list[str]:
    """Render one file's findings as a suite."""
    failures = sum(1 for f in findings if _is_failure(f, result))
    lines = [
        f"  <testsuite name={quoteattr(path)} tests={quoteattr(str(len(findings)))}"
        f" failures={quoteattr(str(failures))}>"
    ]
    for finding in findings:
        name = _clean(finding.title)
        location = finding.location
        where = f"{path}:{location.line}" if location and location.line else path
        lines.append(
            f"    <testcase classname={quoteattr(path)} name={quoteattr(name)}"
            f" file={quoteattr(path)}"
            + (f" line={quoteattr(str(location.line))}" if location and location.line else "")
            + ">"
        )
        body = escape(_clean(f"{where}\n\n{finding.detail or finding.title}"))
        if _is_failure(finding, result):
            lines.append(
                f"      <failure type={quoteattr(finding.severity.value)}"
                f" message={quoteattr(_clean(finding.title)[:200])}>{body}</failure>"
            )
        else:
            # Carries the same body as a failure. A self-closing element would
            # drop the explanation entirely, so a below-threshold finding would
            # appear in the report with nothing to act on.
            lines.append(
                f"      <skipped message={quoteattr(_clean(finding.title)[:200])}>"
                f"{body}</skipped>"
            )
        lines.append("    </testcase>")
    lines.append("  </testsuite>")
    return lines


def _junit_clean_suite(result: CommandResult) -> list[str]:
    """Render the passing case, which still needs one test case to exist.

    A suite with zero tests is reported by most CI systems as "no results",
    which looks identical to a run that never happened.
    """
    return [
        f'  <testsuite name={quoteattr(result.command)} tests="1" failures="0">',
        f"    <testcase classname={quoteattr(result.command)}"
        f" name={quoteattr(_clean(result.summary) or 'no issues found')}/>",
        "  </testsuite>",
    ]


def _junit_error_suite(result: CommandResult) -> list[str]:
    """Render a failed run, which is an error rather than a set of findings."""
    error = result.error or {}
    message = _clean(str(error.get("message", result.summary)))
    return [
        f'  <testsuite name={quoteattr(result.command)} tests="1" errors="1">',
        f"    <testcase classname={quoteattr(result.command)} name={quoteattr('run')}>",
        f"      <error type={quoteattr(str(error.get('code', 'error')))}"
        f" message={quoteattr(message[:200])}>{escape(message)}</error>",
        "    </testcase>",
        "  </testsuite>",
    ]


def _is_failure(finding: Finding, result: CommandResult) -> bool:
    """Whether a finding should turn the build red.

    Uses the same threshold the result's own status was derived from, so the
    XML and the exit code can never disagree.
    """
    threshold = result.metadata.get("blocking_severity")
    minimum = Severity(threshold) if isinstance(threshold, str) else Severity.HIGH
    return finding.severity >= minimum


def _file_of(finding: Finding) -> str:
    """Return the file a finding belongs to, or a placeholder suite name."""
    return finding.location.path if finding.location else "project"


def _grouped(findings: list[Finding]) -> list[tuple[str, list[Finding]]]:
    """Group findings by file, preserving the sorted order."""
    groups: dict[str, list[Finding]] = {}
    for finding in findings:
        groups.setdefault(_file_of(finding), []).append(finding)
    return list(groups.items())


def _clean(text: str) -> str:
    """Strip characters XML cannot carry."""
    return _ILLEGAL_XML.sub("", text)


# --------------------------------------------------------------------------- #
# GitHub workflow commands
# --------------------------------------------------------------------------- #


def render_github(result: CommandResult) -> str:
    """Render a result as GitHub Actions workflow commands.

    Printed from any ``run:`` step, these become inline annotations on the pull
    request's diff — no token, no permissions, no upload step. Less powerful
    than SARIF, which tracks findings across runs, but it works in a repository
    where Code Scanning is not enabled.

    Args:
        result: The result to render.

    Returns:
        One command per line, plus a summary notice.
    """
    lines: list[str] = []
    for finding in sorted(result.findings, key=lambda f: -f.severity.rank):
        lines.append(_github_command(finding))

    # Keyed on the exit code, not on `ok`: `ok` deliberately treats a failed
    # quality gate as a completed run, but for an annotation the distinction
    # that matters is whether this build should go red.
    level = "error" if result.exit_code != 0 else "notice"
    lines.append(f"::{level} title={_gh(result.command)}::{_gh(result.summary)}")
    return "\n".join(lines) + "\n"


def _github_command(finding: Finding) -> str:
    """Render one finding as an annotation command."""
    parts = [f"title={_gh(finding.title)}"]
    location = finding.location
    if location is not None:
        parts.insert(0, f"file={_gh(location.path)}")
        if location.line is not None:
            parts.insert(1, f"line={location.line}")
            if location.end_line is not None:
                parts.insert(2, f"endLine={location.end_line}")

    message = finding.detail or finding.title
    if finding.rule_id:
        message = f"[{finding.rule_id}] {message}"
    return f"::{_GITHUB_LEVELS[finding.severity]} {','.join(parts)}::{_gh(message)}"


def _gh(text: str) -> str:
    """Escape a value for a workflow command.

    GitHub's own escaping, not URL encoding: a literal newline or ``::`` in a
    message would otherwise end the command early and swallow the rest of it.

    Args:
        text: Raw text.

    Returns:
        The escaped value.
    """
    return (
        text.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(":", "%3A")
        .replace(",", "%2C")
    )
