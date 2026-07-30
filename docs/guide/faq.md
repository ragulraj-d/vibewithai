# FAQ

### Is this just a wrapper around an LLM API?

No. Local static analysis runs first — AST, Ruff, Bandit, Radon — and the model
is consulted only for questions those tools cannot answer. That makes runs
cheaper, faster, and deterministic where determinism is possible. Findings carry
a `source` field so you can always tell which produced what.

### Do I have to pick a provider?

No. Pass whatever keys you have to `login()` in any order; the provider is
detected from the key shape and confirmed with a health check. If the active one
is rate limited or down, the SDK switches to the next verified provider
automatically.

### What if I have no API key at all?

`login()` with no arguments checks your environment, then your stored
credentials, then a locally running Ollama. With none of those, use
`offline=True` for local static analysis only.

### Does my source code get uploaded?

Only a bounded, relevant slice — the file in question plus related imports and
symbols — and only for commands that need a model. Nothing is sent for local
analysis. Set `offline = true` to guarantee nothing leaves your machine. This is
a data-egress decision only you can make; see [SECURITY.md](../../SECURITY.md).

### Will it modify my files?

Not without explicit confirmation. Commands that would write raise
`ConfirmationRequiredError` unless you pass `apply=True` (library) or `--yes`
(CLI), and the original is backed up first. Writes outside the project root are
refused outright.

### Does it ever run AI-generated code?

Never. Generated code is returned to you as data. It is not executed, `eval`-ed,
or imported.

### Can my API key leak into logs?

Two independent mechanisms would both have to fail. `Secret` masks itself in
every stringification path, and a logging filter scrubs credential-shaped text
from every record before emission. Credentials are also absent from the `Config`
object entirely, so `config show` cannot print one.

### Can a key end up in git?

Not through this library. Credentials are read only from environment variables
and the user-level store; project config files are never consulted for them.

### Why is `import vibewithai` so fast?

It binds no submodules. A PEP 562 `__getattr__` imports each symbol's module on
first access. Cold import measures ~2 ms, and a test fails the build if it
exceeds 100 ms.

### What is the difference between `ok` and `passed`?

`ok` means the command *ran* correctly. `passed` means it found nothing blocking.
A review that runs perfectly and finds three critical bugs is `ok` but not
`passed`. Use `passed` for CI gates.

### How is `score` calculated?

100 minus a severity-weighted penalty: critical 25, high 12, medium 5, low 2,
info 0 — clamped to `[0, 100]`. Deliberately simple and stable, because a score
that shifts between releases for unchanged code is useless for tracking a trend.

### Why does `Severity.CRITICAL > Severity.HIGH` work?

Because all four comparison operators are overridden to use severity rank.
`StrEnum` would otherwise compare alphabetically and put `critical` below `high`,
silently inverting every quality gate.

### Can I use it without the CLI?

Yes — the CLI is a thin renderer over the same public functions. Everything works
from a library call, and results are plain data.

### Can I add my own provider or analyzer?

Yes. Providers implement a protocol and register with the registry; adding one
should be a single new file plus a registry entry. See the
[developer guide](../contributing/developer-guide.md).

### Which Python versions are supported?

3.11+. CI tests 3.11, 3.12 and 3.13 on Linux, macOS and Windows.

### Is it safe to run in CI?

Yes, and it is designed for it. Pass `use_user_config=False` so a developer's
personal settings cannot affect the run, supply keys via environment variables,
and gate on the exit code.

### How do I report a security issue?

Privately, per [SECURITY.md](../../SECURITY.md) — please do not open a public issue.
