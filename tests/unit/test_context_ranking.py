"""Tests for which code a question actually gets to see.

For a project-wide question this ranking *is* the answer quality: the model
cannot reason about a file that was never sent. Ranking by size alone means a
question about authentication competes against whichever module happens to be
biggest, so these tests are written as "the relevant file beats the big one".
"""

from __future__ import annotations

import pytest

from vibewithai.config import Config
from vibewithai.context import _ranked_modules, _relevance, build_context
from vibewithai.models import Finding, Severity, SourceLocation
from vibewithai.scanner import scan_project


@pytest.fixture
def ranked_project(tmp_path):
    """A project where the relevant module is deliberately the smallest."""
    src = tmp_path / "src"
    (src / "core").mkdir(parents=True)
    (src / "auth.py").write_text(
        "class TokenValidator:\n" "    def validate(self, token):\n" "        return bool(token)\n",
        encoding="utf-8",
    )
    # Much larger, and named nothing like the question.
    body = "\n".join(f"def helper_{i}():\n    return {i}\n" for i in range(120))
    (src / "core" / "utilities.py").write_text(body, encoding="utf-8")
    (src / "core" / "reporting.py").write_text(body, encoding="utf-8")
    return tmp_path


@pytest.fixture
def config(ranked_project) -> Config:
    return Config.default(project_root=ranked_project)


class TestRelevanceScoring:
    def test_no_question_scores_nothing(self, ranked_project):
        project = scan_project(config=Config.default(project_root=ranked_project))
        module = project.module_for("src/auth.py")
        assert _relevance(module, frozenset()) == 0.0

    def test_a_filename_match_outscores_a_symbol_match(self, ranked_project):
        # A filename is close to a statement of what a module is for.
        project = scan_project(config=Config.default(project_root=ranked_project))
        auth = project.module_for("src/auth.py")
        assert _relevance(auth, frozenset({"auth"})) > _relevance(auth, frozenset({"validate"}))

    def test_a_symbol_match_scores(self, ranked_project):
        project = scan_project(config=Config.default(project_root=ranked_project))
        auth = project.module_for("src/auth.py")
        assert _relevance(auth, frozenset({"tokenvalidator"})) > 0

    def test_a_package_match_scores_least(self, ranked_project):
        project = scan_project(config=Config.default(project_root=ranked_project))
        utilities = project.module_for("src/core/utilities.py")
        package_only = _relevance(utilities, frozenset({"core"}))
        name_match = _relevance(utilities, frozenset({"utilities"}))
        assert 0 < package_only < name_match


class TestModuleRanking:
    def test_the_relevant_module_beats_the_large_one(self, config):
        project = scan_project(config=config)
        ranked = _ranked_modules(project, "Where is authentication handled?", [])
        assert ranked[0].path == "src/auth.py"

    def test_without_a_question_the_largest_module_leads(self, config):
        # Size is the only signal left, and it is a reasonable one.
        project = scan_project(config=config)
        ranked = _ranked_modules(project, None, [])
        assert ranked[0].symbol_count >= ranked[-1].symbol_count
        assert ranked[0].path != "src/auth.py"

    def test_a_matching_finding_breaks_a_tie(self, config):
        project = scan_project(config=config)
        finding = Finding(
            title="Unused reporting import",
            detail="reporting imports something it never uses",
            severity=Severity.LOW,
            location=SourceLocation(path="src/core/reporting.py"),
        )
        ranked = _ranked_modules(project, "reporting problem", [finding])
        assert ranked[0].path == "src/core/reporting.py"

    def test_an_unrelated_finding_does_not_promote_its_module(self, config):
        # The bonus breaks ties; it must not outrank a real name match.
        project = scan_project(config=config)
        finding = Finding(
            title="Unused import",
            detail="unrelated to the question",
            severity=Severity.LOW,
            location=SourceLocation(path="src/core/utilities.py"),
        )
        ranked = _ranked_modules(project, "Where is authentication?", [finding])
        assert ranked[0].path == "src/auth.py"


class TestProjectWideContext:
    def test_a_question_reorders_the_structure_section(self, config):
        project = scan_project(config=config)
        context = build_context(project, config, question="How does authentication work?")
        structure = next(body for heading, body in context.sections if heading == "Structure")
        assert structure.index("src/auth.py") < structure.index("src/core/utilities.py")

    def test_the_target_path_still_wins_when_one_is_given(self, config):
        # An explicit target is not a ranking signal to be weighed; it is an
        # instruction.
        project = scan_project(config=config)
        context = build_context(
            project, config, target="src/core/utilities.py", question="authentication"
        )
        assert context.target == "src/core/utilities.py"

    def test_the_budget_is_still_respected(self, config):
        project = scan_project(config=config)
        context = build_context(project, config, question="authentication", budget=200)
        assert context.token_estimate <= 400, "ranking must not defeat the budget"
