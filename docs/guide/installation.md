# Installation

## Requirements

- **Python 3.11+** (3.11, 3.12, 3.13 and 3.14 are tested in CI)
- Linux, macOS, or Windows

## Install

```bash
pip install vibewithai
```

That is everything. The static-analysis backends come with it, so the first
`vibewithai check` finds real problems rather than reporting that its analyzers
are missing.

Using [uv](https://github.com/astral-sh/uv):

```bash
uv pip install vibewithai
uv tool install vibewithai              # CLI only, isolated
```

> `pip install "vibewithai[analysis]"` still resolves — the extra is kept as an
> empty alias so existing CI files and lockfiles do not break — but it installs
> nothing that a plain install does not.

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

| Package | Why |
|---|---|
| `httpx` | One HTTP client for all providers, instead of per-vendor SDKs |
| `platformdirs` | Correct config/cache locations on every OS |
| `rich` | CLI rendering |
| `typer` | CLI argument parsing |
| `ruff` | Fast lint rules, normalised into findings |
| `bandit` | Security rules |
| `radon` | Complexity and maintainability metrics |
| `libcst` | Lossless syntax tree for structural analysis |

**None of them is imported by `import vibewithai`** — see
[architecture](../architecture/overview.md#lazy-imports-at-the-package-root).
The import stays around 2 ms whether or not an analyzer ever runs, so the cost
of shipping them is disk space rather than start-up time.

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
