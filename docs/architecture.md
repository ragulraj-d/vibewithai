# Architecture

## Layering

The dependency graph is strictly bottom-up. Each layer may import from the layers
below it and never from those above.

```
5 │ cli                     analysis · generation · onboarding · inspection
  ├──────────────────────────────────────────────────────────────────────────
4 │ commands  session  reports  diagnostics  plugins
  ├──────────────────────────────────────────────────────────────────────────
3 │ prompts  scanner  analysis  providers  routing  context  auth
  ├──────────────────────────────────────────────────────────────────────────
2 │ config                  loader · models · paths · secrets · session
  ├──────────────────────────────────────────────────────────────────────────
1 │ core  utils  events     logging · cache · runtime · fs · text · retry
  ├──────────────────────────────────────────────────────────────────────────
0 │ exceptions  models  capabilities
```

**This is enforced, not described.** `tests/unit/test_architecture.py` reads the
import graph from the source and fails on an upward edge. Exemptions are listed
there with their reason, and a test fails when one becomes stale — an exemption
nobody is watching is a hole.

The rule applies to every import, deferred or not, because direction is a design
property. The *cycle* check applies only to module-level imports, because those
are the ones that can deadlock: two modules that reference each other from
inside functions — a session runs commands, and `chat()` returns a session — are
a legitimate mutual dependency.

`events` sits at layer 1 rather than with the domain modules: it depends on
nothing but logging. It carries events; it does not know what any of them mean.

`exceptions` and `models` have no internal dependencies at all, which is what
lets every other layer raise and return without risking a cycle.

**Why it matters:** an upward import is always a design error, and the cheapest
way to catch one is to make the rule explicit. If a lower layer needs behaviour
from a higher one, invert the dependency with a `Protocol` rather than importing.

## Request pipeline

```
Command API → Task Registry → Capability Registry → Scope Router
  → [ Project Scanner → Static Analysis → Decision Engine → Context Builder ]
  → Provider Router → AI Invocation → Response Parser → CommandResult → Renderer
```

The bracketed stages are skipped entirely when the Scope Router classifies a
request as GENERAL: a question about Python does not pay for a scan of your
repository. Streaming replaces the AI Invocation and Response Parser stages and
shares everything else — it is not a second pipeline.

## Key decisions

The rationale behind each choice, including the alternatives that were tried
first, lives in [DECISIONS.md](../DECISIONS.md). What follows is the summary.

### Capabilities are data

Tasks declare what they support (`PROJECT`, `AI`, `STREAMING`, `VERDICT`,
`ARTIFACT`, …) as a frozenset. The engine reads that set and never mentions a
command by name, which is what lets twenty commands share one pipeline and lets
a plugin add a twenty-first without an engine change.

### The Scope Router runs before anything else

Three tiers — structural (an explicit target, a diff), lexical (deictic
pronouns, snake_case tokens, definitional phrasing), symbolic (does a word in
the question name a symbol in this project) — produce a `ScopeDecision` with a
confidence and a stated reason. The symbol index is consulted only when the
lexical tier was inconclusive, because it is not free.

Ambiguity resolves to PROJECT: answering a project question without the project
produces a confident wrong answer, while scanning unnecessarily costs
milliseconds.

### Lazy imports at the package root

`import vibewithai` binds no submodules. The root module holds a name→module
table and a [PEP 562](https://peps.python.org/pep-0562/) `__getattr__` that
imports on first attribute access and caches the result in the module globals.

Measured cold import: **~2 ms** (budget 100 ms, enforced by
`tests/unit/test_package.py`). Touching `vibewithai.Severity` loads
`vibewithai.models` and nothing else; `httpx`, `rich`, `typer` and the config
subsystem stay unloaded until something actually needs them.

The consequence developers feel: the SDK is usable inside pre-commit hooks and
editor plugins, where a 300 ms import would be noticed on every keystroke.

### Structured results, not printed text

Every command returns a `CommandResult`. The CLI is one renderer among many; the
same call works from CI, a notebook, or a web service. `CommandResult` carries
`status`, `score`, `summary`, `findings`, `suggestions`, `metrics`, `confidence`,
`execution_time`, `usage` and `provider`, and serialises with `to_dict()`.

`Status` maps to POSIX exit codes so CI gating needs no translation layer, and
`Severity` overrides all four comparison operators because `StrEnum` would
otherwise order `critical` before `high` alphabetically and silently invert every
quality gate.

### Protocols over base classes

`Cache` is a `Protocol`, not an ABC. `DiskCache` and `NullCache` satisfy it
without inheriting anything, and a user's Redis-backed cache would too. The same
approach applies to providers and analyzers.

`NullCache` is the Null Object pattern: call sites depend on the interface
unconditionally instead of guarding every access with `if cache is not None`.

### Immutable, self-validating configuration

Every settings object is a frozen dataclass that validates in `__post_init__`.
An invalid configuration cannot be constructed, so no consumer downstream has to
re-check values. Changes go through `with_overrides()`, which returns a new
instance.

Configuration resolves through five layers (explicit arguments → environment →
project file → user file → defaults). Credentials are deliberately *outside* this
hierarchy — see below.

### Credentials are structurally separate from configuration

`Config` has no credential fields, which makes `config.to_dict()` inherently safe
to print, log or serialise. Credentials resolve lazily through `CredentialStore`,
which reads only from the environment and the user-level store — never from
project files. A key therefore cannot reach version control through a committed
config file.

`Secret` makes the plaintext reachable only via an explicit `.reveal()`.
`str()`, `repr()`, `__format__` and `%`-formatting all yield a placeholder, and
`__reduce__` refuses to pickle. Independently, a redaction filter is attached to
every logger the library creates, so records are scrubbed inside
`Logger.handle` — before reaching any handler, including ones the host
application configured. Both mechanisms would have to fail for a key to leak.

### One event stream for progress and telemetry

The `EventBus` serves both the terminal progress display and any telemetry sink.
Two streams would drift, and a progress stage the telemetry never records is a
bug nobody notices until they are reading logs.

Redaction happens *in the bus*, before dispatch, so a third-party sink cannot
receive a credential. A sink that raises is disabled rather than propagated —
losing telemetry is a nuisance, losing the analysis because a dashboard was down
is not.

### Provider routing with circuit breakers

Five policies (`auto`, `fastest`, `cheapest`, `best_quality`, `local_only`) order
candidates; a per-provider circuit breaker removes the ones that are failing.
The breaker opens after repeated failures, skips the provider for a cooldown,
then lets a single probe through — so an outage degrades to a brief detour
rather than losing a provider for the whole process.

Streaming fails over only before its first chunk: after text has reached the
developer, switching would replay what they have already read.

### Failure isolation

Different subsystems have different failure semantics, chosen deliberately:

| Subsystem | On failure | Why |
|---|---|---|
| Cache | Degrade to a miss, log at debug | A broken cache must never break a build |
| Provider | Raise a typed error with remediation | The user must know and can act |
| Filesystem write | Refuse, raise | Data loss is unacceptable |
| Analyzer backend missing | Skip with a finding | Partial analysis beats no analysis |

### Safety invariants enforced in code

- Writes outside the project root are refused (`is_within` check on every path).
- Existing files are never overwritten without explicit caller confirmation, and
  are snapshotted first.
- Writes are atomic: temp file → `fsync` → rename. An interrupted run cannot
  truncate a source file.
- AI-generated code is never executed, `eval`-ed or imported.

### Retry policy

Only genuinely transient failures are retried — timeouts, connection errors, and
`429`/`5xx`. Retrying a `401` cannot succeed and only delays a clear error.

Backoff uses **full jitter** (uniform over `[0, delay]`). Without jitter, N
workers that hit the same rate limit retry in lockstep and re-trigger it. A
server-supplied `Retry-After` always wins over the computed delay.

## Module map

| Module | Responsibility |
|---|---|
| `exceptions` | Typed error hierarchy with stable codes and remediation hints |
| `models` | `CommandResult`, `Finding`, `Suggestion`, `Severity`, `Status` |
| `core.logging` | Structured logging, context binding, secret redaction |
| `core.cache` | `Cache` protocol, `DiskCache`, `NullCache` |
| `core.runtime` | Version guards, optional-backend detection, diagnostics |
| `config.models` | Frozen, validated settings dataclasses |
| `config.loader` | Five-layer configuration resolution |
| `config.paths` | Platform directories, project-root discovery |
| `config.secrets` | `Secret`, `CredentialStore` |
| `config.session` | The single piece of ambient state, lock-guarded |
| `utils.fs` | Atomic, confirmed, contained writes; guarded reads |
| `utils.text` | Token estimation and code-aware truncation |
| `utils.retry` | Retry policy with full-jitter backoff |
| `capabilities` | What a task supports, as data the engine branches on |
| `routing` | Three-tier scope resolution |
| `events` | One event stream for progress and telemetry |
| `session` | Multi-turn conversations with a token budget |
| `diagnostics` | `doctor()` as structured data |
| `prompts` | Declarative task specifications |
| `providers.router` | Selection policy and circuit breakers |
| `providers.streaming` | Shared SSE transport for all three wire formats |
| `commands.engine` | The one pipeline every command runs on |
| `commands.streaming` | Streaming entry point over the same pipeline |
| `reports.terminal` | For a person, read once, right now |
| `reports.documents` | JSON, Markdown, HTML — output that outlives the run |
| `reports.ci` | SARIF, JUnit, GitHub — output a machine parses |
| `reports.live` | Progress as it happens, on stderr |
| `commands.parsing` | Model responses treated as untrusted input |
| `cli.*` | Grouped by intent: analysis, generation, onboarding, inspection |
| `plugins` | The single third-party extension point |
| `cli` | Argument parsing and rendering only — no logic |

## Concurrency

The library holds exactly one piece of mutable process state: the active
configuration in `config.session`, guarded by an `RLock`. It is centralised there
so that no other module needs a global.

Log context binding uses `contextvars`, making it coroutine- and task-local.
Note that plain `threading.Thread` does **not** inherit context — use
`contextvars.copy_context()` to propagate bindings to a worker thread.
