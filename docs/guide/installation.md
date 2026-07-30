# Installation

## Requirements

- **Python 3.11+** (3.11, 3.12, 3.13 are tested in CI)
- Linux, macOS, or Windows

## Install

```bash
pip install vibewithai
```

With local static-analysis backends (recommended — these run before any AI call
and often answer the question without one):

```bash
pip install "vibewithai[analysis]"     # ruff, bandit, radon, libcst
```

Using [uv](https://github.com/astral-sh/uv):

```bash
uv pip install "vibewithai[analysis]"
uv tool install vibewithai              # CLI only, isolated
```

## Verify

```bash
vibewithai --version
vibewithai info
```

`info` prints your interpreter, platform and which optional backends are
available. Its output excludes environment variables and home-directory paths,
so it is safe to paste into a public bug report.

```python
import vibewithai
print(vibewithai.__version__)
```

## Runtime dependencies

Deliberately small:

| Package | Why |
|---|---|
| `httpx` | One HTTP client for all providers, instead of per-vendor SDKs |
| `platformdirs` | Correct config/cache locations on every OS |
| `rich` | CLI rendering |
| `typer` | CLI argument parsing |

None are imported by `import vibewithai` — see
[architecture](../architecture/overview.md#lazy-imports-at-the-package-root).

## Development install

```bash
git clone https://github.com/ragulraj-d/vibewithai.git
cd vibewithai
python3.11 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pre-commit install
pytest
```

## Upgrading

```bash
pip install --upgrade vibewithai
```

Check [CHANGELOG.md](../../CHANGELOG.md) before upgrading across a minor version.

## Uninstalling

```bash
pip uninstall vibewithai
```

Stored credentials and cache are left in place. To remove them too:

```bash
vibewithai config path      # shows the exact locations
vibewithai cache clear
```
