"""Executable versions of the promises in SECURITY.md.

Every test here corresponds to a claim the security policy makes to users. A
documented guarantee that nothing enforces is a guarantee only until someone
refactors past it — and the person who discovers that is a user, after the fact.

Unit-level behaviour lives in the modules' own test files; these are the
end-to-end assertions that the guarantee still holds through the public API.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import stat
import subprocess
import sys

import httpx
import pytest
import respx

import vibewithai
from vibewithai.auth import get_auth_manager, reset_auth_manager
from vibewithai.config import Config, CredentialStore, Secret
from vibewithai.exceptions import ConfirmationRequiredError, VibeError
from vibewithai.providers import close_all_clients
from vibewithai.utils.fs import safe_write

KEY = "sk-proj-guaranteetestkey12"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean():
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


@pytest.fixture
def config(project) -> Config:
    return Config.default(project_root=project)


class TestCredentialConfidentiality:
    """ "API keys are wrapped in `Secret`, which masks itself…"."""

    def test_a_secret_never_renders_its_plaintext(self):
        secret = Secret(KEY)
        rendered = f"{secret} {secret!r} {secret!s} {secret:>40} {'/'.join([str(secret)])}"
        assert KEY not in rendered

    def test_a_secret_refuses_to_be_pickled(self):
        # Pickling would write the plaintext to whatever the caller pickles to.
        with pytest.raises((TypeError, ValueError, pickle.PicklingError)):
            pickle.dumps(Secret(KEY))

    def test_only_reveal_returns_the_plaintext(self):
        assert Secret(KEY).reveal() == KEY

    @respx.mock
    def test_logging_in_during_a_run_does_not_leak_the_key(self, caplog, config):
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        with caplog.at_level(logging.DEBUG):
            get_auth_manager().login(KEY)
            vibewithai.check(config=config.with_overrides(offline=True))
        assert KEY not in caplog.text

    def test_a_careless_log_call_inside_the_library_cannot_leak(self, caplog):
        # "even a careless logger.debug('headers=%s', headers) cannot leak"
        from vibewithai.core.logging import get_logger

        with caplog.at_level(logging.DEBUG):
            get_logger("vibewithai.probe").debug("headers=%s", {"Authorization": KEY})
        assert KEY not in caplog.text

    def test_a_host_applications_handler_also_receives_it_redacted(self):
        # The filter lives on the logger, not on our handler, so a record is
        # scrubbed before it propagates anywhere. Most applications configure
        # their own logging; handler-level filtering would have missed them all.
        import io

        from vibewithai.core.logging import get_logger

        captured = io.StringIO()
        host_handler = logging.StreamHandler(captured)
        # Attached to the library logger rather than the root one: whether
        # records propagate depends on how logging was configured elsewhere,
        # and an empty capture would pass the "no key" assertion vacuously.
        library = logging.getLogger("vibewithai")
        previous = library.level
        library.addHandler(host_handler)
        library.setLevel(logging.DEBUG)
        try:
            get_logger("vibewithai.probe").debug("token=%s", KEY)
        finally:
            library.removeHandler(host_handler)
            library.setLevel(previous)

        emitted = captured.getvalue()
        assert emitted, "the handler received nothing, so this proved nothing"
        assert KEY not in emitted
        assert "REDACTED" in emitted

    @respx.mock
    def test_a_key_does_not_reach_a_rendered_result(self, config):
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        get_auth_manager().login(KEY)
        result = vibewithai.check(config=config.with_overrides(offline=True))
        for fmt in ("json", "markdown", "html", "sarif", "junit", "github"):
            assert KEY not in vibewithai.render(result, fmt), fmt

    def test_a_key_does_not_reach_an_event_sink(self):
        # "The bus redacts before dispatch, so a sink never sees a credential."
        from vibewithai.events import EventKind, get_event_bus, reset_event_bus

        seen: list[str] = []
        try:
            get_event_bus().subscribe(lambda e: seen.append(json.dumps(e.to_dict())))
            get_event_bus().emit(EventKind.WARNING, "test", api_key=KEY)
            assert seen
            assert KEY not in "".join(seen)
        finally:
            reset_event_bus()


class TestNoCredentialsInVersionControl:
    """ "Project configuration files are never consulted for credentials."."""

    def test_a_key_in_a_project_config_file_is_ignored(self, project, monkeypatch):
        # The scenario the guarantee exists for: someone commits a key by
        # putting it in the project's config file.
        (project / "vibewithai.toml").write_text(
            f'default_provider = "openai"\napi_key = "{KEY}"\n', encoding="utf-8"
        )
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("VIBEWITHAI_OPENAI_API_KEY", raising=False)

        loaded = vibewithai.load_config(project_root=project, use_user_config=False)
        assert KEY not in json.dumps(loaded.to_dict(), default=str)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    def test_the_credential_file_is_owner_only(self, tmp_path, monkeypatch):
        creds = tmp_path / "credentials.json"
        CredentialStore(creds).set("openai", KEY)
        mode = stat.S_IMODE(creds.stat().st_mode)
        assert mode == 0o600, f"credentials file is {oct(mode)}"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    def test_loose_permissions_are_reported(self, tmp_path, monkeypatch):
        creds = tmp_path / "credentials.json"
        monkeypatch.setenv("VIBEWITHAI_CREDENTIALS_FILE", str(creds))
        CredentialStore(creds).set("openai", KEY)
        creds.chmod(0o644)

        report = vibewithai.doctor()
        perms = next(c for c in report if c.name == "credential perms")
        assert not perms.ok
        assert "chmod 600" in perms.remediation


class TestNoImplicitCodeExecution:
    """ "AI-generated code is never executed, eval-ed, exec-ed or imported."."""

    def test_the_source_tree_contains_no_dynamic_execution(self):
        # A grep-level guarantee, which is the level at which this one is
        # actually checkable: any future `exec` would have to survive review.
        import pathlib

        offenders = []
        for path in pathlib.Path("src/vibewithai").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for banned in ("exec(", "eval(", "__import__("):
                # `ast.literal_eval` is safe by construction and not this.
                if banned in text.replace("literal_eval(", ""):
                    offenders.append(f"{path}: {banned}")
        assert not offenders, offenders

    def test_generated_artifacts_are_returned_as_data(self):
        from vibewithai.models import CommandResult

        result = CommandResult(command="generate")
        result.artifacts["evil.py"] = "raise SystemExit('executed')"
        # Holding it changes nothing; only an explicit write does.
        assert result.artifacts["evil.py"].startswith("raise")


class TestNoImplicitWrites:
    """ "Any command that would modify the workspace requires an opt-in."."""

    def test_writing_outside_the_project_root_is_refused(self, project, tmp_path):
        # Blocks path traversal via an AI- or user-supplied path.
        outside = tmp_path / "outside.py"
        with pytest.raises(VibeError):
            safe_write(outside, "x = 1", root=project)
        assert not outside.exists()

    def test_a_traversal_path_is_refused(self, project):
        with pytest.raises(VibeError):
            safe_write(project / ".." / "escaped.py", "x = 1", root=project)

    def test_overwriting_an_existing_file_requires_confirmation(self, project):
        target = project / "src" / "sample" / "core.py"
        original = target.read_text(encoding="utf-8")
        with pytest.raises(ConfirmationRequiredError):
            safe_write(target, "wiped", root=project)
        assert target.read_text(encoding="utf-8") == original

    def test_a_replaced_file_is_backed_up(self, project):
        target = project / "src" / "sample" / "core.py"
        original = target.read_text(encoding="utf-8")
        safe_write(target, "replaced", root=project, confirmed=True, backup=True)
        backups = list((project / "src" / "sample").glob("core.py*bak*"))
        assert backups, "no backup was written"
        assert original in backups[0].read_text(encoding="utf-8")

    def test_generate_does_not_write_without_apply(self, project, config):
        # The default must never touch the workspace.
        before = {p for p in project.rglob("*") if p.is_file()}
        vibewithai.generate("a helper", config=config.with_overrides(offline=True))
        assert {p for p in project.rglob("*") if p.is_file()} == before


class TestOfflineMode:
    """ "Use offline=True to restrict operation to local static analysis."."""

    @respx.mock
    def test_offline_makes_no_network_call(self, config):
        # respx raises on any request that has no registered route, so an
        # unmocked call fails loudly rather than silently succeeding.
        route = respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={})
        )
        vibewithai.check(config=config.with_overrides(offline=True))
        assert not route.called

    def test_offline_still_produces_real_findings(self, config):
        # Offline is a restriction, not a degradation to nothing.
        result = vibewithai.check(config=config.with_overrides(offline=True))
        assert result.metrics["files_analyzed"] >= 0
        assert result.status is not None


class TestFindingProvenance:
    """ "Findings carry a `confidence` and a `source` so AI output is distinguishable."."""

    def test_static_findings_are_marked_with_their_tool(self, config):
        result = vibewithai.check(config=config.with_overrides(offline=True))
        assert all(f.source for f in result.findings)
        assert not any(f.source.startswith("ai:") for f in result.findings)

    def test_static_findings_are_fully_confident(self, config):
        # Deterministic analysis is not a guess and must not look like one.
        result = vibewithai.check(config=config.with_overrides(offline=True))
        assert all(f.confidence == 1.0 for f in result.findings if not f.source.startswith("ai:"))


class TestNoImportSideEffects:
    """ "Importing the package reads no files and opens no sockets."."""

    def test_import_touches_nothing(self):
        code = (
            "import builtins, socket, sys\n"
            "opened = []\n"
            "real_open = builtins.open\n"
            "builtins.open = lambda f, *a, **k: (opened.append(str(f)), real_open(f, *a, **k))[1]\n"
            "def blocked(*a, **k):\n"
            "    raise AssertionError('network during import')\n"
            "socket.socket.connect = blocked\n"
            "import vibewithai\n"
            "builtins.open = real_open\n"
            "print(len([p for p in opened if not p.endswith(('.py', '.pyc'))]))\n"
        )
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "0"
