# Quick start

## 1. Authenticate

Pass API keys positionally, in any order. The provider is detected from the key
itself — you never name it:

```python
import vibewithai

vibewithai.login(
    "sk-proj-xxxxxxxx",   # OpenAI
    "AIzaSyxxxxxxxx",     # Google Gemini
    "xai-xxxxxxxx",       # xAI (Grok)
    "sk-ant-xxxxxxxx",    # Anthropic
)
```

Each credential is detected, verified with a lightweight health check, and the
first working one becomes active. The rest stay ready as fallbacks.

Prefer keeping keys out of code:

```bash
export VIBEWITHAI_OPENAI_API_KEY=sk-proj-...
# conventional vendor variables work too
export ANTHROPIC_API_KEY=sk-ant-...
```

```python
vibewithai.login()    # env vars → stored credentials → local Ollama
```

Or store them once:

```bash
vibewithai login
```

## 2. Analyse

```python
result = vibewithai.check()

print(result.score)      # 0–100
print(result.summary)
print(result.status)     # Status.WARNING
```

## 3. Read the result

Every command returns a `CommandResult`:

```python
result = vibewithai.review()

for finding in result.findings:
    print(f"{finding.location}  [{finding.severity}]  {finding.title}")
    print(f"    {finding.detail}")
    print(f"    from {finding.source} (confidence {finding.confidence})")
```

`source` tells you whether a finding came from deterministic static analysis
(`"ruff"`, `"bandit"`) or from a model (`"ai:openai"`) — so you always know how
much to trust it.

### Filter by severity

```python
from vibewithai import Severity

blockers = result.findings_at_or_above(Severity.HIGH)   # most severe first
print(result.counts_by_severity)   # {'info': 2, 'low': 5, ..., 'critical': 0}
```

### Use it as a gate

```python
result = vibewithai.check()

if not result:                      # falsy only when the tool itself errored
    raise SystemExit(2)

if not result.passed:               # False when blocking findings exist
    raise SystemExit(result.exit_code)
```

`ok` and `passed` mean different things on purpose. `ok` answers "did the tool
run?" — it is false only for an execution error. `passed` answers "is the code
fine?" Use `passed` for gates; use `ok` to tell a broken tool from a bad verdict.

### Export

```python
result.to_dict()                    # JSON-serialisable, safe to log
result.to_json(indent=2)
```

## In CI

```yaml
- run: pip install "vibewithai[analysis]"
- run: vibewithai check --fail-on high
  env:
    VIBEWITHAI_OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

Exit codes: `0` clean or below threshold, `1` blocking findings, `2` execution
error.

## Without any AI

Local static analysis only — nothing leaves your machine:

```python
config = vibewithai.load_config(offline=True)
vibewithai.set_active_config(config)
result = vibewithai.check()
```

## Logging

Silent until you ask for it:

```python
vibewithai.configure_logging(level="INFO")            # human readable
vibewithai.configure_logging(level="DEBUG", fmt="json")  # for aggregators
```

Logs go to **stderr**, so piping machine-readable output on stdout stays clean.
Credentials are scrubbed from every record before emission.

## Safety

- Nothing is written without explicit confirmation, and originals are backed up.
- Generated code is returned as data and never executed.
- Writes cannot escape the project root.

```python
result = vibewithai.fix()
print(result.artifacts)             # proposed content, not yet on disk
result = vibewithai.fix(apply=True) # opt in to writing
```
