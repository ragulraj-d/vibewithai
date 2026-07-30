# Architecture

## Layering

The dependency graph is strictly bottom-up. Each layer may import from the layers
below it and never from those above.

```
┌───────────────────────────────────────────────┐
│ cli                     thin renderer          │
├───────────────────────────────────────────────┤
│ commands                check, review, fix …   │
├───────────────────────────────────────────────┤
│ context      scanner    analysis    providers  │
├───────────────────────────────────────────────┤
│ config                  utils                  │
├───────────────────────────────────────────────┤
│ core                    logging, cache, runtime│
├───────────────────────────────────────────────┤
│ exceptions              models                 │
└───────────────────────────────────────────────┘
```

`exceptions` and `models` have no internal dependencies at all, which is what
lets every other layer raise and return without risking a cycle.

**Why it matters:** an upward import is always a design error, and the cheapest
way to catch one is to make the rule explicit. If a lower layer needs behaviour
from a higher one, invert the dependency with a `Protocol` rather than importing.

## Key decisions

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
`__reduce__` refuses to pickle. Independently, a logging filter scrubs
credential-shaped text from every record before emission, so the two mechanisms
would both have to fail for a key to leak.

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
| `cli` | Argument parsing and rendering only — no logic |

## Concurrency

The library holds exactly one piece of mutable process state: the active
configuration in `config.session`, guarded by an `RLock`. It is centralised there
so that no other module needs a global.

Log context binding uses `contextvars`, making it coroutine- and task-local.
Note that plain `threading.Thread` does **not** inherit context — use
`contextvars.copy_context()` to propagate bindings to a worker thread.
