# Contributing to vibewithai

Thanks for helping build this. This guide covers everything you need to make a
change that lands cleanly.

## Getting set up

```bash
git clone https://github.com/ragulraj-d/vibewithai.git
cd vibewithai

python3.11 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -e ".[dev]"
pre-commit install
```

## Running the checks

Everything CI runs, you can run locally:

```bash
pytest                      # tests
pytest --cov               # tests with coverage
ruff check .               # lint
black --check .            # formatting (Black is the only formatter)
mypy                       # strict type checking
bandit -c pyproject.toml -r src
```

Or run exactly what CI runs, on the minimum supported Python:

```bash
./scripts/ci-local.sh
```

CI uses **Python 3.11**, not whatever is on your machine. Passing on a newer
interpreter proves nothing about 3.11, so the script builds a 3.11 environment
(via `uv`) if you do not already have one.

## What we expect from a change

**Python 3.11+, fully typed.** `mypy` runs in `strict` mode across `src` and
`tests`. No `Any` without a comment explaining why, and no `# type: ignore`
without a specific error code.

**Google-style docstrings on every public symbol**, including `Args:`,
`Returns:`, and `Raises:`. Docstrings should say *why*, not restate the signature.

**Tests for every behaviour.** New code needs unit tests; bug fixes need a
regression test that fails before your change. Never call a real AI provider in a
test — use the mock provider or `respx` to stub HTTP.

**No placeholders.** No `TODO`, no `pass  # implement later`, no functions that
raise `NotImplementedError` outside of an abstract base class.

**Errors must be actionable.** Raise a `VibeError` subclass with a stable `code`
and a `remediation` sentence telling the user what to do. Never raise a bare
`Exception`, and never let a third-party exception escape the boundary of its
module — wrap it.

**Never log secrets.** Pass credentials as `Secret`. If you add a new field name
that could hold a credential, add it to `SENSITIVE_KEYS` in
`vibewithai/core/logging.py`.

## Architecture rules

The dependency graph is strictly bottom-up. A layer may import from the layers
below it, never above:

```
exceptions, models          ← no internal dependencies
core (logging, cache)       ← exceptions, models
config                      ← core, exceptions
utils                       ← core, exceptions
providers                   ← config, core, utils, models
scanner, analysis           ← config, core, utils, models
context                     ← scanner, analysis, utils
commands                    ← everything above
cli                         ← commands
```

If you need an upward import, that is a design smell — invert the dependency
with a protocol instead. Cross-layer imports at function scope to "break a
cycle" are a warning sign, not a fix.

Beyond that: single responsibility per module, composition over inheritance,
protocols over abstract base classes where structural typing suffices, and no
mutable module-level state (the one exception is the session config in
`config/session.py`, which is lock-guarded and centralised deliberately).

## Adding a provider

1. Implement the provider protocol in `src/vibewithai/providers/<name>.py`.
2. Register it in the provider registry with its key-detection pattern.
3. Add unit tests using stubbed HTTP — no live calls.
4. Document it in `docs/configuration.md` and the README's provider table.

A new provider should be one new file plus one registry entry. If it needs
changes elsewhere, the abstraction needs fixing first — please open an issue.

## Commit messages

We use [Conventional Commits](https://www.conventionalcommits.org/):

```
feat(providers): add Mistral AI provider
fix(cache): evict entries with a corrupt schema instead of raising
docs(config): document VIBEWITHAI_OFFLINE
test(retry): cover Retry-After precedence over computed backoff
```

Types: `feat`, `fix`, `docs`, `test`, `refactor`, `perf`, `build`, `ci`, `chore`.
Mark a breaking change with `!` after the type and a `BREAKING CHANGE:` footer.

## Pull requests

- Branch from `main`; keep PRs focused on one concern.
- Fill in the description: what changed, why, and how you verified it.
- Update `CHANGELOG.md` under `[Unreleased]`.
- All CI checks must pass. Coverage must not regress.
- Be responsive to review; we aim to respond within a few days.

## Reporting bugs

Include the output of:

```bash
python -c "import vibewithai, json; print(json.dumps(vibewithai.runtime_info(), indent=2))"
```

`runtime_info()` deliberately excludes environment variables and home-directory
paths, so it is safe to paste publicly. Add a minimal reproduction and the full
traceback from a `--verbose` run.

For security issues, follow [SECURITY.md](../SECURITY.md) instead — please don't
open a public issue.

## Code of Conduct

Participation is governed by our [Code of Conduct](CODE_OF_CONDUCT.md).
