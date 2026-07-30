# API reference

Everything below is importable directly from `vibewithai`. Names are resolved
lazily, so importing the package costs nothing you do not use.

## Results

### `CommandResult`

Returned by every command.

| Attribute | Type | Meaning |
|---|---|---|
| `command` | `str` | Name of the command |
| `status` | `Status` | Terminal outcome |
| `summary` | `str` | Human-readable summary |
| `score` | `int \| None` | Quality score 0–100; `None` for non-assessment commands |
| `findings` | `list[Finding]` | Observations about the code |
| `suggestions` | `list[Suggestion]` | Recommended actions |
| `metrics` | `dict[str, float]` | Named measurements |
| `confidence` | `float` | Overall confidence, 0.0–1.0 |
| `execution_time` | `float` | Wall-clock seconds |
| `provider` / `model` | `str \| None` | What answered, if anything |
| `usage` | `TokenUsage` | Token accounting |
| `artifacts` | `dict[str, str]` | Generated content, keyed by destination path |
| `error` | `dict \| None` | Serialised error when `status is ERROR` |

**Properties**

- `ok` — the command *ran* correctly (`SUCCESS`, `WARNING` or `SKIPPED`)
- `passed` — the command found nothing blocking (`SUCCESS` or `SKIPPED`); use
  this for quality gates
- `exit_code` — POSIX exit code for `status`
- `counts_by_severity` — `{severity: count}` histogram
- `highest_severity` — most severe finding, or `None`

**Methods**

- `findings_at_or_above(severity)` — filtered, most severe first
- `derive_status(blocking=Severity.HIGH)` — set `status` from findings; never
  overwrites `ERROR`
- `derive_score(baseline=100)` — set `score` from findings
- `add_finding` / `extend_findings` / `add_suggestion` / `add_metric`
- `to_dict(include_artifacts=True)` / `to_json(indent=2)`
- `CommandResult.from_error(command, error)` — classmethod

Results are iterable (over findings), sized, and truthy when `ok`.

### `Status`

`SUCCESS` · `WARNING` · `FAILED` · `ERROR` · `SKIPPED`

`.exit_code` → `0` for success/warning/skipped, `1` for failed, `2` for error.

### `Severity`

`INFO` · `LOW` · `MEDIUM` · `HIGH` · `CRITICAL`

Ordered by `.rank`, not alphabetically — `Severity.CRITICAL > Severity.HIGH` is
`True`. Comparison against a non-`Severity` returns `NotImplemented`.

### `Finding`

Frozen. `title`, `detail`, `severity`, `location`, `rule_id`, `source`,
`confidence`, `fix`, `tags`. `.is_blocking` is `True` at `HIGH` or above.

`source` distinguishes deterministic analysis (`"ruff"`, `"bandit"`) from model
output (`"ai:openai"`).

### `Suggestion`

Frozen. `title`, `rationale`, `diff`, `location`, `effort`
(`"low"`/`"medium"`/`"high"`).

### `SourceLocation`

Frozen. `path`, `line`, `end_line`, `column`, `symbol`. Renders as `path:line`.
`SourceLocation.from_path(path, root=...)` relativises against the project root.

### `TokenUsage`

`prompt_tokens`, `completion_tokens`, `cached_tokens`; `.total_tokens`.
Supports `+`.

## Conversations

### `chat()`

Called with a message, returns a `CommandResult`. Called with nothing, returns a
`ChatSession` that remembers the exchange.

```python
session = vibewithai.chat()
session.ask("Where is authentication handled?")
session.ask("Can we improve it?")        # "it" resolves against the first answer
```

| Member | Meaning |
|---|---|
| `ask(message, target=None)` | One turn. Returns a `CommandResult`. |
| `stream(message, target=None)` | Same, streamed. Returns a `ResultStream`. |
| `history` | `list[Turn]`, oldest first |
| `usage` | Cumulative `TokenUsage` |
| `reset()` | Forget the conversation, keep the pinned project context |
| `clear_context()` | Discard pinned context so the next turn rebuilds it |
| `switch_provider(name)` | Pin a provider, or `None` for automatic |
| `to_dict()` | JSON-serialisable transcript |

Construct with `ChatSession(config=..., provider=..., model=...,
max_history_tokens=6000, target=...)`. When the budget is exceeded the oldest
turns are dropped; the two most recent and the pinned context never are.

A failed turn is not recorded — a non-answer in the history would poison every
later prompt.

## Streaming

### `stream()`

```python
with vibewithai.stream("What does this project do?") as answer:
    for chunk in answer:
        print(chunk, end="", flush=True)

print(answer.result.cost_usd)
```

Signature: `stream(question, *, task="ask", target=None, config=None,
provider=None, model=None, temperature=None) -> ResultStream`

Only `ask`, `chat` and `explain` stream. A task returning structured findings
raises `ValidationError` rather than degrading silently, because half a JSON
object cannot be displayed.

### `ResultStream`

| Member | Meaning |
|---|---|
| iteration | Yields `StreamChunk`. `str(chunk)` is the delta, so `print(chunk, end="")` works. |
| `text` | Everything received so far |
| `result` | The `CommandResult`, complete once the stream is exhausted |
| `collect()` | Consume everything and return the result |
| `on_complete(fn)` | Callback, run only on full consumption |
| `close()` | Release the connection |

Use it as a context manager so an abandoned stream closes its connection.

**A streamed answer is Markdown prose and carries no findings.** Token usage is
estimated when the provider reports none; the result then carries
`metadata["usage_estimated"]` and a warning.

## Diagnostics

### `doctor()`

```python
report = vibewithai.doctor()
if not report.usable:
    for check in report.failures:
        print(check.name, check.remediation)
```

Returns a `Diagnosis`:

| Member | Meaning |
|---|---|
| `checks` | `list[Check]`, in the order run |
| `ok` | Every check passed |
| `usable` | Nothing *fatal* failed — a missing optional analyzer is not fatal |
| `failures` | Failed checks, most serious first |
| `to_dict()` | JSON-serialisable |

Each `Check` has `name`, `ok`, `detail`, `remediation` (empty when there is
nothing to fix) and `severity` (`error` / `warning` / `info`).

Never raises: a probe that fails becomes a failed check carrying the reason.

## Reports

### `render(result, fmt)`

| Format | Use |
|---|---|
| `json` | Scripting, artifacts |
| `markdown` / `md` | PR comments, docs |
| `html` | Dashboards |
| `sarif` | GitHub Code Scanning, Azure DevOps |
| `junit` / `junit-xml` | CI test-report views |
| `github` | Inline PR annotations from a plain `run:` step |

SARIF carries `security-severity` so the Security tab can rank findings, and
partial fingerprints that exclude line numbers so an alert is not closed and
reopened when unrelated edits shift lines.

JUnit fails exactly what the quality gate failed; findings below the threshold
are recorded as skipped.

## Configuration

```python
load_config(*, project_root=None, config_file=None, env=None,
            use_user_config=True, **overrides) -> Config
```

Resolves all five layers. See [configuration](../guide/configuration.md).

- `Config` — frozen; `.provider_settings(name)`, `.with_overrides(**changes)`,
  `.to_dict()`, `Config.default(project_root)`
- `get_active_config()` / `set_active_config(config)` — process-wide state
- `using_config(config)` — context manager, restores on exit

## Credentials

### `Secret`

Opaque wrapper. `str()`, `repr()`, f-strings and `%`-formatting all yield
`***REDACTED***`; pickling raises `TypeError`.

- `.reveal()` — the only path to the plaintext
- `.hint` — short non-reversible prefix for display, e.g. `'sk-p…'`
- Equality is constant-time and only against another `Secret`

### `CredentialStore`

- `get(provider) -> Secret | None` — env → vendor env → stored file
- `require(provider) -> Secret` — raises `MissingCredentialsError`
- `set(provider, api_key)` / `delete(provider)` / `has(provider)`
- `providers() -> list[str]`
- `env_var_for(provider) -> str`

Writes `0600` files in the user config directory only.

## Logging

```python
configure_logging(*, level="WARNING", fmt="text", stream=None, propagate=False)
get_logger(name) -> logging.Logger
log_context(**fields)          # context manager
reset_logging()
```

Idempotent; defaults to stderr. Nothing is emitted until you call it.
`LogLevel` and `LogFormat` are `StrEnum`s.

## Runtime

- `runtime_info() -> dict` — safe-to-publish diagnostics
- `ensure_supported_python(minimum=(3, 11))` — raises
  `UnsupportedPythonVersionError`

## Exceptions

All descend from `VibeError`, which carries `.code`, `.message`,
`.remediation`, `.context` and `.to_dict()`.

```
VibeError
├── ConfigurationError
│   ├── MissingConfigurationError      InvalidConfigurationError
│   └── MissingCredentialsError        InvalidCredentialsError
├── ValidationError                    ConfirmationRequiredError
├── FileAccessError                    CacheError
├── UnsupportedPythonVersionError
├── ProviderError
│   ├── ProviderNotFoundError          NetworkError
│   ├── TimeoutError                   RateLimitError
│   └── InvalidResponseError
├── AnalysisError → AnalyzerNotAvailableError
├── ScannerError                       ContextBuildError
```

Catch by category:

```python
try:
    result = vibewithai.review()
except vibewithai.ProviderError as exc:      # any provider failure
    print(exc.code, exc.remediation)
except vibewithai.VibeError as exc:          # anything from this library
    print(exc.to_dict())
```

## Utilities

Importable from `vibewithai.utils`:

- `read_text`, `atomic_write`, `safe_write`, `backup_file`, `is_within`,
  `is_binary`, `iter_files`
- `estimate_tokens`, `fit_to_tokens`, `truncate`, `truncate_lines`, `mask_middle`
- `RetryPolicy`, `retry_call`, `is_retryable`

## Extending

`vibewithai.plugins.register()` is the single extension point. Expose a callable
in the `vibewithai.plugins` entry-point group; it receives `register`.

| Keyword | Adds |
|---|---|
| `provider=` (+ `provider_factory=`) | An AI backend |
| `analyzer=` | A static check |
| `report_format=` + `renderer=` | An output format |
| `event_sink=` | Telemetry, audit logging, custom progress |
| `task=` | A whole new command, run by the same engine |

Nothing may replace a built-in; a name collision raises `ValidationError`.
Plugin analyzers run by default (installing one was the explicit act) and are
silenced with `analysis.disable`.
