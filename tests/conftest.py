"""Shared pytest fixtures.

The autouse ``isolate_environment`` fixture is the most important thing here: it
redirects every user-level path into a temporary directory and strips inherited
``VIBEWITHAI_*`` / vendor credential variables. Without it, a developer's real
config or a CI secret could change test outcomes, and a test could overwrite a
real credentials file.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from vibewithai.config import Config, reset_active_config
from vibewithai.core.logging import ROOT_LOGGER_NAME, reset_logging

#: Repository root, derived once. Tests that read checked-in files — the source
#: tree, the README, the CI workflow — import this instead of counting `..`
#: upwards, which silently resolves to the wrong place after a directory move.
REPO_ROOT = Path(__file__).parent.parent
SRC_ROOT = REPO_ROOT / "src" / "vibewithai"
GOLDEN_ROOT = Path(__file__).parent / "golden"

#: Vendor variables the credential store honours; cleared so the host
#: environment cannot leak into assertions.
_VENDOR_VARS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "CLAUDE_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OCI_API_KEY",
    "OLLAMA_API_KEY",
    "XAI_API_KEY",
    "HF_TOKEN",
    "GITHUB_TOKEN",
)


@pytest.fixture(autouse=True)
def fixed_terminal_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the terminal width so rendered-output assertions are deterministic.

    `rich` wraps at the terminal width and styles according to the terminal's
    colour support, both of which differ between a developer's shell and a CI
    runner. Without pinning, a test that passes locally fails in CI purely
    because a cell wrapped at a different column or a word was split across two
    escape sequences.
    """
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("LINES", "50")
    monkeypatch.delenv("TERM", raising=False)

    # Colour is pinned off for the same reason as width. `rich` styles an option
    # name one hyphen-separated run at a time, so with colour on `--changed-only`
    # arrives as three escape-wrapped fragments and `"--changed-only" in output`
    # is False. GitHub Actions forces colour on, which is how that reached CI
    # and not a single developer's terminal.
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)

    # The CLI's Console objects are module-level, so an environment variable set
    # after import may not reach them. Setting the width directly is exact.
    from vibewithai import cli

    monkeypatch.setattr(cli.out, "_width", 200, raising=False)
    monkeypatch.setattr(cli.err, "_width", 200, raising=False)


@pytest.fixture(autouse=True)
def isolate_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Redirect all user-level paths into ``tmp_path`` and clear credential vars.

    Yields:
        The isolated home directory backing config, cache and credentials.
    """
    home = tmp_path / "home"
    config_dir = home / "config"
    cache_directory = home / "cache"
    config_dir.mkdir(parents=True)
    cache_directory.mkdir(parents=True)

    monkeypatch.setenv("VIBEWITHAI_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("VIBEWITHAI_CACHE_DIR", str(cache_directory))
    monkeypatch.setenv("VIBEWITHAI_CREDENTIALS_FILE", str(config_dir / "credentials.toml"))

    for name in _VENDOR_VARS:
        monkeypatch.delenv(name, raising=False)
    for name in list(os_environ_keys()):
        if name.startswith("VIBEWITHAI_") and name not in {
            "VIBEWITHAI_CONFIG_DIR",
            "VIBEWITHAI_CACHE_DIR",
            "VIBEWITHAI_CREDENTIALS_FILE",
        }:
            monkeypatch.delenv(name, raising=False)

    reset_active_config()
    yield home
    reset_active_config()


def os_environ_keys() -> tuple[str, ...]:
    """Return a snapshot of environment variable names.

    Snapshotted so that deleting entries during iteration is safe.
    """
    import os

    return tuple(os.environ)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Create a minimal realistic Python project and return its root.

    Returns:
        Directory containing ``pyproject.toml`` and a small package.
    """
    root = tmp_path / "sample_project"
    package = root / "src" / "sample"
    package.mkdir(parents=True)

    (root / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (package / "__init__.py").write_text('"""Sample package."""\n', encoding="utf-8")
    (package / "core.py").write_text(
        '"""Core module."""\n\n\ndef add(a: int, b: int) -> int:\n'
        '    """Return the sum."""\n    return a + b\n',
        encoding="utf-8",
    )
    # Directories that must be pruned by the scanner.
    for ignored in (".git", "__pycache__", ".venv/lib", "node_modules"):
        (root / ignored).mkdir(parents=True, exist_ok=True)
        (root / ignored / "junk.py").write_text("x = 1\n", encoding="utf-8")
    return root


@pytest.fixture
def config(project: Path) -> Config:
    """Return a default configuration scoped to the sample project."""
    return Config.default(project_root=project)


@pytest.fixture
def captured_logs() -> Iterator[list[logging.LogRecord]]:
    """Capture records emitted by the library logger, bypassing formatters.

    Yields:
        The list records are appended to as the test runs.
    """
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger(ROOT_LOGGER_NAME)
    handler = _Collector(level=logging.DEBUG)
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        reset_logging()
