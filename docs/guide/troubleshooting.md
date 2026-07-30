# Troubleshooting

Start here:

```bash
vibewithai info                    # versions, platform, available backends
vibewithai config show             # what configuration actually resolved
vibewithai config path             # where each file lives
vibewithai config providers        # which credentials are visible
vibewithai --verbose <command>     # debug logging on stderr
```

Every error raised by this library carries a remediation hint. The CLI prints it
as `hint:`; in Python it is `error.remediation`.

---

## `MissingCredentialsError`

No credential resolved for the provider.

```bash
vibewithai config providers        # what is currently visible
export VIBEWITHAI_OPENAI_API_KEY=sk-proj-...
# or
vibewithai login
```

Most common cause: the variable is set in a different shell, or set *after* the
process started. Environment is read at call time, not import time — but a
process that has already started will not see a change made in your terminal.

## `InvalidCredentialsError`

The provider rejected the key (401/403). Possible reasons:

- The key was revoked or has expired
- The key lacks the required scope for the model you requested
- You pasted a *project* id or organisation id instead of the key
- Trailing whitespace or quotes were included

`vibewithai config providers` shows a short hint of the stored key so you can
confirm which one is in use without printing it.

## `RateLimitError`

Automatic fallback normally handles this by switching to your next verified
provider. If it surfaces:

- You have only one provider configured — add another to `login()`
- Fallback is disabled — set `auth.fallback = true`
- All providers are limited — reduce `analysis.workers` or enable caching

## `TimeoutError` / `NetworkError`

```toml
[providers.openai]
timeout = 120.0
```

Behind a corporate proxy, `httpx` honours `HTTPS_PROXY` and `NO_PROXY`. For
air-gapped environments use `offline = true`.

## `ConfirmationRequiredError`

Working as intended: a command tried to modify a file and you had not authorised
it.

```python
vibewithai.fix(apply=True)     # library
```

```bash
vibewithai fix --yes           # CLI
```

Review `result.artifacts` first. The original file is backed up as
`<name>.vibe.bak` before replacement.

## `FileAccessError: destination escapes the project root`

A write target resolved outside your project. This guard is not configurable —
it is what prevents a path-traversal write from AI or user input. Run the command
from the correct project root, or set `VIBEWITHAI_PROJECT_ROOT`.

## `AnalyzerNotAvailableError`

```bash
pip install --force-reinstall vibewithai
```

Or drop the backend from `analysis.analyzers`. Analysis continues with whatever
is available rather than failing outright.

## Configuration seems to be ignored

```bash
vibewithai config show
```

The `sources` list at the bottom shows which files contributed, least significant
first. Common causes:

- The file is not at the detected project root — check `vibewithai config path`
- You used `[tool.vibewithai]` in a file other than `pyproject.toml`
- An environment variable is overriding it (environment beats project config)
- A typo in the key name — unknown keys are ignored, not rejected

## `Configuration file … contains invalid TOML`

The message includes the line number. A frequent mistake is an unquoted string:

```toml
default_provider = openai      # wrong
default_provider = "openai"    # right
```

## Slow runs

```bash
vibewithai cache stats
```

- Ensure `cache.enabled = true`
- Raise `analysis.workers`
- Narrow `analysis.exclude` so vendored trees are pruned
- Lower `max_context_tokens` to reduce prompt size

## Stale or corrupt cache

Corrupt entries are detected and evicted automatically. To reset manually:

```bash
vibewithai cache clear
vibewithai cache clear --expired-only
vibewithai cache clear --namespace check
```

## Warning: credentials file is accessible to other users

```bash
chmod 600 "$(vibewithai config path | awk '/credentials/{print $2}')"
```

## Permission denied writing credentials

The user config directory is not writable — common in containers. Use
environment variables instead, or point elsewhere:

```bash
export VIBEWITHAI_CONFIG_DIR=/writable/path
```

## Still stuck?

Open an issue with:

```bash
python -c "import vibewithai, json; print(json.dumps(vibewithai.runtime_info(), indent=2))"
```

plus a minimal reproduction and the `--verbose` output. `runtime_info()` excludes
environment variables and home paths, so it is safe to post publicly.

For security issues, follow [SECURITY.md](../../SECURITY.md) instead.
