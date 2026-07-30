# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.1.2] — 2026-07-30

### Fixed

- **Every documentation link on the PyPI project page returned 404.** The README
  used repository-relative links, which GitHub resolves and PyPI does not:
  `docs/guide/installation.md` became
  `https://pypi.org/project/vibewithai/docs/guide/installation.md`. All 22 are
  now absolute GitHub URLs, which resolve wherever the README is rendered.

  Two checks keep it that way: no link in the README may be relative, and every
  repository link must point at a path that exists — with `/blob/` for files and
  `/tree/` for directories. An absolute link to a moved file is worse than a
  relative one, because it looks right and fails silently for the reader rather
  than loudly for the author.


## [1.1.1] — 2026-07-30

### Fixed

- **The PyPI project page contradicted itself.** It listed four runtime
  dependencies two paragraphs below an install section describing eight, said
  nineteen commands when `stream` made twenty, and carried a test count from
  four commits earlier. Every one of those is public the moment a release ships.

  The README's counts are now checked against the code: commands, providers,
  dependencies, the stated version and the supported Python range. Each was
  verified by reintroducing the stale value and watching the check fail.


## [1.1.0] — 2026-07-30

### Changed

- **`pip install vibewithai` now installs everything.** Ruff, Bandit, Radon and
  LibCST moved from the `[analysis]` extra into the base dependencies. Gating
  them meant the default install produced a tool that ran and found almost
  nothing — and static analysis is the foundation the whole design rests on, not
  an add-on. The good first run should not be behind a step most people never
  take.

  `pip install "vibewithai[analysis]"` still resolves: the extra is kept as an
  empty alias so existing CI files and lockfiles do not break. It simply installs
  nothing beyond the base.

  Import cost is unchanged at ~2 ms — none of the backends is imported by
  `import vibewithai`, so the cost of shipping them is disk space rather than
  start-up time.

- Messages about a missing analyzer no longer suggest installing an extra, which
  would now name a command that changes nothing. A missing built-in backend
  means a damaged environment, and the advice says so. A plugin's analyzer can
  still name its own extra.


## [1.0.0] — 2026-07-30

First stable release. The public surface is now covered by golden tests, so a
change to any output shape is a deliberate, visible decision.

### Added

- **Multi-turn sessions.** `vibewithai.chat()` with no argument returns a
  `ChatSession` that remembers the conversation and pins the project context, so
  a follow-up question resolves "it" against the previous answer instead of
  re-scanning and re-sending the project. A token budget drops the oldest turns;
  the two most recent and the pinned context are never dropped.
- **Streaming.** `vibewithai.stream()`, `session.stream()` and
  `vibewithai ask --stream` deliver prose answers as they are written. One SSE
  parser serves OpenAI-compatible, Anthropic and Gemini wire formats. A provider
  without streaming support delivers its response as a single chunk, so a
  caller's loop works against every backend.
- **CI output formats.** `sarif` (GitHub Code Scanning, Azure DevOps), `junit`
  (test-report views) and `github` (inline pull-request annotations from a plain
  `run:` step, no token required).
- **`vibewithai.doctor()`** as an API returning structured `Check` results, with
  `--format json` and an exit code suitable for a container health check. It now
  also reports the circuit breaker's per-provider state.
- **Provider selection policies** — `auto`, `fastest`, `cheapest`,
  `best_quality`, `local_only` — with per-provider circuit breakers, so a failing
  provider is skipped for a cooldown and then probed rather than lost for the
  process.
- **Scope routing.** A three-tier router decides whether a request needs the
  project at all, so a general question is answered without scanning your
  repository or sending it anywhere.
- **Event bus** serving terminal progress and telemetry from one stream, with
  redaction applied before dispatch.
- **Cost estimation.** `result.cost_usd`, `None` for models absent from the price
  table — never a guess.
- **Per-call `model` and `temperature` overrides** on every command.
- **`--changed-only` on `review` and `security`**, which is what makes a
  per-pull-request AI review affordable.
- **`analysis.disable`** to silence any analyzer, built-in or from a plugin.
- **Plugins can register event sinks and whole tasks**, in addition to providers,
  analyzers and renderers.
- **[decision records](docs/architecture/adr/)** recording why the architecture is shaped this
  way, including the alternatives that were tried first.

### Fixed

- **Credentials could reach a host application's log handlers unredacted.** The
  redaction filter was attached to our own handler, so records propagating to
  handlers configured by the surrounding application — which most applications
  configure — were not scrubbed. The filter now lives on every logger the library
  creates, so redaction happens inside `Logger.handle`, before a record reaches
  any handler, and no longer depends on the caller invoking `configure_logging`.
- **Installed plugin analyzers never ran.** Discovery was manual, and a
  registered plugin analyzer was filtered out because its name was absent from
  the built-in allowlist. Discovery now happens on the first analysis of a
  process, and plugin analyzers run by default.
- **Four commands silently discarded `model` and `temperature`.** `debug`,
  `generate`, `commit` and `changelog` accepted the arguments and dropped them,
  so a caller who pinned a cheap model was billed for the default.
- **Project-wide context ignored the question**, sending the forty largest
  modules regardless of what was asked. Modules are now ranked against the
  question, with size as the fallback.
- **Hallucinated line numbers reached results.** A finding pointing past the end
  of its file has the line cleared while the claim itself is kept.
- **Malformed items in a model response were dropped silently.** They are now
  counted, with a warning when most of a response was lost.
- **`EventBus.subscribe` rejected plain callables** that the module-level
  `subscribe` accepted, failing on the first event and reporting the caller's
  mistake as a broken sink.
- **Square brackets were deleted from terminal output.** Rich read them as style
  tags, so `pip install 'vibewithai[analysis]'` was rendered as
  `pip install 'vibewithai'` — advice that runs and does nothing. Every value a
  renderer interpolates is now escaped.

### Changed

- `analysis.analyzers` now lists built-in analyzers only; plugin analyzers are
  opt-out via `analysis.disable` rather than opt-in.
- `derive_status` records the blocking severity it applied, so renderers cannot
  disagree with the exit code about what failed.


## [0.1.2] — 2026-07-30

### Fixed

- **Informational commands were reported as failures.** `ask`, `chat`,
  `explain`, `generate`, `fix`, `document` and the rest inherited every
  project-wide static-analysis finding and derived a pass/fail verdict from
  them, so `vibewithai.ask("What is Python")` returned `[failed]` with fifteen
  unrelated lint findings attached. Tasks are now classified as assessments
  (`check`, `review`, `security`, `optimize`, `deploy`, `debug`) or
  informational; only assessments carry project findings and produce a verdict.
- **`print(result)` read as a report rather than an answer.** The findings tally
  is omitted when there are none, and `result.text` exposes the answer directly.
- **File paths wrapped mid-word in CLI output**, so they could not be copied,
  clicked or piped. `config show` and `config path` now emit paths intact
  regardless of terminal width.

### Changed

- The release workflow runs the full suite — lint, format, types, security scan
  and tests — before anything reaches the index, and verifies the tag matches
  `__version__`. Previously a tagged commit was published without being tested.

## [0.1.1] — 2026-07-30

### Security

- **API keys for Groq, Fireworks, Perplexity and GitHub fine-grained tokens were
  not redacted from log output.** The vendor pattern list had drifted from the
  provider catalogue, so `gsk_…`, `fw_…`, `pplx-…` and `github_pat_…` credentials
  could appear in plaintext in logs and CI transcripts, and were missed by the
  hard-coded-secret analyzer. All four are now masked, and a behavioural test
  synthesises a key from every provider's own declared prefix and asserts it is
  redacted — so a provider can no longer be added without redaction coverage.

### Fixed

- **Conventional vendor environment variables were ignored for 12 of 16
  providers.** The credential store kept its own four-entry table while the
  provider catalogue listed variables for every provider, so `XAI_API_KEY`,
  `GROQ_API_KEY`, `MISTRAL_API_KEY`, `HF_TOKEN`, `GITHUB_TOKEN`,
  `DEEPSEEK_API_KEY`, `COHERE_API_KEY`, `TOGETHER_API_KEY`,
  `PERPLEXITY_API_KEY`, `OPENROUTER_API_KEY`, `FIREWORKS_API_KEY` and
  `AZURE_OPENAI_API_KEY` were documented as honoured but silently did nothing.
  The catalogue is now the single source of truth, with a test asserting the two
  can never diverge again.

### Changed

- **Removed AWS Bedrock, Google Vertex AI and OCI Generative AI.** They were
  advertised but had no working authentication, requiring cloud-native request
  signing rather than bearer tokens. The catalogue is now 16 providers that all
  work with an API key alone. Reach those models via OpenRouter meanwhile.
- Rewrote the project description for the package index: structured overview,
  full command reference, and enterprise sections on security, data governance,
  CI/CD and extensibility.

### Removed

- Dead code: `ProviderSpec.openai_compatible` (written by every spec, never
  read), `ProviderSpec.supports_embeddings`, `AnalysisReport.by_severity`, and
  the now-unused `AuthStyle.SIGV4`.

## [0.1.0] — 2026-07-30

Initial public release.

### Fixed

- **`--format json` output was corrupted.** Machine-readable output was printed
  through `rich`, which soft-wraps at the terminal width and inserted newlines
  inside JSON strings — `vibewithai check --format json | jq` failed. Non-terminal
  formats now write straight to stdout.
- **The error handler could crash.** `commands.engine` logged `extra={"message": …}`;
  `message` is a reserved `LogRecord` attribute, so `logging` raised `KeyError`
  and turned a handled error into an unhandled one.
- **A target outside the project was silently ignored**, widening the scope to the
  whole project. A mistyped path now raises `ContextBuildError` with the reason.
- **`CommandResult.ok` wrongly excluded `FAILED`.** A run that completed and found
  blocking issues is a successful analysis with a bad verdict, not a failed run.
  `ok` is now true for everything except `ERROR`; `passed` remains the quality gate.
- **`optimize` and `deploy` rejected `--offline` and `--fail-on`**, unlike every
  other analysis command.
- **`vibewithai init` aborted** when Enter was pressed at the API-key prompt
  instead of skipping.
- Static-analysis and type-checking cleanups across the analysis, authentication,
  reporting, context, coverage, and OpenAI-compatible provider paths. Malformed
  completion choices now produce a domain error instead of reaching response
  parsing unchecked.
- Secret detection now coalesces overlapping pattern matches, so one credential
  is reported once at its strongest severity instead of producing duplicates.

### Added

- **Plugin registry** (`vibewithai.plugins`) — one facade for providers,
  analyzers, and report renderers, with explicit entry-point discovery through
  the ``vibewithai.plugins`` group.
- **Release and adoption material** — OIDC-based PyPI release workflow, GitLab,
  Jenkins and Azure DevOps CI examples, plus best-practice, migration, and
  release-notes guides.
- **Changed-only scanning** — `vibewithai check --changed-only` limits project
  analysis to Python paths changed from `HEAD`.
- **Examples and benchmarks** — minimal FastAPI, Flask, and data-science
  examples, plus a repeatable import and cache-speed benchmark script.

### Added — Phase 1: foundation layer

- **Exception hierarchy** (`vibewithai.exceptions`) — a single `VibeError` root
  with stable machine-readable `code` values and an actionable `remediation`
  hint on every error. Covers configuration, credentials, validation, filesystem,
  provider, rate-limit, timeout and analysis failures.
- **Structured result models** (`vibewithai.models`) — `CommandResult`,
  `Finding`, `Suggestion`, `SourceLocation`, `TokenUsage`, plus `Status` and
  `Severity` enums with rank-based ordering and POSIX exit-code mapping. Results
  carry `score` and `metrics` and serialise via `to_dict()` / `to_json()`.
- **Structured logging** (`vibewithai.core.logging`) — text and JSON formatters,
  `contextvars`-based field binding via `log_context()`, and a `RedactingFilter`
  that scrubs credential-shaped values from messages *and* structured fields.
  A `NullHandler` is installed at import, so the library is silent until an
  application calls `configure_logging()`.
- **Layered configuration** (`vibewithai.config`) — immutable, self-validating
  settings dataclasses resolved from explicit arguments, `VIBEWITHAI_*`
  environment variables, project config (`vibewithai.toml`, `.vibewithai.toml`,
  `[tool.vibewithai]`), user config, and built-in defaults.
- **Credential handling** (`vibewithai.config.secrets`) — an opaque `Secret`
  type that masks itself in `str()`, `repr()`, f-strings, and refuses to pickle;
  plus a `CredentialStore` writing `0600` files in the user config directory
  only, honouring conventional per-provider environment variables.
- **Cache layer** (`vibewithai.core.cache`) — a `Cache` protocol with `DiskCache`
  (content-addressed, atomic writes, TTL expiry, oldest-first eviction) and
  `NullCache`. Cache failures always degrade to a miss, never an error.
- **Safe filesystem utilities** (`vibewithai.utils.fs`) — atomic writes,
  pre-write backups, project-root containment checks, size- and encoding-guarded
  reads, and a pruning directory walker.
- **Retry policy** (`vibewithai.utils.retry`) — exponential backoff with full
  jitter that retries only genuinely transient failures and honours
  server-supplied `Retry-After`.
- **Token budgeting** (`vibewithai.utils.text`) — dependency-free conservative
  token estimation and code-aware truncation.
- Packaging, CI workflow, pre-commit configuration and documentation set.

### Security

- Credentials are resolved only from the environment and the user-level store —
  never from project configuration files — so a key cannot reach version control
  through a committed config file.
- All log records pass through redaction before emission.
- Writes are refused outside the project root and, for existing files, without
  explicit caller confirmation.

## Roadmap

- **Phase 2** — universal `login()`: provider registry, key-shape detection,
  live verification, and automatic runtime fallback across providers.
- **Phase 3** — provider implementations for the full supported set.
- **Phase 4** — project scanner and static-analysis pipeline
  (AST, Ruff, Bandit, Radon, LibCST) with incremental caching.
- **Phase 5** — context builder and the command layer (`check`, `review`, `fix`,
  `security`, `document`, `test`, …).
- **Phase 6** — CLI, report renderers (JSON/Markdown/HTML), plugin registry,
  and CI/CD integration templates.

[Unreleased]: https://github.com/ragulraj-d/vibewithai/commits/main
