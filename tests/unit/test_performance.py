"""Budgets for the operations whose cost a user actually feels.

Performance here is a product requirement, not a nice-to-have: the SDK runs in
pre-commit hooks and editor plugins, where a slow path is paid on every save.
A benchmark nobody fails is decoration, so each budget below is set close enough
to the measured cost that a real regression trips it, and loose enough that a
shared CI runner having a bad minute does not.

Where a measurement is inherently noisy, the fastest of several runs is used.
The fastest run is the one least polluted by scheduling, and it is the number
that describes what the code costs.
"""

from __future__ import annotations

import time

import pytest

from vibewithai.analysis import run_analysis
from vibewithai.config import Config
from vibewithai.context import build_context
from vibewithai.core.cache import DiskCache
from vibewithai.prompts import task_for
from vibewithai.routing import route
from vibewithai.scanner import scan_project

#: Wall-clock ceilings, in seconds. Generous against the measured cost, because
#: a flaky performance test gets deleted rather than investigated.
SCAN_BUDGET = 2.0
ANALYSIS_COLD_BUDGET = 12.0
ANALYSIS_WARM_BUDGET = 1.0
CONTEXT_BUDGET = 0.5

#: Routing runs before anything else on every single call, so it is the one path
#: that must be genuinely free.
ROUTE_BUDGET_MS = 2.0


@pytest.fixture
def wide_project(tmp_path):
    """A project big enough for a timing to mean something."""
    package = tmp_path / "src" / "wide"
    package.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "wide"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (package / "__init__.py").write_text('"""Wide."""\n', encoding="utf-8")
    for index in range(60):
        (package / f"module_{index}.py").write_text(
            f'"""Module {index}."""\n\n\n'
            f"class Handler{index}:\n"
            f"    def handle(self, payload: dict) -> int:\n"
            f"        return len(payload) + {index}\n\n\n"
            f"def helper_{index}(value: int) -> int:\n"
            f"    return value * {index}\n",
            encoding="utf-8",
        )
    return tmp_path


@pytest.fixture
def config(wide_project) -> Config:
    return Config.default(project_root=wide_project)


def _fastest(operation, runs: int = 3) -> float:
    """Return the shortest wall-clock time over ``runs`` calls."""
    timings = []
    for _ in range(runs):
        started = time.perf_counter()
        operation()
        timings.append(time.perf_counter() - started)
    return min(timings)


class TestScanning:
    def test_scanning_stays_within_budget(self, config):
        elapsed = _fastest(lambda: scan_project(config=config))
        assert elapsed < SCAN_BUDGET, f"scan took {elapsed:.2f}s"

    def test_a_narrowed_scan_costs_less_than_a_whole_one(self, config, wide_project):
        # What `--changed-only` buys in CI, where one file changed out of sixty.
        whole = _fastest(lambda: scan_project(config=config))
        one = _fastest(lambda: scan_project(config=config, paths=["src/wide/module_3.py"]))
        assert one < whole, f"narrowed {one:.4f}s vs whole {whole:.4f}s"

    def test_the_symbol_index_is_cheap_enough_to_consult_while_routing(self, config):
        # Tier 2 routing consults it, so it must not cost a full scan — that
        # bug shipped once and made an ambiguous question 90x more expensive.
        from vibewithai.scanner import symbol_index

        symbol_index(config=config)
        elapsed = _fastest(lambda: symbol_index(config=config), runs=5)
        assert elapsed < 0.1, f"symbol index took {elapsed * 1000:.1f}ms"


class TestAnalysis:
    def test_a_cold_analysis_stays_within_budget(self, config):
        project = scan_project(config=config)
        started = time.perf_counter()
        run_analysis(project, config)
        elapsed = time.perf_counter() - started
        assert elapsed < ANALYSIS_COLD_BUDGET, f"analysis took {elapsed:.2f}s"

    def test_a_warm_analysis_is_near_instant(self, config, tmp_path):
        # This is the number that makes `check` usable in a hook: an unchanged
        # project must not be re-analysed.
        project = scan_project(config=config)
        cache = DiskCache(tmp_path / "cache")
        run_analysis(project, config, cache=cache)

        started = time.perf_counter()
        report = run_analysis(project, config, cache=cache)
        elapsed = time.perf_counter() - started

        assert report.files_cached > 0, "nothing was served from cache"
        assert elapsed < ANALYSIS_WARM_BUDGET, f"warm analysis took {elapsed:.2f}s"

    def test_an_edited_file_is_the_only_one_reanalysed(self, config, tmp_path, wide_project):
        project = scan_project(config=config)
        cache = DiskCache(tmp_path / "cache")
        run_analysis(project, config, cache=cache)

        edited = wide_project / "src" / "wide" / "module_7.py"
        edited.write_text(edited.read_text(encoding="utf-8") + "\nX = 1\n", encoding="utf-8")

        report = run_analysis(scan_project(config=config), config, cache=cache)
        assert (
            report.files_cached > report.files_analyzed
        ), f"{report.files_analyzed} files re-analysed after editing one"


class TestContextBuilding:
    def test_building_a_context_stays_within_budget(self, config):
        project = scan_project(config=config)
        elapsed = _fastest(
            lambda: build_context(project, config, question="how does handling work?")
        )
        assert elapsed < CONTEXT_BUDGET, f"context build took {elapsed:.2f}s"

    def test_the_context_respects_its_token_budget(self, config):
        # The budget is what keeps a prompt from being rejected by the provider.
        project = scan_project(config=config)
        context = build_context(project, config, budget=4000)
        assert context.token_estimate <= 4000 * 1.1


class TestRouting:
    def test_routing_is_effectively_free(self):
        # It runs before everything, on every call, including ones that turn out
        # to need nothing else at all.
        spec = task_for("ask")
        elapsed = _fastest(
            lambda: route("where is authentication implemented?", task=spec), runs=50
        )
        assert elapsed * 1000 < ROUTE_BUDGET_MS, f"routing took {elapsed * 1000:.3f}ms"

    def test_a_general_question_never_touches_the_project(self, config):
        # The whole point of the scope router: a question about Python must not
        # pay for a scan of the user's repository.
        import vibewithai

        started = time.perf_counter()
        result = vibewithai.ask("What is a Python decorator?", config=config)
        elapsed = time.perf_counter() - started

        assert result.metadata["scope"]["scope"] == "general"
        assert result.files == 0
        # No provider is configured, so this fails fast — but it must fail fast
        # *without* having scanned anything.
        assert elapsed < SCAN_BUDGET, f"a general question took {elapsed:.2f}s"
