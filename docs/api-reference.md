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

## Configuration

```python
load_config(*, project_root=None, config_file=None, env=None,
            use_user_config=True, **overrides) -> Config
```

Resolves all five layers. See [configuration](configuration.md).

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
