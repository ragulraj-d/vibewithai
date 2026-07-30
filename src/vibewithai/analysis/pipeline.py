"""Orchestrates static analysis across a project.

Responsibilities:

* Run the configured analyzers, skipping those whose backend is unavailable.
* Batch the subprocess-based tools so each is spawned once, not once per file.
* Run per-file analyzers in parallel.
* Cache results per file content digest, so an unchanged file is never
  re-analysed. This is what makes repeat runs on a large repository near-instant.
* Deduplicate findings that several tools report identically.

Analysis is always local and always runs before any AI call. Most questions are
answered here, for free and deterministically; the model is reserved for the ones
that genuinely need reasoning.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol, cast

from vibewithai.analysis.base import Analyzer, all_analyzers, register_analyzer
from vibewithai.analysis.builtin import AstAnalyzer, SecretAnalyzer, StructureAnalyzer
from vibewithai.analysis.external import BanditAnalyzer, RadonAnalyzer, RuffAnalyzer
from vibewithai.core.cache import Cache, NullCache, cache_key
from vibewithai.core.logging import get_logger
from vibewithai.models import Finding, Severity, SourceLocation

if TYPE_CHECKING:
    from collections.abc import Sequence

    from vibewithai.config import Config
    from vibewithai.scanner import ModuleInfo, ProjectInfo

__all__ = ["ANALYSIS_RULES_VERSION", "AnalysisReport", "analyze_project", "run_analysis"]

_log = get_logger(__name__)

#: Version of the analyzer rule set, embedded in every cache key.
#:
#: Without this, changing a rule leaves stale results in the cache forever: the
#: file digest is unchanged, so the old findings are served indefinitely and the
#: fix appears not to work. **Bump this whenever analyzer logic changes.**
ANALYSIS_RULES_VERSION: Final = 2

#: Maximum length of a rule-like prefix, such as ``F401`` or ``B102``.
_RULE_PREFIX_MAX_LENGTH: Final = 8


class _BatchAnalyzer(Protocol):
    """An analyzer that can process many modules in one call."""

    name: str

    def available(self) -> bool:
        """Whether the backend is installed."""
        ...

    def analyze_many(self, modules: Sequence[ModuleInfo], config: Config) -> list[Finding]:
        """Analyse a batch of modules."""
        ...


@dataclass(slots=True)
class AnalysisReport:
    """Aggregated output of a static-analysis run.

    Args:
        findings: Every deduplicated finding.
        analyzers_run: Names of analyzers that produced results.
        analyzers_skipped: Names of analyzers whose backend was unavailable.
        files_analyzed: Number of files inspected this run.
        files_cached: Number of files served from cache.
        duration: Wall-clock seconds.
    """

    findings: list[Finding] = field(default_factory=list)
    analyzers_run: list[str] = field(default_factory=list)
    analyzers_skipped: list[str] = field(default_factory=list)
    files_analyzed: int = 0
    files_cached: int = 0
    duration: float = 0.0

    @property
    def cache_hit_rate(self) -> float:
        """Fraction of files served from cache, in ``[0.0, 1.0]``."""
        total = self.files_analyzed + self.files_cached
        return round(self.files_cached / total, 3) if total else 0.0

    def metrics(self) -> dict[str, float]:
        """Return headline numbers for the result object."""
        return {
            "findings": float(len(self.findings)),
            "files_analyzed": float(self.files_analyzed),
            "files_cached": float(self.files_cached),
            "cache_hit_rate": self.cache_hit_rate,
            "analysis_seconds": round(self.duration, 3),
        }


def _default_analyzers() -> None:
    """Register the built-in analyzers exactly once."""
    for analyzer in (
        AstAnalyzer(),
        SecretAnalyzer(),
        RuffAnalyzer(),
        BanditAnalyzer(),
        RadonAnalyzer(),
    ):
        register_analyzer(analyzer)


_default_analyzers()

#: Names registered by :func:`_default_analyzers`. Anything else in the registry
#: arrived from a plugin or a direct :func:`register_analyzer` call, and is
#: treated as opt-out rather than opt-in — see :func:`_wanted`.
#:
#: Derived from every *registered* analyzer, not every available one: on a
#: machine without bandit installed, an availability-filtered set would omit it,
#: and `_wanted` would then mistake a built-in for a plugin and run it
#: unconditionally.
_BUILTIN_ANALYZERS: Final[frozenset[str]] = frozenset(a.name for a in all_analyzers())

#: Guards one-time plugin discovery. Entry-point scanning costs a few
#: milliseconds and must not happen at import, but must happen before the first
#: analysis or a plugin analyzer would never run.
_plugins_loaded = False
_plugin_lock = threading.Lock()


def _load_plugins() -> None:
    """Discover plugin analyzers once, on the first analysis of the process.

    Not done at import: :mod:`vibewithai` promises a fast, side-effect-free
    import, and scanning entry points is neither. Not left to the caller
    either — an installed plugin that silently does nothing until someone
    remembers to call :func:`~vibewithai.plugins.discover_plugins` is a plugin
    system in name only.
    """
    global _plugins_loaded  # noqa: PLW0603 - one-time process-wide initialisation
    # The lock is taken unconditionally rather than double-checked. It is
    # uncontended after the first call and costs nanoseconds against an analysis
    # run measured in milliseconds, and the guarded version reads as dead code
    # to a type checker that cannot see the racing thread.
    with _plugin_lock:
        if _plugins_loaded:
            return
        _plugins_loaded = True
        from vibewithai.plugins import discover_plugins

        loaded = discover_plugins()
        if loaded:
            _log.info("loaded analysis plugins", extra={"plugins": ", ".join(loaded)})


def _wanted(name: str, requested: set[str], disabled: set[str], *, explicit: bool) -> bool:
    """Decide whether an analyzer should run.

    Built-in analyzers are opt-in through ``analysis.analyzers``, which has a
    sensible default. A plugin analyzer is opt-*out*: installing it and letting
    it register was already the explicit act, and requiring the name to be
    repeated in config is a step everyone forgets. Either kind is silenced by
    ``analysis.disable``.

    Args:
        name: Analyzer name.
        requested: Names the configuration asked for, plus the safety checks.
        disabled: Names the configuration asked to skip.
        explicit: Whether the caller passed an analyzer list directly, in which
            case it is honoured exactly — a caller naming three analyzers means
            three, not three plus whatever is installed.

    Returns:
        Whether to run it.
    """
    if name in disabled:
        return False
    if name in requested:
        return True
    return not explicit and name not in _BUILTIN_ANALYZERS


def run_analysis(  # noqa: PLR0915 - cache-aware analyzer orchestration is intentionally linear.
    project: ProjectInfo,
    config: Config,
    *,
    cache: Cache | None = None,
    analyzers: Sequence[str] | None = None,
) -> AnalysisReport:
    """Run static analysis over a scanned project.

    Args:
        project: The scanned project.
        config: Active configuration, supplying the analyzer list and worker count.
        cache: Result cache. Defaults to a :class:`~vibewithai.core.cache.NullCache`.
        analyzers: Restrict the run to these analyzer names. Defaults to
            ``config.analysis.analyzers``.

    Returns:
        The aggregated :class:`AnalysisReport`.

    Example:
        >>> from vibewithai.scanner import scan_project      # doctest: +SKIP
        >>> report = run_analysis(scan_project("."), config)  # doctest: +SKIP
        >>> report.metrics()["findings"] >= 0                 # doctest: +SKIP
        True
    """
    started = time.perf_counter()
    store: Cache = cache if cache is not None else NullCache()
    _load_plugins()

    requested = {n.strip().lower() for n in (analyzers or config.analysis.analyzers)}
    # `secrets` and `structure` are safety checks, not opt-in style preferences:
    # silently omitting them because a config lists only linters would be wrong.
    requested |= {"secrets", "structure"}
    disabled = {n.strip().lower() for n in config.analysis.disable}

    report = AnalysisReport()
    selected: list[Analyzer] = []

    for analyzer in all_analyzers():
        if not _wanted(analyzer.name, requested, disabled, explicit=analyzers is not None):
            continue
        if not analyzer.available():
            report.analyzers_skipped.append(analyzer.name)
            _log.debug("analyzer unavailable, skipping", extra={"analyzer": analyzer.name})
            continue
        selected.append(analyzer)

    modules = list(project.modules)
    collected: list[Finding] = []

    batch_analyzers = [a for a in selected if hasattr(a, "analyze_many")]
    single_analyzers = [a for a in selected if not hasattr(a, "analyze_many")]

    # Split modules into cached and fresh, per analyzer, so a partial edit only
    # re-runs the tools on the files that actually changed.
    for analyzer in batch_analyzers:
        fresh, cached_findings, hits = _partition(modules, analyzer.name, store, config)
        collected.extend(cached_findings)
        if fresh:
            produced = _safe_batch(cast("_BatchAnalyzer", analyzer), fresh, config)
            _store_per_file(produced, fresh, analyzer.name, store, config)
            collected.extend(produced)
        report.files_cached += hits
        report.files_analyzed += len(fresh)
        report.analyzers_run.append(analyzer.name)

    if single_analyzers:
        workers = config.analysis.effective_workers
        for analyzer in single_analyzers:
            fresh, cached_findings, hits = _partition(modules, analyzer.name, store, config)
            collected.extend(cached_findings)
            report.files_cached += hits
            report.files_analyzed += len(fresh)
            if not fresh:
                report.analyzers_run.append(analyzer.name)
                continue
            if len(fresh) > 1 and workers > 1:
                with ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="vibe-analyze"
                ) as pool:
                    results = list(
                        pool.map(
                            lambda m, current=analyzer: _safe_single(current, m, config), fresh
                        )
                    )
            else:
                results = [_safe_single(analyzer, m, config) for m in fresh]
            for module, produced in zip(fresh, results, strict=True):
                store.set(_key(analyzer.name, module, config), [f.to_dict() for f in produced])
                collected.extend(produced)
            report.analyzers_run.append(analyzer.name)

    structure = StructureAnalyzer(project)
    if structure.available() and "structure" in requested:
        collected.extend(structure.analyze_project(project))
        report.analyzers_run.append(structure.name)

    report.findings = _deduplicate(collected)
    report.duration = time.perf_counter() - started
    _log.info(
        "analysis complete",
        extra={
            "findings": len(report.findings),
            "analyzed": report.files_analyzed,
            "cached": report.files_cached,
            "seconds": round(report.duration, 3),
        },
    )
    return report


def _key(analyzer: str, module: ModuleInfo, config: Config) -> str:
    """Build a cache key from the analyzer and the file's content digest.

    Two things participate: the file's content digest, so editing a file
    invalidates exactly that file's entry; and
    :data:`ANALYSIS_RULES_VERSION`, so changing a rule invalidates every entry.
    """
    return cache_key(
        module.path,
        module.digest,
        ANALYSIS_RULES_VERSION,
        config.analysis.blocking_severity.value,
        namespace=f"analysis-{analyzer}",
    )


def _partition(
    modules: Sequence[ModuleInfo], analyzer: str, store: Cache, config: Config
) -> tuple[list[ModuleInfo], list[Finding], int]:
    """Split modules into those needing analysis and those already cached.

    Args:
        modules: Candidate modules.
        analyzer: Analyzer name, part of the cache key.
        store: Result cache.
        config: Active configuration.

    Returns:
        ``(fresh_modules, cached_findings, hit_count)``.
    """
    fresh: list[ModuleInfo] = []
    cached: list[Finding] = []
    hits = 0
    for module in modules:
        payload = store.get(_key(analyzer, module, config))
        if payload is None:
            fresh.append(module)
            continue
        hits += 1
        cached.extend(_findings_from(payload))
    return fresh, cached, hits


def _store_per_file(
    findings: Sequence[Finding],
    modules: Sequence[ModuleInfo],
    analyzer: str,
    store: Cache,
    config: Config,
) -> None:
    """Cache batch results per file so a later partial run reuses them.

    A batch tool returns findings for many files at once; they are re-grouped by
    path here, and files with no findings are cached as empty so a clean file is
    not re-analysed forever.
    """
    grouped: dict[str, list[Finding]] = {m.path: [] for m in modules}
    for finding in findings:
        path = finding.location.path if finding.location else ""
        if path in grouped:
            grouped[path].append(finding)
    for module in modules:
        store.set(_key(analyzer, module, config), [f.to_dict() for f in grouped[module.path]])


def _findings_from(payload: object) -> list[Finding]:
    """Rebuild findings from a cached payload, tolerating a stale schema."""
    if not isinstance(payload, list):
        return []
    rebuilt: list[Finding] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            location = item.get("location")
            rebuilt.append(
                Finding(
                    title=str(item["title"]),
                    detail=str(item.get("detail", "")),
                    severity=Severity(item.get("severity", "info")),
                    location=SourceLocation(**location) if isinstance(location, dict) else None,
                    rule_id=item.get("rule_id"),
                    source=str(item.get("source", "cache")),
                    confidence=float(item.get("confidence", 1.0)),
                    fix=item.get("fix"),
                    tags=tuple(item.get("tags", ())),
                )
            )
        except (KeyError, TypeError, ValueError):
            # A cache entry written by an older version: ignore it rather than
            # fail. The file will simply be re-analysed.
            continue
    return rebuilt


def _safe_batch(
    analyzer: _BatchAnalyzer, modules: Sequence[ModuleInfo], config: Config
) -> list[Finding]:
    """Run a batch analyzer, converting any crash into zero findings."""
    try:
        return analyzer.analyze_many(modules, config)
    except Exception as exc:
        _log.warning("analyzer crashed", extra={"analyzer": analyzer.name, "error": str(exc)})
        return []


def _safe_single(analyzer: Analyzer, module: ModuleInfo, config: Config) -> list[Finding]:
    """Run a per-file analyzer, converting any crash into zero findings."""
    try:
        return analyzer.analyze(module, config)
    except Exception as exc:
        _log.warning(
            "analyzer crashed",
            extra={"analyzer": analyzer.name, "file": module.path, "error": str(exc)},
        )
        return []


def _deduplicate(findings: Sequence[Finding]) -> list[Finding]:
    """Remove duplicate findings, keeping the most severe of each.

    Several tools legitimately report the same problem — Ruff's ``S102`` and
    Bandit's ``B102`` both flag ``exec``. Showing it twice makes a report look
    padded and erodes trust in the count.

    Args:
        findings: Raw findings from every analyzer.

    Returns:
        Deduplicated findings, most severe first, then by location.
    """
    best: dict[tuple[str, int | None, str], Finding] = {}
    for finding in findings:
        location = finding.location
        key = (
            location.path if location else "",
            location.line if location else None,
            _normalise(finding.title),
        )
        existing = best.get(key)
        if existing is None or finding.severity > existing.severity:
            best[key] = finding
    return sorted(
        best.values(),
        key=lambda f: (-f.severity.rank, str(f.location or ""), f.title),
    )


def _normalise(title: str) -> str:
    """Reduce a title to a comparable form for duplicate detection."""
    lowered = title.lower()
    # Drop a leading rule code so `F401: unused import` and `unused import` match.
    if ":" in lowered:
        head, _, tail = lowered.partition(":")
        if len(head) <= _RULE_PREFIX_MAX_LENGTH and any(c.isdigit() for c in head):
            lowered = tail
    return " ".join(lowered.split())[:80]


def analyze_project(
    root: str | None = None,
    *,
    config: Config | None = None,
    cache: Cache | None = None,
) -> tuple[ProjectInfo, AnalysisReport]:
    """Scan and analyse a project in one call.

    Args:
        root: Project root. Defaults to the configured root.
        config: Active configuration. Loaded if omitted.
        cache: Result cache. A disk cache is used when caching is enabled.

    Returns:
        The scanned project and its analysis report.
    """
    from vibewithai.config import get_active_config
    from vibewithai.scanner import scan_project

    resolved = config or get_active_config()
    project = scan_project(root, config=resolved)

    store = cache
    if store is None:
        store = _build_cache(resolved)
    return project, run_analysis(project, resolved, cache=store)


def _build_cache(config: Config) -> Cache:
    """Return a disk cache when enabled, otherwise a null cache."""
    if not config.cache.enabled:
        return NullCache()
    from vibewithai.config import cache_dir
    from vibewithai.core.cache import DiskCache

    return DiskCache(
        config.cache.directory or cache_dir(),
        default_ttl=config.cache.ttl,
        max_entries=config.cache.max_entries,
    )
