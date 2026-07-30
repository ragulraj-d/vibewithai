# Developer guide

For contributors and for anyone extending the SDK. Setup and house rules live in
[CONTRIBUTING.md](../../.github/CONTRIBUTING.md); this covers extension points and the
reasoning behind them.

## The layering rule

Imports flow strictly bottom-up:

```
exceptions, models → core → config, utils → providers, scanner, analysis
                                          → context → commands → cli
```

An upward import is a design error. Invert it with a `Protocol` instead. A
function-scope import added to "break a cycle" is a warning sign — the one
legitimate use of deferred imports here is lazy loading for import speed, which
is confined to the package root and a few documented call sites.

## Adding a provider

A provider is one file plus one registry entry. If you find yourself editing
anything else, the abstraction needs fixing first — please open an issue.

Every provider implements the same interface:

```python
class Provider(Protocol):
    name: str

    def authenticate(self, secret: Secret) -> None: ...
    def health_check(self) -> bool: ...
    def chat(self, messages: Sequence[Message], **options) -> Completion: ...
    def generate(self, prompt: str, **options) -> Completion: ...
    def embeddings(self, texts: Sequence[str]) -> list[list[float]]: ...
```

Rules:

- **Wrap every third-party exception.** No `httpx.HTTPError` may escape your
  module. Translate to `NetworkError`, `TimeoutError`, `RateLimitError`,
  `InvalidCredentialsError` or `InvalidResponseError` so the retry layer and the
  CLI can act on it.
- **Map status codes correctly.** `401`/`403` → `InvalidCredentialsError` (never
  retried). `429` → `RateLimitError`, carrying `retry_after` when the response
  provides it. `5xx` → `ProviderError` with `status_code` in `context`.
- **Never log the key.** Take a `Secret` and call `.reveal()` at the point the
  header is built, not earlier.
- **Reuse the HTTP client.** One pooled `httpx.Client` per provider instance;
  creating one per request destroys connection reuse.
- **Register the key pattern centrally.** Detection lives in the registry, never
  scattered across modules.

Then: unit tests with stubbed HTTP (`respx`) — never a live call — and an entry
in `docs/configuration.md` and the README provider table.

## Adding an analyzer

Analyzers turn tool output into `Finding` objects:

```python
class Analyzer(Protocol):
    name: str
    def available(self) -> bool: ...
    def analyze(self, target: Path, config: Config) -> list[Finding]: ...
```

- Return `available() is False` rather than raising when the backend is not
  installed; the pipeline skips you and continues. A missing optional tool must
  never fail the whole run.
- Set `source` to your analyzer name and `confidence=1.0` for deterministic
  results.
- Map the tool's severity onto ours honestly. Inflating severity makes quality
  gates useless.
- Use `SourceLocation.from_path(path, root=config.project_root)` so paths are
  displayed relative to the project.

## Error design

Every error must be catchable by category, carry a stable `code`, and offer an
actionable `remediation`:

```python
class ProviderQuotaExceededError(ProviderError):
    """The account's quota is exhausted."""

    code = "quota_exceeded"

    def __init__(self, provider: str, *, reset_at: str | None = None) -> None:
        super().__init__(
            f"Provider {provider!r} quota is exhausted.",
            provider=provider,
            remediation="Add billing credit, or switch provider with --provider.",
            context={"reset_at": reset_at},
        )
```

Codes are part of the public contract — never change what one means. `context`
must never contain a credential; run values through
`vibewithai.config.redact` first if there is any doubt.

## Working with results

Build results incrementally, then derive the verdict:

```python
result = CommandResult(command="check")
with result_timer() as timer:
    result.extend_findings(run_analysis())
timer.apply(result)

result.derive_status()   # from findings; never overwrites ERROR
result.derive_score()
```

Never return a bare string, and never `print()` from anything below the CLI
layer — the ruff config blocks it.

## Import-time cost

`import vibewithai` must stay under 100 ms;
`tests/unit/test_package.py` enforces it and also asserts that `httpx`, `rich`,
`typer` and `vibewithai.config` are *not* imported as a side effect.

If you add a public symbol, add one line to `_EXPORTS` and one to `__all__` in
`src/vibewithai/__init__.py`. A test keeps the two in sync. Do not add a
module-level import there.

## Testing conventions

- Never call a real provider. Use stubbed HTTP or the mock provider.
- The autouse `isolate_environment` fixture redirects config, cache and
  credential paths into `tmp_path` and clears inherited credential variables —
  do not bypass it.
- Inject clocks and sleeps (`retry_call(..., sleep=lambda _: None)`) so tests
  stay fast and deterministic.
- Test names should state the behaviour, not the method:
  `test_expired_entries_are_treated_as_misses_and_evicted`.
- When a test encodes a subtle invariant, add a one-line comment saying what
  regression it guards against.

## Release

1. Update `__version__` in `src/vibewithai/__about__.py` (single source of truth).
2. Move `[Unreleased]` to a dated version heading in `CHANGELOG.md`.
3. `python -m build && twine check --strict dist/*`
4. Verify the wheel in a clean venv: import, then `vibewithai --version`.
5. Tag `vX.Y.Z` and push; CI publishes.
