"""Turning a model's response into findings, suggestions and artifacts.

Everything here treats the response as untrusted input, because that is what it
is. A model can return valid JSON with the wrong keys, a line number the file
does not have, or a path pointing outside the project — and the response arrives
after the expensive part of the run, so refusing the whole thing over one bad
item wastes the call.

The rule throughout: keep what can be verified, drop what cannot, and say what
was dropped. Silent discarding is how a report ends up shorter than the answer
the model actually gave, with nobody the wiser.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import VibeError
from vibewithai.models import Finding, Severity, SourceLocation, Suggestion

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from vibewithai.config import Config
    from vibewithai.models import CommandResult
    from vibewithai.prompts import TaskSpec

__all__ = ["apply_payload", "parse_response", "report_rejects", "verify_location"]

_log = get_logger(__name__)

#: Matches a fenced code block, so a model that wraps its JSON despite being
#: asked not to is still parsed rather than rejected.
_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)

#: Cap on artifacts accepted from one response, to bound memory and blast radius.
_MAX_ARTIFACTS: Final = 25


def parse_response(text: str) -> dict[str, Any] | None:
    """Extract the JSON object from a model response.

    Models occasionally wrap JSON in a code fence or add a sentence before it,
    despite instructions. Rather than fail, the object is located and parsed —
    a rigid parser would turn a cosmetic deviation into a hard error.

    Args:
        text: Raw response text.

    Returns:
        The parsed object, or ``None`` when no JSON object could be recovered.
    """
    if not text or not text.strip():
        return None

    candidates = [text.strip()]
    fenced = _FENCE.search(text)
    if fenced:
        candidates.insert(0, fenced.group(1))

    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    _log.warning("could not parse a JSON object from the model response")
    return None


def apply_payload(
    result: CommandResult,
    payload: dict[str, Any],
    spec: TaskSpec,
    target: Path | str | None,
    config: Config,
    *,
    apply: bool,
    line_limits: Mapping[str, int] = MappingProxyType({}),
) -> None:
    """Merge a parsed model response into the result.

    Args:
        result: Result being assembled.
        payload: Parsed response.
        spec: Task specification.
        target: Target file, used to attribute findings without a path.
        config: Active configuration.
        apply: Whether artifacts may be written to disk.
        line_limits: Line counts per scanned file, used to reject line numbers
            the file cannot have. Empty means no checking.
    """
    summary = payload.get("summary")
    if isinstance(summary, str) and summary.strip():
        result.summary = summary.strip()

    target_path = str(target) if target else None
    rejected = 0

    raw_findings = _as_list(payload.get("findings"))
    for raw in raw_findings:
        finding = _finding_from(raw, target_path, result.provider)
        if finding is None:
            rejected += 1
            continue
        result.add_finding(verify_location(finding, line_limits))

    raw_suggestions = _as_list(payload.get("suggestions"))
    for raw in raw_suggestions:
        suggestion = _suggestion_from(raw)
        if suggestion is None:
            rejected += 1
            continue
        result.add_suggestion(suggestion)

    report_rejects(result, rejected, len(raw_findings) + len(raw_suggestions))

    notes = _as_list(payload.get("notes"))
    if notes:
        result.metadata["notes"] = [str(n) for n in notes[:10]]

    if spec.capabilities.produces_artifacts:
        _collect_artifacts(result, payload, config, apply=apply)

    ai_findings = [f for f in result.findings if f.source.startswith("ai:")]
    if ai_findings:
        result.confidence = round(sum(f.confidence for f in ai_findings) / len(ai_findings), 3)


def verify_location(finding: Finding, line_limits: Mapping[str, int]) -> Finding:
    """Drop a line number the file cannot possibly have.

    Models invent line numbers, and a finding pointing at line 4,000 of a
    200-line file is worse than one with no line at all: the developer follows
    it, finds nothing, and stops trusting every other finding in the report. The
    finding's text is usually still correct, so the claim is kept and only the
    unsupportable part is removed.

    Args:
        finding: The finding to check.
        line_limits: Line counts for files that were scanned. A file absent from
            the mapping is not checked — an unknown length is not a short one.

    Returns:
        The finding, with an impossible line cleared and the fact recorded.
    """
    location = finding.location
    if location is None or location.line is None:
        return finding
    limit = line_limits.get(location.path)
    if limit is None or location.line <= limit:
        return finding

    _log.debug(
        "dropping an out-of-range line number",
        extra={"path": location.path, "line": location.line, "lines": limit},
    )
    return replace(
        finding,
        location=replace(location, line=None),
        tags=(*finding.tags, "line-unverified"),
    )


def report_rejects(result: CommandResult, rejected: int, total: int) -> None:
    """Record items that could not be read from the response.

    Dropping malformed entries is right — one bad item should not discard the
    rest — but doing it silently is not. A developer comparing "the model found
    nine problems" against six in the report deserves to know where the other
    three went.

    Args:
        result: Result being assembled.
        rejected: How many items could not be built.
        total: How many were offered.
    """
    if not rejected:
        return
    result.metadata["response_rejected"] = rejected
    _log.warning(
        "discarded malformed items from the model response",
        extra={"rejected": rejected, "total": total},
    )
    if rejected >= total:
        result.add_warning(
            "The model's response could not be read: every item it returned was "
            "malformed. Re-running, or using a stronger model, usually fixes this."
        )
    elif rejected * 2 >= total:
        result.add_warning(
            f"{rejected} of {total} items in the model's response were malformed "
            f"and were discarded."
        )


def _collect_artifacts(
    result: CommandResult, payload: dict[str, Any], config: Config, *, apply: bool
) -> None:
    """Record generated artifacts, writing them only when authorised.

    Artifacts are returned as data by default. Writing requires ``apply=True``
    *and* passes through :func:`~vibewithai.utils.fs.safe_write`, which refuses
    paths outside the project root and backs up anything it replaces.

    Args:
        result: Result being assembled.
        payload: Parsed response.
        config: Active configuration.
        apply: Whether writing is authorised.
    """
    raw = payload.get("artifacts")
    if not isinstance(raw, dict):
        return

    for index, (path, content) in enumerate(raw.items()):
        if index >= _MAX_ARTIFACTS:
            result.metadata["artifacts_truncated"] = True
            break
        if not isinstance(content, str) or not content.strip():
            continue
        result.artifacts[str(path)] = content

    if not apply or not result.artifacts:
        if result.artifacts:
            result.metadata["artifacts_written"] = False
            result.summary += (
                f" {len(result.artifacts)} file(s) proposed; "
                f"pass apply=True (or --yes) to write them."
            )
        return

    from vibewithai.utils.fs import safe_write

    written: list[str] = []
    for path, content in result.artifacts.items():
        try:
            destination = safe_write(
                config.project_root / path,
                content,
                root=config.project_root,
                confirmed=True,
                operation=result.command,
            )
        except VibeError as exc:
            _log.warning("artifact not written", extra={"path": path, "error": exc.code})
            result.metadata.setdefault("write_errors", []).append({path: exc.message})
            continue
        written.append(str(destination.relative_to(config.project_root)))

    result.metadata["artifacts_written"] = written
    if written:
        result.summary += f" Wrote {len(written)} file(s)."


def _as_list(value: Any) -> list[Any]:
    """Return ``value`` as a list, tolerating a single item or ``None``."""
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _finding_from(raw: Any, target: str | None, provider: str | None) -> Finding | None:
    """Build a :class:`Finding` from a model-supplied object.

    Invalid entries are dropped rather than raised on: one malformed item in a
    list of twenty should not discard the other nineteen.

    Args:
        raw: The model's finding object.
        target: Target path, used when the model omits one.
        provider: Provider name, recorded in ``source``.

    Returns:
        The finding, or ``None`` if it could not be built.
    """
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip()
    if not title:
        return None

    location = None
    path = raw.get("path") or target
    if path:
        line = raw.get("line")
        location = SourceLocation(
            path=str(path),
            line=int(line) if isinstance(line, int) and line > 0 else None,
            symbol=str(raw["symbol"]) if raw.get("symbol") else None,
        )

    try:
        severity = Severity(str(raw.get("severity", "info")).strip().lower())
    except ValueError:
        severity = Severity.INFO

    confidence = raw.get("confidence", 0.7)
    if not isinstance(confidence, (int, float)) or not 0.0 <= float(confidence) <= 1.0:
        confidence = 0.7

    return Finding(
        title=title[:200],
        detail=str(raw.get("detail") or "").strip(),
        severity=severity,
        location=location,
        source=f"ai:{provider or 'unknown'}",
        confidence=float(confidence),
        fix=str(raw["fix"]) if raw.get("fix") else None,
        tags=("ai",),
    )


def _suggestion_from(raw: Any) -> Suggestion | None:
    """Build a :class:`Suggestion` from a model-supplied object."""
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip()
    if not title:
        return None
    effort = str(raw.get("effort", "low")).strip().lower()
    return Suggestion(
        title=title[:200],
        rationale=str(raw.get("rationale") or "").strip(),
        diff=str(raw["diff"]) if raw.get("diff") else None,
        effort=effort if effort in {"low", "medium", "high"} else "low",
    )
