"""The shared execution engine behind every command.

One pipeline serves all twenty commands:

1. **Scan** the project (cached by file digest).
2. **Analyse** locally with every available static tool.
3. **Decide whether the AI is needed at all.** ``check()`` in offline mode, or a
   project with no findings and no question, may finish here — free and instant.
4. **Build a bounded context** from the target file, its collaborators and the
   findings already established.
5. **Call the model** through the auth manager, which retries transient failures
   and falls back to another provider on rate limits and outages.
6. **Parse the structured response** into findings, suggestions and artifacts.
7. **Return a** :class:`~vibewithai.models.CommandResult`.

Because the differences between commands are entirely declarative
(:mod:`vibewithai.prompts`), the behaviour that matters — caching, error
handling, provider fallback, response validation, artifact safety — is
implemented exactly once and is identical everywhere.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from vibewithai.capabilities import ScopePolicy
from vibewithai.core.cache import Cache, NullCache, cache_key
from vibewithai.core.logging import get_logger, log_context
from vibewithai.events import EventKind, get_event_bus
from vibewithai.exceptions import ContextBuildError, VibeError
from vibewithai.models import (
    CommandResult,
    Finding,
    Severity,
    SourceLocation,
    Status,
    Suggestion,
    TokenUsage,
    result_timer,
)
from vibewithai.prompts import TaskSpec, task_for
from vibewithai.routing import Scope, ScopeDecision

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from vibewithai.analysis import AnalysisReport
    from vibewithai.config import Config
    from vibewithai.providers.base import Completion, Provider
    from vibewithai.providers.streaming import StreamChunk
    from vibewithai.scanner import ProjectInfo

__all__ = ["PreparedPrompt", "build_prompt_for_stream", "execute_task", "finish_stream"]

_log = get_logger(__name__)

#: Matches a fenced code block, so a model that wraps its JSON despite being
#: asked not to is still parsed rather than rejected.
_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)

#: Cap on artifacts accepted from one response, to bound memory and blast radius.
_MAX_ARTIFACTS: Final = 25

#: Routing confidence below which the symbol index is worth consulting. Above
#: it, the lexical tier was decisive and the extra lookup would be pure cost.
_SYMBOL_LOOKUP_THRESHOLD: Final = 0.7


def execute_task(
    name: str,
    *,
    target: Path | str | None = None,
    question: str | None = None,
    config: Config | None = None,
    apply: bool = False,
    provider: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
    extra_context: str | None = None,
    paths: Sequence[Path | str] | None = None,
) -> CommandResult:
    """Run one engineering task end to end.

    Args:
        name: Task name, matching a key in :data:`~vibewithai.prompts.TASKS`.
        target: File to focus on. ``None`` scopes the task to the whole project.
        question: The developer's question, for interactive tasks.
        config: Active configuration. Loaded if omitted.
        apply: Whether generated artifacts may be written to disk. Defaults to
            ``False``: nothing touches the workspace unless explicitly asked.
        provider: Force a specific provider for this call.
        model: Override the model. ``None`` uses the provider's configured one.
        temperature: Override sampling temperature. ``None`` uses the task's,
            which is tuned per task — analytical work sits near zero.
        extra_context: Additional text to include, such as a stack trace or diff.
        paths: Optional project-relative paths to scan instead of the entire project.

    Returns:
        A populated :class:`~vibewithai.models.CommandResult`. Failures are
        returned as an errored result rather than raised, so a caller can always
        inspect ``result.error`` instead of wrapping every call in ``try``.
    """
    bus = get_event_bus()
    result = CommandResult(command=name)
    with (
        result_timer() as timer,
        log_context(command=name),
        bus.span(EventKind.COMMAND_START, name),
    ):
        try:
            result = _run(
                name,
                target=target,
                question=question,
                config=config,
                apply=apply,
                provider=provider,
                model=model,
                temperature=temperature,
                extra_context=extra_context,
                paths=paths,
            )
        except VibeError as exc:
            # `message` is a reserved LogRecord attribute; passing it via extra
            # raises KeyError inside logging itself, which would turn a handled
            # error into an unhandled one at the worst possible moment.
            _log.error("command failed", extra={"error": exc.code, "detail": exc.message})
            result = CommandResult.from_error(name, exc)
        except Exception as exc:
            _log.exception("unexpected command failure")
            result = CommandResult.from_error(name, exc)
    timer.apply(result)
    return result


def _run(
    name: str,
    *,
    target: Path | str | None,
    question: str | None,
    config: Config | None,
    apply: bool,
    provider: str | None,
    model: str | None,
    temperature: float | None,
    extra_context: str | None,
    paths: Sequence[Path | str] | None,
) -> CommandResult:
    """Execute the pipeline. Errors propagate to :func:`execute_task`."""
    from vibewithai.config import get_active_config

    spec = task_for(name)
    active = config or get_active_config()
    result = CommandResult(command=name)

    # Decide what this request needs to see, before doing any of it. A general
    # question must not pay for a scan it will never use.
    bus = get_event_bus()
    decision = _route(spec, question, target, active, diff=paths is not None)
    result.metadata["scope"] = decision.to_dict()
    bus.emit(
        EventKind.SCOPE_RESOLVED,
        name,
        scope=decision.scope.value,
        confidence=decision.confidence,
        reason=decision.reason,
        tier=decision.tier,
    )

    if decision.scope is Scope.GENERAL:
        return _run_general(
            spec, question, active, provider, result, model=model, temperature=temperature
        )

    project, report, cache = _scan_and_analyse(name, active, target, paths)

    result.metrics.update(project.metrics())
    result.metrics.update(report.metrics())
    # A task that produces a verdict carries the project's findings. One that
    # does not carries only its target file's, because project-wide noise does
    # not help answer a question about one file.
    if spec.capabilities.produces_verdict or target is not None:
        result.extend_findings(_scoped(report, target, project))

    # Local analysis alone may be the whole answer. Skipping the model here is
    # what makes `check` free and instant on an unchanged project.
    caps = spec.capabilities
    if not caps.needs_ai or active.offline or not _ai_available():
        return _finish_locally(result, report, active, spec, offline=active.offline)

    return _run_ai_phase(
        spec,
        result,
        project=project,
        report=report,
        cache=cache,
        config=active,
        target=target,
        question=question,
        provider=provider,
        model=model,
        temperature=temperature,
        extra_context=extra_context,
        apply=apply,
    )


def _scan_and_analyse(
    name: str,
    config: Config,
    target: Path | str | None,
    paths: Sequence[Path | str] | None,
) -> tuple[ProjectInfo, AnalysisReport, Cache]:
    """Scan the project and run static analysis over it.

    Args:
        name: Command name, for event attribution.
        config: Active configuration.
        target: File the command was scoped to, validated here.
        paths: Restrict the scan to these paths.

    Returns:
        The scanned project, its analysis report, and the cache both used.

    Raises:
        ContextBuildError: If ``target`` is not part of the project.
    """
    from vibewithai.analysis import run_analysis
    from vibewithai.scanner import scan_project

    bus = get_event_bus()
    with bus.span(EventKind.SCAN_START, name) as scan:
        project = scan_project(config=config, paths=paths)
        scan.update(files=project.total_files, lines=project.total_lines)

    # Validate the target before doing more work. Silently widening the scope to
    # the whole project would make a typo look like a successful run over the
    # wrong thing, which is worse than a clear error.
    if target is not None and project.module_for(target) is None:
        raise ContextBuildError(
            f"{target} is not part of the project at {config.project_root}.",
            remediation=(
                "Check the path is inside the project and not excluded by "
                "`analysis.exclude`, or pass --project-root."
            ),
            context={"target": str(target), "root": str(config.project_root)},
        )

    cache = _build_cache(config)
    with bus.span(EventKind.ANALYSIS_START, name) as analysis:
        report = run_analysis(project, config, cache=cache)
        analysis.update(
            findings=len(report.findings),
            analyzed=report.files_analyzed,
            cached=report.files_cached,
        )
    if report.files_cached:
        bus.emit(EventKind.CACHE_HIT, name, layer="analysis", files=report.files_cached)
    return project, report, cache


def _run_ai_phase(
    spec: TaskSpec,
    result: CommandResult,
    *,
    project: ProjectInfo,
    report: AnalysisReport,
    cache: Cache,
    config: Config,
    target: Path | str | None,
    question: str | None,
    provider: str | None,
    model: str | None,
    temperature: float | None,
    extra_context: str | None,
    apply: bool,
) -> CommandResult:
    """Build the context, call the model, and merge the response.

    Args:
        spec: The task being run.
        result: Result assembled so far, carrying static findings and metrics.
        project: The scanned project.
        report: Static-analysis output, handed to the model as known findings.
        cache: Response cache.
        config: Active configuration.
        target: File the command was scoped to.
        question: The developer's question.
        provider: Force a specific provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.
        extra_context: Extra text such as a stack trace or diff.
        apply: Whether artifacts may be written.

    Returns:
        The completed result.
    """
    bus = get_event_bus()
    name = spec.name

    context = _build_context(project, config, target, report, question)
    if extra_context:
        context.add("Additional context", extra_context)
    result.metadata["context"] = context.to_dict()
    bus.emit(
        EventKind.CONTEXT_BUILT,
        name,
        tokens=context.token_estimate,
        files=len(context.files_included),
        truncated=context.truncated,
    )

    completion = _invoke(
        spec,
        context.render(),
        question,
        config,
        cache,
        provider,
        model=model,
        temperature=temperature,
    )
    result.provider = completion.provider
    result.model = completion.model
    result.usage = completion.usage
    result.cache_hit = completion.finish_reason == "cached"
    result.estimated_cost = _estimate_cost(completion, config)

    if result.cache_hit:
        bus.emit(EventKind.CACHE_HIT, name, layer="ai", provider=completion.provider)

    if context.truncated:
        result.add_warning(
            "The project was larger than the context budget, so some related "
            "files were omitted. Narrow the scope with a target file, or raise "
            "`max_context_tokens`."
        )
    if completion.truncated:
        result.add_warning(
            "The model stopped at its output limit, so the response may be "
            "incomplete. Raise `max_output_tokens` or narrow the scope."
        )

    payload = _parse_response(completion.text)
    if payload is None:
        result.summary = completion.text.strip()[:1000] or "The model returned no usable output."
        result.confidence = 0.3
        result.status = Status.WARNING
        result.metadata["unstructured"] = True
        return result

    _apply_payload(
        result,
        payload,
        spec,
        target,
        config,
        apply=apply,
        line_limits={m.path: m.lines for m in project.modules},
    )
    if spec.capabilities.produces_verdict:
        result.derive_status(blocking=config.analysis.blocking_severity)
        result.derive_score()
    elif result.status is not Status.ERROR:
        # Answering a question or generating a file succeeded if it ran. Scoring
        # it against unrelated lint findings would be meaningless.
        result.status = Status.SUCCESS
    result.derive_source()
    return result


@dataclass(slots=True)
class PreparedPrompt:
    """Everything the streaming path needs after the engine's work is done.

    Carries the rendered prompt out of the pipeline so that streaming can make
    its own provider call without reimplementing routing, scanning, analysis or
    context building. Mutable because the provider and model are only known
    once a provider has been chosen, which happens after this is built.

    Args:
        spec: The task being run.
        system: Rendered system prompt.
        user: Rendered user prompt.
        config: Active configuration.
        prompt_text: The full prompt, for estimating input tokens.
        scoped_project: Whether the project was scanned for this request.
        provider_name: Provider that served the stream, filled in later.
        model_name: Model that served the stream, filled in later.
        usage: Real token usage, when a non-streaming fallback reported it.
    """

    spec: TaskSpec
    system: str
    user: str
    config: Config
    prompt_text: str
    scoped_project: bool
    provider_name: str = ""
    model_name: str = ""
    usage: TokenUsage | None = None


def build_prompt_for_stream(
    name: str,
    result: CommandResult,
    *,
    question: str | None,
    target: Path | str | None,
    config: Config | None,
    extra_context: str | None,
) -> PreparedPrompt:
    """Run the pipeline up to the model call and return the rendered prompt.

    Every stage before the provider is the same code the non-streaming path
    runs: the scope router decides whether the project is needed, and only then
    is it scanned, analysed and rendered into a context.

    Args:
        name: Task name.
        result: Result being assembled, updated with scope and metrics.
        question: The developer's question.
        target: File to focus on.
        config: Active configuration. Loaded if omitted.
        extra_context: Additional text, such as a stack trace.

    Returns:
        The prompt, ready to send.

    Raises:
        ProviderError: If no provider is connected, or offline mode is on.
        ContextBuildError: If ``target`` is not part of the project.
    """
    from vibewithai.config import get_active_config
    from vibewithai.exceptions import ProviderError

    spec = task_for(name)
    active = config or get_active_config()

    if active.offline or not _ai_available():
        reason = "offline mode is enabled" if active.offline else "no AI provider is connected"
        raise ProviderError(
            f"Streaming needs an AI provider, but {reason}.",
            remediation="Run `vibewithai login`, or set an API key such as OPENAI_API_KEY.",
            context={"offline": active.offline},
        )

    bus = get_event_bus()
    decision = _route(spec, question, target, active, diff=False)
    result.metadata["scope"] = decision.to_dict()
    bus.emit(
        EventKind.SCOPE_RESOLVED,
        name,
        scope=decision.scope.value,
        confidence=decision.confidence,
        reason=decision.reason,
        tier=decision.tier,
    )

    if decision.scope is Scope.GENERAL:
        general = task_for("ask_general")
        system, user = general.build("", question, prose=True)
        return PreparedPrompt(
            spec=general,
            system=system,
            user=user,
            config=active,
            prompt_text=f"{system}\n{user}",
            scoped_project=False,
        )

    project, report, _ = _scan_and_analyse(name, active, target, None)
    result.metrics.update(project.metrics())
    result.metrics.update(report.metrics())

    context = _build_context(project, config or active, target, report, question)
    if extra_context:
        context.add("Additional context", extra_context)
    result.metadata["context"] = context.to_dict()
    bus.emit(
        EventKind.CONTEXT_BUILT,
        name,
        tokens=context.token_estimate,
        files=len(context.files_included),
        truncated=context.truncated,
    )

    system, user = spec.build(context.render(), question, prose=True)
    return PreparedPrompt(
        spec=spec,
        system=system,
        user=user,
        config=active,
        prompt_text=f"{system}\n{user}",
        scoped_project=True,
    )


def finish_stream(
    result: CommandResult,
    chunks: Sequence[StreamChunk],
    prepared: PreparedPrompt,
) -> CommandResult:
    """Complete a streamed result once every chunk has arrived.

    Args:
        result: The result handed to the caller before the stream began.
        chunks: Every chunk received, in order.
        prepared: The prompt that produced them.

    Returns:
        The same ``result``, now populated. Mutated in place because the caller
        already holds a reference to it.
    """
    from vibewithai.providers.streaming import completion_from_chunks

    completion = completion_from_chunks(
        chunks,
        provider=prepared.provider_name,
        model=prepared.model_name,
        prompt_text=prepared.prompt_text,
    )
    if prepared.usage is not None:
        # A non-streaming fallback reported real numbers; prefer them to the
        # estimate, and say so, because a cost derived from a guess is a guess.
        completion = replace(completion, usage=prepared.usage, finish_reason="stop")

    result.provider = completion.provider
    result.model = completion.model
    result.usage = completion.usage
    result.estimated_cost = _estimate_cost(completion, prepared.config)
    result.summary = completion.text
    result.metadata["streamed"] = True
    result.metadata["chunks"] = len(chunks)

    if completion.finish_reason == "stream":
        result.metadata["usage_estimated"] = True
        result.add_warning(
            "Token counts and cost are estimated: this provider does not "
            "report usage when streaming."
        )
    if not completion.text:
        result.status = Status.WARNING
        result.summary = "The stream produced no output."
        result.confidence = 0.0
        return result

    result.status = Status.SUCCESS
    result.confidence = 0.8
    result.derive_source()
    return result


def _estimate_cost(completion: Completion, config: Config) -> Decimal | None:
    """Estimate what a completion cost, honouring configured price overrides."""
    from vibewithai.providers.pricing import ModelPrice, estimate_cost

    raw = config.provider_settings(completion.provider).extra.get("pricing", {})
    overrides: dict[str, ModelPrice] = {}
    if isinstance(raw, dict):
        for model, prices in raw.items():
            if isinstance(prices, dict) and {"prompt", "completion"} <= set(prices):
                overrides[str(model)] = ModelPrice(
                    prompt=Decimal(str(prices["prompt"])),
                    completion=Decimal(str(prices["completion"])),
                    cached_prompt=(
                        Decimal(str(prices["cached_prompt"])) if "cached_prompt" in prices else None
                    ),
                )
    return estimate_cost(completion.model, completion.usage, overrides)


def _route(
    spec: TaskSpec,
    question: str | None,
    target: Path | str | None,
    config: Config,
    *,
    diff: bool,
) -> ScopeDecision:
    """Resolve the request's scope, consulting the symbol index only if needed.

    The symbol index costs a scan on a cold cache, so it is fetched only when
    the lexical tier was inconclusive — never on the fast path.
    """
    from vibewithai.routing import route

    decision = route(question, task=spec, target=target, diff=diff)
    if (
        decision.confidence >= _SYMBOL_LOOKUP_THRESHOLD
        or spec.scope_policy is not ScopePolicy.INFERRED
    ):
        return decision

    from vibewithai.scanner import symbol_index

    try:
        symbols = symbol_index(config=config)
    except VibeError:  # pragma: no cover - an unreadable project is not fatal here
        return decision
    return route(question, task=spec, target=target, diff=diff, symbols=symbols)


def _run_general(
    spec: TaskSpec,
    question: str | None,
    config: Config,
    provider: str | None,
    result: CommandResult,
    *,
    model: str | None = None,
    temperature: float | None = None,
) -> CommandResult:
    """Answer a question that needs no project context.

    Reuses the same invocation, caching, retry and failover path as every other
    command — only Scan, Analysis and Context Building are skipped, because
    there is nothing for them to do.
    """
    if not _ai_available() or config.offline:
        result.status = Status.ERROR
        reason = "offline mode is enabled" if config.offline else "no AI provider is connected"
        result.summary = f"This question needs an AI provider, but {reason}."
        result.error = {
            "code": "no_provider_for_general_question",
            "message": result.summary,
            "remediation": (
                "Run `vibewithai login`, or set an API key such as "
                "OPENAI_API_KEY. Local static analysis cannot answer a "
                "general question."
            ),
            "context": {"offline": config.offline},
        }
        return result

    general = task_for("ask_general")
    cache = _build_cache(config)
    completion = _invoke(
        general, "", question, config, cache, provider, model=model, temperature=temperature
    )

    result.provider = completion.provider
    result.model = completion.model
    result.usage = completion.usage
    result.cache_hit = completion.finish_reason == "cached"
    result.estimated_cost = _estimate_cost(completion, config)

    payload = _parse_response(completion.text)
    result.summary = (
        str(payload.get("summary", "")).strip() if payload else completion.text.strip()[:4000]
    )
    if not payload:
        result.metadata["unstructured"] = True
    result.status = Status.SUCCESS
    result.confidence = 0.8
    result.derive_source()
    _log.info("answered without project context", extra={"task": spec.name})
    return result


def _ai_available() -> bool:
    """Return whether a provider has been authenticated in this process."""
    from vibewithai.auth import get_auth_manager

    return get_auth_manager().is_authenticated


def _build_cache(config: Config) -> Cache:
    """Return the configured cache backend."""
    if not config.cache.enabled:
        return NullCache()
    from vibewithai.config import cache_dir
    from vibewithai.core.cache import DiskCache

    return DiskCache(
        config.cache.directory or cache_dir(),
        default_ttl=config.cache.ttl,
        max_entries=config.cache.max_entries,
    )


def _scoped(
    report: AnalysisReport, target: Path | str | None, project: ProjectInfo
) -> list[Finding]:
    """Return findings relevant to the requested scope.

    Args:
        report: The analysis report.
        target: File the command was scoped to, if any.
        project: The scanned project.

    Returns:
        Findings for the target file, or all of them for a project-wide run.
    """
    if target is None:
        return list(report.findings)
    module = project.module_for(target)
    if module is None:
        return list(report.findings)
    return [f for f in report.findings if f.location and f.location.path == module.path]


def _finish_locally(
    result: CommandResult,
    report: AnalysisReport,
    config: Config,
    spec: TaskSpec,
    *,
    offline: bool,
) -> CommandResult:
    """Complete a command using static analysis alone.

    Args:
        result: Result being assembled.
        report: The analysis report.
        config: Active configuration.
        spec: The task specification.
        offline: Whether offline mode caused the AI to be skipped.

    Returns:
        The finished result.
    """
    if not spec.capabilities.produces_verdict:
        result.status = Status.SUCCESS if result.ok else result.status
        result.summary = (
            f"Static analysis ran, but {spec.name!r} needs an AI provider. "
            f"Run vibewithai.login() first."
        )
        result.metadata["analyzers"] = report.analyzers_run
        return result

    result.derive_status(blocking=config.analysis.blocking_severity)
    result.derive_score()
    counts = result.counts_by_severity
    blocking = sum(
        count
        for severity, count in counts.items()
        if Severity(severity) >= config.analysis.blocking_severity
    )

    if result.findings:
        result.summary = (
            f"{len(result.findings)} issues found across "
            f"{int(result.metrics.get('files', 0))} files"
            f" ({blocking} at or above {config.analysis.blocking_severity.value})."
        )
    else:
        result.summary = "No issues found by local static analysis."

    if spec.capabilities.needs_ai:
        reason = (
            "offline mode is enabled"
            if offline
            else "no AI provider is connected — run vibewithai.login()"
        )
        result.summary += f" AI analysis was skipped because {reason}."
        result.metadata["ai_skipped"] = reason
        result.confidence = 0.7

    result.metadata["analyzers"] = report.analyzers_run
    if report.analyzers_skipped:
        result.metadata["analyzers_skipped"] = report.analyzers_skipped
        result.add_warning(
            f"Skipped {', '.join(report.analyzers_skipped)} — not installed. "
            f"Install them with: pip install 'vibewithai[analysis]'"
        )
    result.cache_hit = report.cache_hit_rate == 1.0 and report.files_cached > 0
    result.derive_source()
    return result


def _build_context(
    project: ProjectInfo,
    config: Config,
    target: Path | str | None,
    report: AnalysisReport,
    question: str | None,
) -> Any:
    """Assemble the prompt context for this request."""
    from vibewithai.context import build_context

    return build_context(
        project,
        config,
        target=target,
        findings=report.findings,
        question=question,
    )


def _invoke(
    spec: TaskSpec,
    context: str,
    question: str | None,
    config: Config,
    cache: Cache,
    provider: str | None,
    *,
    model: str | None = None,
    temperature: float | None = None,
) -> Completion:
    """Call the model, using the cache and provider fallback.

    Responses are cached against the exact prompt, so re-running a command on
    unchanged code costs nothing. That is what makes iterating on a report
    practical rather than expensive.

    Args:
        spec: Task specification.
        context: Rendered context.
        question: The developer's question.
        config: Active configuration.
        cache: Response cache.
        provider: Force a specific provider.
        model: Override the model for this call.
        temperature: Override sampling temperature for this call.

    Returns:
        The model's completion.
    """
    from vibewithai.auth import get_auth_manager
    from vibewithai.providers.base import Completion as _Completion
    from vibewithai.providers.base import Message

    system, user = spec.build(context, question)
    # Overrides participate in the key: the same prompt at a different
    # temperature or against a different model is a different request.
    key = cache_key(
        spec.name, system, user, provider or "auto", model or "", temperature, namespace="ai"
    )

    bus = get_event_bus()
    cached = cache.get(key) if spec.capabilities.is_cacheable else None
    if cached is None and spec.capabilities.is_cacheable:
        bus.emit(EventKind.CACHE_MISS, spec.name, layer="ai")
    if isinstance(cached, dict) and "text" in cached:
        from vibewithai.models import TokenUsage

        _log.info("using cached AI response", extra={"task": spec.name})
        return _Completion(
            text=str(cached["text"]),
            provider=str(cached.get("provider", "cache")),
            model=str(cached.get("model", "cache")),
            usage=TokenUsage(cached_tokens=int(cached.get("prompt_tokens", 0))),
            finish_reason="cached",
        )

    manager = get_auth_manager()
    messages = [Message.system(system), Message.user(user)]

    def call(instance: Provider) -> Completion:
        from vibewithai.utils.retry import RetryPolicy, retry_call

        settings = config.provider_settings(instance.name)
        return retry_call(
            lambda: instance.chat(
                messages,
                model=model or settings.model,
                temperature=spec.temperature if temperature is None else temperature,
                max_output_tokens=min(spec.max_output_tokens, settings.max_output_tokens),
                json_mode=True,
            ),
            policy=RetryPolicy(attempts=settings.max_retries + 1),
            label=f"{spec.name}:{instance.name}",
        )

    bus = get_event_bus()
    with bus.span(EventKind.AI_START, spec.name, provider=provider or "auto") as span:
        completion = (
            call(manager.provider(provider)) if provider else manager.execute(call, label=spec.name)
        )
        span.update(
            provider=completion.provider,
            model=completion.model,
            tokens=completion.usage.total_tokens,
        )
    if not spec.capabilities.is_cacheable:
        return completion
    cache.set(
        key,
        {
            "text": completion.text,
            "provider": completion.provider,
            "model": completion.model,
            "prompt_tokens": completion.usage.prompt_tokens,
        },
    )
    return completion


def _parse_response(text: str) -> dict[str, Any] | None:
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


def _apply_payload(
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
        result.add_finding(_verify_location(finding, line_limits))

    raw_suggestions = _as_list(payload.get("suggestions"))
    for raw in raw_suggestions:
        suggestion = _suggestion_from(raw)
        if suggestion is None:
            rejected += 1
            continue
        result.add_suggestion(suggestion)

    _report_rejects(result, rejected, len(raw_findings) + len(raw_suggestions))

    notes = _as_list(payload.get("notes"))
    if notes:
        result.metadata["notes"] = [str(n) for n in notes[:10]]

    if spec.capabilities.produces_artifacts:
        _collect_artifacts(result, payload, config, apply=apply)

    ai_findings = [f for f in result.findings if f.source.startswith("ai:")]
    if ai_findings:
        result.confidence = round(sum(f.confidence for f in ai_findings) / len(ai_findings), 3)


def _verify_location(finding: Finding, line_limits: Mapping[str, int]) -> Finding:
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


def _report_rejects(result: CommandResult, rejected: int, total: int) -> None:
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
