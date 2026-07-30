"""Tests for filesystem, text and retry utilities."""

from __future__ import annotations

import stat
import sys

import pytest

from vibewithai.exceptions import (
    ConfirmationRequiredError,
    FileAccessError,
    InvalidCredentialsError,
    NetworkError,
    ProviderError,
    RateLimitError,
    TimeoutError,
)
from vibewithai.utils.fs import (
    atomic_write,
    backup_file,
    is_binary,
    is_within,
    iter_files,
    read_text,
    safe_write,
)
from vibewithai.utils.retry import RetryPolicy, is_retryable, retry_call
from vibewithai.utils.text import (
    estimate_tokens,
    fit_to_tokens,
    indent,
    mask_middle,
    normalise_newlines,
    truncate,
    truncate_lines,
)


class TestEstimateTokens:
    def test_empty_text_is_zero(self):
        assert estimate_tokens("") == 0

    def test_grows_with_length(self):
        assert estimate_tokens("a" * 100) < estimate_tokens("a" * 1000)

    def test_code_is_denser_than_prose_of_the_same_length(self):
        length = 400
        code = "def f(x):\n    return x + 1\n" * 15
        prose = "the quick brown fox jumps over the lazy dog " * 10
        assert estimate_tokens(code[:length], code=True) > estimate_tokens(
            prose[:length], code=False
        )

    def test_never_underestimates_a_known_case(self):
        # Conservative by design: overestimating wastes budget, underestimating
        # gets the request rejected by the provider.
        text = "hello world " * 100
        assert estimate_tokens(text) >= len(text) / 4

    def test_auto_detects_code(self):
        assert estimate_tokens("def f(): return 1") == estimate_tokens(
            "def f(): return 1", code=True
        )


class TestTruncate:
    def test_leaves_short_text_untouched(self):
        assert truncate("short", 100) == "short"

    def test_shortens_to_the_limit(self):
        assert len(truncate("a" * 200, 50)) <= 50

    def test_appends_a_marker_when_shortened(self):
        assert truncate("a" * 200, 50).endswith("…")

    def test_rejects_a_non_positive_limit(self):
        with pytest.raises(ValueError, match="greater than zero"):
            truncate("x", 0)

    def test_handles_a_limit_shorter_than_the_marker(self):
        assert len(truncate("abcdef", 1)) == 1


class TestFitToTokens:
    def test_leaves_text_within_budget_untouched(self):
        assert fit_to_tokens("hello", 100) == "hello"

    def test_result_respects_the_budget(self):
        result = fit_to_tokens("word " * 1000, 50)
        assert estimate_tokens(result) <= 50

    def test_rejects_a_non_positive_budget(self):
        with pytest.raises(ValueError):
            fit_to_tokens("x", 0)


class TestTruncateLines:
    def test_leaves_short_text_untouched(self):
        assert truncate_lines("a\nb", 10) == "a\nb"

    def test_keeps_the_requested_number_of_lines(self):
        result = truncate_lines("\n".join(str(i) for i in range(100)), 5)
        assert result.splitlines()[:5] == ["0", "1", "2", "3", "4"]

    def test_notes_how_many_lines_were_dropped(self):
        assert "95 more lines" in truncate_lines("\n".join(str(i) for i in range(100)), 5)

    def test_uses_the_singular_for_one_dropped_line(self):
        assert "1 more line" in truncate_lines("a\nb", 1)

    def test_rejects_a_non_positive_limit(self):
        with pytest.raises(ValueError):
            truncate_lines("x", 0)


class TestTextHelpers:
    def test_mask_middle_keeps_a_short_prefix(self):
        assert mask_middle("sk-proj-abcdefghijkl", keep_start=7) == "sk-proj…"

    def test_mask_middle_can_keep_a_suffix(self):
        assert mask_middle("sk-proj-abcdefghijkl", keep_start=7, keep_end=2) == "sk-proj…kl"

    def test_mask_middle_fully_masks_short_values(self):
        assert mask_middle("abc") == "………"

    def test_normalise_newlines_handles_crlf_and_cr(self):
        assert normalise_newlines("a\r\nb\rc") == "a\nb\nc"

    def test_indent_skips_blank_lines(self):
        assert indent("a\n\nb", "  ") == "  a\n\n  b"


class TestIsWithin:
    def test_accepts_a_descendant(self, tmp_path):
        assert is_within(tmp_path / "a" / "b.py", tmp_path) is True

    def test_accepts_the_root_itself(self, tmp_path):
        assert is_within(tmp_path, tmp_path) is True

    def test_rejects_a_sibling_directory(self, tmp_path):
        assert is_within(tmp_path.parent / "elsewhere", tmp_path) is False

    def test_rejects_a_traversal_escape(self, tmp_path):
        assert is_within(tmp_path / ".." / ".." / "etc" / "passwd", tmp_path) is False


class TestReadText:
    def test_reads_a_utf8_file(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        assert read_text(target) == "x = 1\n"

    def test_normalises_line_endings(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_bytes(b"a\r\nb\r\n")
        assert read_text(target) == "a\nb\n"

    def test_rejects_a_missing_file(self, tmp_path):
        with pytest.raises(FileAccessError, match="does not exist"):
            read_text(tmp_path / "nope.py")

    def test_rejects_a_directory(self, tmp_path):
        with pytest.raises(FileAccessError, match="directory"):
            read_text(tmp_path)

    def test_rejects_a_file_over_the_size_limit(self, tmp_path):
        target = tmp_path / "big.py"
        target.write_text("x" * 1000, encoding="utf-8")
        with pytest.raises(FileAccessError, match="exceeding"):
            read_text(target, max_bytes=100)

    def test_rejects_binary_content(self, tmp_path):
        target = tmp_path / "a.pyc"
        target.write_bytes(b"\x00\x01\x02binary")
        with pytest.raises(FileAccessError, match="binary"):
            read_text(target)

    def test_falls_back_to_latin1_for_undecodable_bytes(self, tmp_path):
        target = tmp_path / "legacy.py"
        target.write_bytes("# café\n".encode("latin-1"))
        assert "caf" in read_text(target)


class TestIsBinary:
    def test_detects_a_nul_byte(self, tmp_path):
        target = tmp_path / "b.bin"
        target.write_bytes(b"abc\x00def")
        assert is_binary(target) is True

    def test_text_is_not_binary(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("x = 1", encoding="utf-8")
        assert is_binary(target) is False

    def test_fails_closed_for_an_unreadable_path(self, tmp_path):
        assert is_binary(tmp_path / "missing") is True


class TestAtomicWrite:
    def test_creates_a_new_file(self, tmp_path):
        target = atomic_write(tmp_path / "new.py", "x = 1\n")
        assert target.read_text(encoding="utf-8") == "x = 1\n"

    def test_creates_missing_parent_directories(self, tmp_path):
        target = atomic_write(tmp_path / "a" / "b" / "c.py", "x")
        assert target.exists()

    def test_replaces_existing_content(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("old", encoding="utf-8")
        atomic_write(target, "new")
        assert target.read_text(encoding="utf-8") == "new"

    def test_leaves_no_temporary_files_behind(self, tmp_path):
        workspace = tmp_path / "workspace"
        atomic_write(workspace / "a.py", "x")
        assert [p.name for p in workspace.iterdir()] == ["a.py"]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions only")
    def test_preserves_the_existing_file_mode(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("old", encoding="utf-8")
        target.chmod(0o640)
        atomic_write(target, "new")
        assert stat.S_IMODE(target.stat().st_mode) == 0o640

    def test_reports_an_unwritable_destination(self, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_text("x", encoding="utf-8")
        with pytest.raises(FileAccessError):
            atomic_write(blocker / "nested.py", "x")


class TestBackupFile:
    def test_returns_none_for_a_missing_source(self, tmp_path):
        assert backup_file(tmp_path / "nope.py") is None

    def test_copies_the_content(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("original", encoding="utf-8")
        backup = backup_file(target)
        assert backup is not None
        assert backup.read_text(encoding="utf-8") == "original"

    def test_never_overwrites_an_existing_backup(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("v1", encoding="utf-8")
        first = backup_file(target)
        target.write_text("v2", encoding="utf-8")
        second = backup_file(target)
        assert first != second
        assert first.read_text(encoding="utf-8") == "v1"


class TestSafeWrite:
    def test_creates_a_new_file_without_confirmation(self, tmp_path):
        # Creating a new file destroys nothing, so it needs no opt-in.
        target = safe_write(tmp_path / "new.py", "x = 1\n", root=tmp_path)
        assert target.read_text(encoding="utf-8") == "x = 1\n"

    def test_refuses_to_overwrite_without_confirmation(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("original", encoding="utf-8")
        with pytest.raises(ConfirmationRequiredError) as info:
            safe_write(target, "replaced", root=tmp_path, operation="fix")
        assert target.read_text(encoding="utf-8") == "original"
        assert str(target) in info.value.targets

    def test_overwrites_when_confirmed(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("original", encoding="utf-8")
        safe_write(target, "replaced", root=tmp_path, confirmed=True)
        assert target.read_text(encoding="utf-8") == "replaced"

    def test_backs_up_before_overwriting(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("original", encoding="utf-8")
        safe_write(target, "replaced", root=tmp_path, confirmed=True)
        backups = list(tmp_path.glob("*.vibe.bak"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == "original"

    def test_backup_can_be_disabled(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_text("original", encoding="utf-8")
        safe_write(target, "replaced", root=tmp_path, confirmed=True, backup=False)
        assert not list(tmp_path.glob("*.vibe.bak"))

    def test_refuses_to_write_outside_the_project_root(self, tmp_path):
        root = tmp_path / "project"
        root.mkdir()
        with pytest.raises(FileAccessError, match="escapes"):
            safe_write(tmp_path / "outside.py", "x", root=root)

    def test_refuses_a_traversal_path(self, tmp_path):
        root = tmp_path / "project"
        root.mkdir()
        with pytest.raises(FileAccessError, match="escapes"):
            safe_write(root / ".." / "escaped.py", "x", root=root)


class TestIterFiles:
    def test_finds_python_files(self, project):
        names = {
            p.name
            for p in iter_files(project, exclude=(".git", "__pycache__", ".venv", "node_modules"))
        }
        assert "core.py" in names
        assert "__init__.py" in names

    def test_prunes_excluded_directories(self, project):
        found = list(iter_files(project, exclude=(".git", "__pycache__", ".venv", "node_modules")))
        assert not any("node_modules" in str(p) for p in found)
        assert not any("__pycache__" in str(p) for p in found)

    def test_filters_by_suffix(self, project):
        (project / "notes.md").write_text("# notes", encoding="utf-8")
        assert all(p.suffix == ".py" for p in iter_files(project, suffixes=(".py",)))

    def test_empty_suffixes_yields_every_file(self, project):
        (project / "notes.md").write_text("# notes", encoding="utf-8")
        names = {p.name for p in iter_files(project, suffixes=(), exclude=(".git",))}
        assert "notes.md" in names

    def test_respects_the_file_cap(self, project):
        assert len(list(iter_files(project, max_files=1))) == 1

    def test_supports_glob_exclusions(self, project):
        (project / "generated_pb2.py").write_text("x = 1", encoding="utf-8")
        found = {p.name for p in iter_files(project, exclude=("*_pb2.py", ".git"))}
        assert "generated_pb2.py" not in found

    def test_skips_symlinks_by_default(self, project, tmp_path):
        outside = tmp_path / "outside.py"
        outside.write_text("x = 1", encoding="utf-8")
        link = project / "linked.py"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):  # pragma: no cover - Windows without privilege
            pytest.skip("symlinks unavailable")
        assert "linked.py" not in {p.name for p in iter_files(project)}


class TestRetryPolicy:
    def test_rejects_invalid_bounds(self):
        with pytest.raises(ValueError):
            RetryPolicy(attempts=0)
        with pytest.raises(ValueError):
            RetryPolicy(base_delay=-1)
        with pytest.raises(ValueError):
            RetryPolicy(base_delay=10, max_delay=1)
        with pytest.raises(ValueError):
            RetryPolicy(multiplier=0.5)

    def test_delays_grow_exponentially_without_jitter(self):
        policy = RetryPolicy(attempts=4, base_delay=1.0, multiplier=2.0, jitter=False)
        assert list(policy.delays()) == [1.0, 2.0, 4.0]

    def test_delays_are_capped(self):
        policy = RetryPolicy(
            attempts=6, base_delay=1.0, multiplier=10.0, max_delay=5.0, jitter=False
        )
        assert max(policy.delays()) == 5.0

    def test_jitter_keeps_delays_within_the_cap(self):
        policy = RetryPolicy(attempts=10, base_delay=1.0, max_delay=4.0, jitter=True)
        assert all(0.0 <= delay <= 4.0 for delay in policy.delays())

    def test_retry_after_overrides_the_computed_delay(self):
        policy = RetryPolicy(base_delay=100.0, max_delay=200.0, jitter=False)
        assert policy.delay_for(1, retry_after=7.0) == 7.0

    def test_retry_after_is_still_capped(self):
        policy = RetryPolicy(max_delay=10.0, jitter=False)
        assert policy.delay_for(1, retry_after=9999.0) == 10.0

    def test_retry_after_can_be_ignored(self):
        policy = RetryPolicy(base_delay=1.0, jitter=False, respect_retry_after=False)
        assert policy.delay_for(1, retry_after=99.0) == 1.0

    def test_disabled_policy_makes_one_attempt(self):
        assert RetryPolicy.disabled().attempts == 1


class TestIsRetryable:
    @pytest.mark.parametrize(
        "error",
        [
            NetworkError("x", provider="p"),
            TimeoutError("p", 1.0),
            RateLimitError("p"),
            ProviderError("x", provider="p", context={"status_code": 503}),
            ProviderError("x", provider="p", context={"status_code": 429}),
        ],
    )
    def test_transient_failures_are_retryable(self, error):
        assert is_retryable(error) is True

    @pytest.mark.parametrize(
        "error",
        [
            InvalidCredentialsError("p"),
            ProviderError("x", provider="p", context={"status_code": 400}),
            ProviderError("x", provider="p", context={"status_code": 404}),
            ValueError("unrelated"),
        ],
    )
    def test_permanent_failures_are_not_retryable(self, error):
        # Retrying a 401 cannot succeed; it only delays a clear error.
        assert is_retryable(error) is False


class TestRetryCall:
    def test_returns_immediately_on_success(self):
        assert retry_call(lambda: "ok") == "ok"

    def test_retries_until_success(self):
        attempts = []

        def flaky() -> str:
            attempts.append(1)
            if len(attempts) < 3:
                raise NetworkError("boom", provider="p")
            return "ok"

        result = retry_call(
            flaky, policy=RetryPolicy(attempts=5, base_delay=0), sleep=lambda _: None
        )
        assert result == "ok"
        assert len(attempts) == 3

    def test_reraises_after_exhausting_attempts(self):
        with pytest.raises(NetworkError):
            retry_call(
                lambda: (_ for _ in ()).throw(NetworkError("boom", provider="p")),
                policy=RetryPolicy(attempts=2, base_delay=0),
                sleep=lambda _: None,
            )

    def test_does_not_retry_a_permanent_failure(self):
        attempts = []

        def unauthorised() -> None:
            attempts.append(1)
            raise InvalidCredentialsError("p")

        with pytest.raises(InvalidCredentialsError):
            retry_call(unauthorised, policy=RetryPolicy(attempts=5), sleep=lambda _: None)
        assert len(attempts) == 1

    def test_sleeps_between_attempts(self):
        slept: list[float] = []
        with pytest.raises(NetworkError):
            retry_call(
                lambda: (_ for _ in ()).throw(NetworkError("x", provider="p")),
                policy=RetryPolicy(attempts=3, base_delay=1.0, jitter=False),
                sleep=slept.append,
            )
        assert len(slept) == 2

    def test_honours_retry_after_from_the_error(self):
        slept: list[float] = []
        with pytest.raises(RateLimitError):
            retry_call(
                lambda: (_ for _ in ()).throw(RateLimitError("p", retry_after=3.0)),
                policy=RetryPolicy(attempts=2, base_delay=100.0, max_delay=200.0, jitter=False),
                sleep=slept.append,
            )
        assert slept == [3.0]

    def test_logs_each_retry(self, captured_logs):
        with pytest.raises(NetworkError):
            retry_call(
                lambda: (_ for _ in ()).throw(NetworkError("x", provider="p")),
                policy=RetryPolicy(attempts=3, base_delay=0),
                sleep=lambda _: None,
                label="probe",
            )
        messages = [r.getMessage() for r in captured_logs]
        assert sum("retrying" in m for m in messages) == 2
