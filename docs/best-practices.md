# Best practices

Run `vibewithai check --offline` in CI first: it is deterministic, needs no
credential, and turns static findings into a quality gate. Use `--format json`
when another tool consumes the result and set `--fail-on high` (or a stricter
level) deliberately.

Keep credentials in environment variables or the credential store created by
`vibewithai login`; never place them in project configuration. Review generated
artifacts before applying them, then use `--yes` only when you intend to write.

Use `--changed-only` in pull-request jobs to analyse the diff quickly, and run a
full `check` periodically to catch cross-project structure issues.
