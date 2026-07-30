# Best practices

Ordered roughly by how much each one saves you.

## Start offline, and keep the gate there

```bash
vibewithai check --offline --fail-on high
```

`check` runs static analysis only. It is deterministic, needs no credential,
costs nothing, and on an unchanged project it is served from cache in
milliseconds — which is what makes it viable in a pre-commit hook rather than a
nightly job.

Make this your gate. Add AI-backed commands as *reporting*, not as gating: model
output is probabilistic, and a build that fails differently on identical code
teaches people to ignore it.

## Scope AI commands to what changed

```bash
vibewithai review --changed-only --format github
```

`review` over a whole repository costs real money on every pull request. Over a
diff it costs cents. `--changed-only` works on `check`, `review` and `security`.

## Let the scope router do its job

Ask questions in the words you would use with a colleague. "Where is
authentication handled?" is routed to your project; "What is a Python
decorator?" is answered without scanning anything and without sending your code
anywhere.

When a question really is about one file, say so — `--file src/auth.py` — and
the context is built around that file and its actual collaborators rather than
around a guess.

## Use a session for follow-up questions

```python
session = vibewithai.chat()
session.ask("Where is rate limiting implemented?")
session.ask("Is it thread-safe?")     # "it" resolves against the first answer
```

Each one-shot `ask()` re-scans and re-sends the project. A session builds the
context once and keeps it, which is both cheaper and better: the third question
usually depends on the first answer.

Call `clear_context()` after editing files, or the pinned snapshot no longer
matches what is on disk.

## Pick the output that suits the reader

| Reader | Format |
|---|---|
| A person, now | `terminal` (default) |
| A script | `json` |
| A pull request | `github` — inline annotations, no token needed |
| GitHub Security tab | `sarif` |
| A CI test-report view | `junit` |

[`docs/ci/github-actions.yml`](ci/github-actions.yml) has working examples of
each. Pick one; running all three reports the same problems three times.

## Never gate the SARIF upload

```yaml
- run: vibewithai check --format sarif > results.sarif
  continue-on-error: true
- uses: github/codeql-action/upload-sarif@v3
```

If the upload is skipped because the gate failed, the Security tab keeps showing
yesterday's findings — including the ones you have already fixed.

## Keep credentials out of the repository

Use environment variables or `vibewithai login`. Project configuration files are
never consulted for credentials, so a key cannot reach version control through
one — though it can still reach it through a `.env` you forgot to ignore.

In CI, pass `use_user_config=False` (library) so a developer's personal defaults
cannot influence a run.

## Read before you apply

Generated artifacts are returned as data. `--yes` (CLI) or `apply=True`
(library) is what writes them, and existing files are backed up first. Keep a
clean working tree when running `fix` or `refactor` so the diff is easy to
inspect and revert.

## Set the failure threshold deliberately

`--fail-on` defaults to `high`. Lower it and you gate on style preferences;
raise it and you ship reachable bugs. Decide once, put it in `vibewithai.toml`,
and let CI and local runs share it:

```toml
[analysis]
blocking_severity = "high"
```

## Check the cost before scaling a job

```python
result = vibewithai.review()
print(result.cost_usd)     # None when the model's price is unknown
```

`None` means the model is not in the price table — it is never a guess. Treat it
as "measure this yourself", not as "free".

## Diagnose before you debug

```bash
vibewithai doctor          # exits non-zero only if something is actually broken
vibewithai doctor --format json
```

It reports the Python version, which analyzers are installed, whether a
credential is configured, cache writability, credential-file permissions, and
whether the circuit breaker has taken any provider out of rotation.
