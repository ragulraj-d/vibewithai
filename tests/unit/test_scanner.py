"""Tests for project discovery."""

from __future__ import annotations

import pytest

from vibewithai.config import Config
from vibewithai.exceptions import ScannerError
from vibewithai.scanner import scan_project


@pytest.fixture
def scanned(project):
    """Scan the sample project fixture."""
    return scan_project(project, config=Config.default(project_root=project))


class TestScanning:
    def test_finds_python_modules(self, scanned):
        paths = {m.path for m in scanned.modules}
        assert "src/sample/core.py" in paths
        assert "src/sample/__init__.py" in paths

    def test_prunes_excluded_directories(self, scanned):
        # Pruning during the walk is what keeps large repositories fast.
        for module in scanned.modules:
            assert "node_modules" not in module.path
            assert "__pycache__" not in module.path
            assert ".venv" not in module.path
            assert ".git/" not in module.path

    def test_rejects_a_missing_root(self, tmp_path):
        with pytest.raises(ScannerError, match="does not exist"):
            scan_project(tmp_path / "nope")

    def test_rejects_a_file_as_root(self, project):
        with pytest.raises(ScannerError, match="not a directory"):
            scan_project(project / "pyproject.toml")

    def test_can_scan_an_explicit_file_list(self, project):
        info = scan_project(
            project,
            config=Config.default(project_root=project),
            paths=["src/sample/core.py"],
        )
        assert info.total_files == 1

    def test_honours_the_file_cap(self, project):
        from dataclasses import replace

        config = Config.default(project_root=project)
        config = config.with_overrides(analysis=replace(config.analysis, max_files=1))
        info = scan_project(project, config=config)
        assert info.total_files == 1
        assert info.truncated

    def test_reads_gitignore_patterns(self, project):
        (project / ".gitignore").write_text("generated\n", encoding="utf-8")
        (project / "generated").mkdir()
        (project / "generated" / "x.py").write_text("y = 1\n", encoding="utf-8")
        info = scan_project(project, config=Config.default(project_root=project))
        assert not any("generated" in m.path for m in info.modules)


class TestSymbolExtraction:
    def test_extracts_functions_with_signatures(self, scanned):
        core = scanned.module_for("src/sample/core.py")
        assert core is not None
        add = next(f for f in core.functions if f.name == "add")
        assert add.args == ("a", "b")
        assert add.is_documented

    def test_extracts_classes_and_methods(self, project):
        (project / "src" / "sample" / "models.py").write_text(
            "class User(Base):\n"
            '    """A user."""\n\n'
            "    def save(self) -> None:\n"
            "        pass\n\n"
            "    async def load(self, key: str) -> None:\n"
            "        pass\n",
            encoding="utf-8",
        )
        info = scan_project(project, config=Config.default(project_root=project))
        module = info.module_for("src/sample/models.py")
        klass = module.classes[0]
        assert klass.name == "User"
        assert klass.bases == ("Base",)
        assert {m.name for m in klass.methods} == {"save", "load"}
        assert next(m for m in klass.methods if m.name == "load").is_async

    def test_extracts_imports(self, project):
        (project / "src" / "sample" / "io.py").write_text(
            "import os\nimport json\nfrom pathlib import Path\n", encoding="utf-8"
        )
        info = scan_project(project, config=Config.default(project_root=project))
        module = info.module_for("src/sample/io.py")
        assert {"os", "json", "pathlib"} <= set(module.imports)

    def test_computes_cyclomatic_complexity(self, project):
        (project / "src" / "sample" / "branchy.py").write_text(
            "def f(x):\n"
            "    if x > 0:\n"
            "        for i in range(x):\n"
            "            if i % 2:\n"
            "                return i\n"
            "    elif x < 0 and x > -10:\n"
            "        return 0\n"
            "    return None\n",
            encoding="utf-8",
        )
        info = scan_project(project, config=Config.default(project_root=project))
        module = info.module_for("src/sample/branchy.py")
        assert module.functions[0].complexity >= 5

    def test_a_simple_function_has_complexity_one(self, scanned):
        core = scanned.module_for("src/sample/core.py")
        assert next(f for f in core.functions if f.name == "add").complexity == 1


class TestErrorTolerance:
    def test_a_syntax_error_does_not_stop_the_scan(self, project):
        (project / "src" / "sample" / "broken.py").write_text(
            "def oops(\n    this is not python\n", encoding="utf-8"
        )
        info = scan_project(project, config=Config.default(project_root=project))
        broken = info.module_for("src/sample/broken.py")
        assert broken is not None
        assert not broken.ok
        assert "syntax error" in broken.error
        # Everything else still parsed.
        assert info.module_for("src/sample/core.py").ok

    def test_broken_modules_are_reported_separately(self, project):
        (project / "src" / "sample" / "broken.py").write_text("def (:", encoding="utf-8")
        info = scan_project(project, config=Config.default(project_root=project))
        assert len(info.broken_modules) == 1


class TestProjectMetadata:
    def test_detects_dependencies_from_pyproject(self, project):
        (project / "pyproject.toml").write_text(
            '[project]\nname = "s"\nversion = "0.1"\n'
            'dependencies = ["fastapi>=0.100", "pydantic"]\n',
            encoding="utf-8",
        )
        info = scan_project(project, config=Config.default(project_root=project))
        assert {"fastapi", "pydantic"} <= info.dependencies

    def test_detects_dependencies_from_requirements(self, project):
        (project / "requirements.txt").write_text(
            "# a comment\nflask==2.0\nrequests\n-e .\n", encoding="utf-8"
        )
        info = scan_project(project, config=Config.default(project_root=project))
        assert {"flask", "requests"} <= info.dependencies

    def test_detects_a_framework_from_dependencies(self, project):
        (project / "pyproject.toml").write_text(
            '[project]\nname = "s"\nversion = "0.1"\ndependencies = ["fastapi"]\n',
            encoding="utf-8",
        )
        info = scan_project(project, config=Config.default(project_root=project))
        assert "FastAPI" in info.frameworks
        assert info.primary_framework == "FastAPI"

    def test_detects_a_framework_from_imports_alone(self, project):
        # A framework can be used without appearing in any manifest.
        (project / "src" / "sample" / "web.py").write_text(
            "import flask\n\napp = flask.Flask(__name__)\n", encoding="utf-8"
        )
        info = scan_project(project, config=Config.default(project_root=project))
        assert "Flask" in info.frameworks

    def test_finds_entry_points(self, project):
        (project / "main.py").write_text(
            'if __name__ == "__main__":\n    print("hi")\n', encoding="utf-8"
        )
        info = scan_project(project, config=Config.default(project_root=project))
        assert "main.py" in info.entry_points

    def test_finds_packages(self, scanned):
        assert "sample" in scanned.packages


class TestIncrementalDigest:
    def test_the_digest_is_stable_for_unchanged_content(self, project):
        config = Config.default(project_root=project)
        first = scan_project(project, config=config)
        second = scan_project(project, config=config)
        assert first.digest == second.digest

    def test_editing_a_file_changes_its_digest_only(self, project):
        config = Config.default(project_root=project)
        before = scan_project(project, config=config)
        (project / "src" / "sample" / "core.py").write_text(
            '"""Core."""\n\n\ndef add(a: int, b: int) -> int:\n'
            '    """Sum."""\n    return a + b + 0\n',
            encoding="utf-8",
        )
        after = scan_project(project, config=config)

        changed = {
            m.path
            for m in after.modules
            if before.module_for(m.path) and before.module_for(m.path).digest != m.digest
        }
        assert changed == {"src/sample/core.py"}
        assert before.digest != after.digest


class TestRelationships:
    def test_finds_importers_of_a_module(self, project):
        (project / "src" / "sample" / "user.py").write_text(
            "from sample.core import add\n\n\ndef double(x):\n    return add(x, x)\n",
            encoding="utf-8",
        )
        info = scan_project(project, config=Config.default(project_root=project))
        importers = {m.path for m in info.importers_of("src/sample/core.py")}
        assert "src/sample/user.py" in importers

    def test_module_lookup_accepts_relative_and_absolute_paths(self, project, scanned):
        assert scanned.module_for("src/sample/core.py") is not None
        assert scanned.module_for(project / "src" / "sample" / "core.py") is not None

    def test_separates_tests_from_sources(self, project):
        (project / "tests").mkdir(exist_ok=True)
        (project / "tests" / "test_core.py").write_text("def test_x(): pass\n", encoding="utf-8")
        info = scan_project(project, config=Config.default(project_root=project))
        assert len(info.test_modules) == 1
        assert all(not m.is_test for m in info.source_modules)


class TestReporting:
    def test_metrics_cover_the_headline_numbers(self, scanned):
        metrics = scanned.metrics()
        assert metrics["files"] > 0
        assert metrics["lines"] > 0
        assert 0.0 <= metrics["documented_ratio"] <= 1.0

    def test_to_dict_is_json_serialisable(self, scanned):
        import json

        assert json.loads(json.dumps(scanned.to_dict()))["files"] > 0

    def test_is_iterable_and_sized(self, scanned):
        assert len(scanned) == len(list(scanned))
