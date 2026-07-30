# 16. Lazy imports at the package root

**Status:** Accepted · **Since:** 1.0.0

**Decision.** `__getattr__` (PEP 562) resolves public names on first access.
Import cost is ~2 ms against a 100 ms budget, enforced by a test.

**Why.** The SDK sits in pre-commit hooks and editor plugins, where import cost
is paid on every invocation. Eagerly importing `httpx`, `rich` and `typer` would
cost ~200 ms for a call that may only need `Severity`.

**The trap this creates.** A submodule named after a public function shadows it:
`from .stream import ...` rebinds `stream` to the module. It happened; there is
now a test asserting no exported name resolves to a module.
