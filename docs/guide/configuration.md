# Configuration

## Precedence

Highest wins:

1. **Arguments** passed to the call — `load_config(offline=True)`, CLI flags
2. **Environment variables** — `VIBEWITHAI_*`
3. **Project config** — `vibewithai.toml`, `.vibewithai.toml`, or
   `[tool.vibewithai]` in `pyproject.toml`
4. **User config** — `<user config dir>/config.toml`
5. **Built-in defaults**

Nested tables merge key-by-key. Scalars and lists are replaced wholesale, so a
project setting a list fully overrides the user's list rather than appending.

Inspect what actually resolved:

```bash
vibewithai config show
vibewithai config show --json
vibewithai config path      # where every file lives
```

## Credentials are not part of this hierarchy

Credentials resolve only from:

1. `VIBEWITHAI_<PROVIDER>_API_KEY`
2. The provider's conventional variable (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
   `GEMINI_API_KEY`, …)
3. The user-level credential store (`vibewithai login`)

**Project config files are never consulted for credentials**, so a key cannot be
committed to version control through one. See [SECURITY.md](../../SECURITY.md).

## Project file

```toml
# vibewithai.toml
default_provider = "openai"      # null = use the first verified provider
offline          = false         # true = local static analysis only, no network
confirm_writes   = true          # false disables the overwrite guard (not advised)
max_context_tokens = 12000

# Top-level provider keys apply to every provider as defaults.
timeout     = 60.0
temperature = 0.1

[providers.openai]
model   = "gpt-4o-mini"
timeout = 30.0                   # overrides the top-level default

[providers.ollama]
base_url = "http://localhost:11434"
model    = "llama3.1"

[providers.azure]
base_url    = "https://your-resource.openai.azure.com"
api_version = "2024-10-21"        # unknown keys land in `extra`

[auth]
verify_on_login    = true        # live health check per credential
verify_timeout     = 10.0
fallback           = true        # switch providers on rate limit / outage
max_fallbacks      = 3
probe_unknown_keys = true        # identify keys matching no known prefix
allow_local        = true        # fall back to a local Ollama
preferred_order    = ["openai", "anthropic"]
policy             = "auto"      # auto | fastest | cheapest | best_quality | local_only
failure_threshold  = 3           # consecutive failures before a provider is skipped
cooldown           = 60.0        # seconds it stays out before a probe is allowed

[analysis]
analyzers         = ["ast", "ruff", "bandit", "radon"]  # built-ins to run
disable           = []           # silence any analyzer, built-in or plugin
exclude           = [".git", "__pycache__", ".venv", "node_modules", "*_pb2.py"]
max_file_size     = 512000
max_files         = 5000
blocking_severity = "high"       # info | low | medium | high | critical
follow_symlinks   = false
workers           = 4            # omit to derive from CPU count

[cache]
enabled     = true
ttl         = 86400              # seconds; omit or null to never expire
max_entries = 5000
# directory = "~/.cache/vibewithai"

[logging]
level  = "WARNING"               # DEBUG | INFO | WARNING | ERROR | CRITICAL
format = "text"                  # text | json
```

Equivalent inside `pyproject.toml`:

```toml
[tool.vibewithai]
default_provider = "openai"

[tool.vibewithai.analysis]
blocking_severity = "high"
```

A bare `pyproject.toml` with no `[tool.vibewithai]` table is ignored, so it never
shadows a dedicated `vibewithai.toml`.

## Analyzers and plugins

`analyzers` lists the **built-in** backends to run. Analyzers contributed by
plugins are not listed there: installing a plugin is already an explicit choice,
so they run by default. Either kind is silenced through `disable`:

```toml
[analysis]
disable = ["radon", "acme-typecheck"]
```

Plugins are discovered on the first analysis of a process, never at import —
`import vibewithai` stays free of side effects.

## Environment variables

| Variable | Maps to |
|---|---|
| `VIBEWITHAI_PROVIDER` | `default_provider` |
| `VIBEWITHAI_MODEL` | model for the default provider |
| `VIBEWITHAI_BASE_URL` | endpoint override |
| `VIBEWITHAI_OFFLINE` | `offline` |
| `VIBEWITHAI_CONFIRM_WRITES` | `confirm_writes` |
| `VIBEWITHAI_MAX_CONTEXT_TOKENS` | `max_context_tokens` |
| `VIBEWITHAI_PROJECT_ROOT` | `project_root` |
| `VIBEWITHAI_TIMEOUT` | per-request timeout |
| `VIBEWITHAI_MAX_RETRIES` | retry attempts |
| `VIBEWITHAI_TEMPERATURE` | sampling temperature |
| `VIBEWITHAI_MAX_OUTPUT_TOKENS` | generation cap |
| `VIBEWITHAI_LOG_LEVEL` / `VIBEWITHAI_LOG_FORMAT` | logging |
| `VIBEWITHAI_CACHE_ENABLED` / `_TTL` / `_MAX_ENTRIES` | cache |
| `VIBEWITHAI_VERIFY_ON_LOGIN` / `_VERIFY_TIMEOUT` | auth |
| `VIBEWITHAI_FALLBACK` / `_MAX_FALLBACKS` | auth |
| `VIBEWITHAI_PROBE_UNKNOWN_KEYS` / `_ALLOW_LOCAL` | auth |
| `VIBEWITHAI_PREFERRED_ORDER` | comma-separated provider order |
| `VIBEWITHAI_PROVIDER_POLICY` | `auto` / `fastest` / `cheapest` / `best_quality` / `local_only` |
| `VIBEWITHAI_FAILURE_THRESHOLD` | failures before a provider is skipped |
| `VIBEWITHAI_COOLDOWN` | seconds a failing provider stays out |
| `VIBEWITHAI_ANALYZERS` / `_EXCLUDE` | comma-separated lists |
| `VIBEWITHAI_DISABLE_ANALYZERS` | analyzers to skip, comma-separated |
| `VIBEWITHAI_MAX_FILE_SIZE` / `_MAX_FILES` / `_WORKERS` | analysis |
| `VIBEWITHAI_BLOCKING_SEVERITY` | failure threshold |

Path overrides (useful in CI and containers):

| Variable | Effect |
|---|---|
| `VIBEWITHAI_CONFIG_DIR` | User configuration directory |
| `VIBEWITHAI_CACHE_DIR` | Cache directory |
| `VIBEWITHAI_CREDENTIALS_FILE` | Exact credentials file path |

Booleans accept `true/false`, `1/0`, `yes/no`, `on/off`. Lists accept
comma-separated strings. An unrecognised `VIBEWITHAI_*` variable is ignored
rather than rejected, because the same namespace also carries credentials.

## From Python

```python
from vibewithai import load_config, set_active_config, using_config

config = load_config(
    project_root="/path/to/project",
    offline=True,
    use_user_config=False,      # ignore personal defaults — do this in CI
)

set_active_config(config)       # install process-wide

with using_config(config):      # or scope it to a block
    ...
```

`Config` is frozen. Derive variants with `with_overrides()`:

```python
strict = config.with_overrides(confirm_writes=True, offline=False)
```

## Reproducible CI

```yaml
env:
  VIBEWITHAI_OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
  VIBEWITHAI_LOG_FORMAT: json
  VIBEWITHAI_CACHE_DIR: .cache/vibewithai
```

Pass `use_user_config=False` (library) so a developer's personal defaults can
never influence a CI run.
