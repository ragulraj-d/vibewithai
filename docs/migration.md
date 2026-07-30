# Migration guide

`vibewithai` has no legacy configuration format. Start with `vibewithai init`,
commit only the generated project configuration, and keep credentials outside
the repository. Existing linters can remain in place: vibewithai invokes Ruff,
Bandit, and Radon as optional local backends and normalises their findings.

For CI, begin with `vibewithai check --offline --format json`; once that output
is stable, choose a `--fail-on` severity and add provider-backed review jobs
only where AI reasoning is useful.
