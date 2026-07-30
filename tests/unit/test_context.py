"""Tests for relevance-ranked model context construction."""

from __future__ import annotations

import pytest

from vibewithai.config import Config
from vibewithai.context import build_context
from vibewithai.exceptions import ContextBuildError
from vibewithai.scanner import scan_project


def test_target_is_included_and_context_stays_within_a_normal_budget(project) -> None:
    """The requested file is more valuable than optional supporting context."""
    config = Config.default(project_root=project)
    info = scan_project(project, config=config)
    context = build_context(info, config, target="src/sample/core.py", budget=512)
    assert context.target == "src/sample/core.py"
    assert "src/sample/core.py" in context.files_included
    assert context.token_estimate <= 512


def test_related_test_modules_are_included_before_other_context(project) -> None:
    """Tests describe expected behaviour and are ranked as useful collaborators."""
    tests = project / "tests"
    tests.mkdir()
    (tests / "test_core.py").write_text("from sample.core import add\n", encoding="utf-8")
    config = Config.default(project_root=project)
    info = scan_project(project, config=config)
    context = build_context(info, config, target="src/sample/core.py", budget=512)
    assert "tests/test_core.py" in context.files_included


def test_rejects_target_outside_project(project) -> None:
    """Context construction must not read arbitrary files supplied by callers."""
    config = Config.default(project_root=project)
    info = scan_project(project, config=config)
    with pytest.raises(ContextBuildError, match="not part"):
        build_context(info, config, target="../outside.py")
