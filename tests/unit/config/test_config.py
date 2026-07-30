"""Tests for configuration models, paths, layered loading and session state."""

from __future__ import annotations

import pytest

from vibewithai.config import (
    AnalysisSettings,
    AuthSettings,
    CacheSettings,
    Config,
    LoggingSettings,
    ProviderSettings,
    load_config,
)
from vibewithai.config.paths import (
    cache_dir,
    credentials_file,
    find_project_config,
    find_project_root,
    user_config_file,
    user_dir,
)
from vibewithai.config.session import (
    get_active_config,
    reset_active_config,
    set_active_config,
    update_active_config,
    using_config,
)
from vibewithai.core.logging import LogFormat, LogLevel
from vibewithai.exceptions import ConfigurationError, InvalidConfigurationError
from vibewithai.models import Severity


class TestProviderSettings:
    def test_defaults_are_sane(self):
        settings = ProviderSettings(name="openai")
        assert settings.timeout == 60.0
        assert settings.max_retries == 2

    def test_rejects_an_empty_name(self):
        with pytest.raises(InvalidConfigurationError):
            ProviderSettings(name="  ")

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("timeout", 0.0),
            ("timeout", -1.0),
            ("temperature", -0.1),
            ("temperature", 2.1),
            ("max_retries", -1),
            ("max_output_tokens", 0),
        ],
    )
    def test_rejects_out_of_range_values(self, field, value):
        with pytest.raises(InvalidConfigurationError):
            ProviderSettings(name="openai", **{field: value})

    @pytest.mark.parametrize("url", ["ftp://x", "example.com", "//example.com"])
    def test_rejects_a_non_http_base_url(self, url):
        with pytest.raises(InvalidConfigurationError, match="http"):
            ProviderSettings(name="openai", base_url=url)

    def test_accepts_http_and_https_base_urls(self):
        assert ProviderSettings(name="p", base_url="http://localhost:11434").base_url
        assert ProviderSettings(name="p", base_url="https://api.example.com").base_url

    def test_merged_with_ignores_none_values(self):
        base = ProviderSettings(name="openai", model="gpt-4o-mini")
        assert base.merged_with(model=None).model == "gpt-4o-mini"
        assert base.merged_with(model="gpt-4o").model == "gpt-4o"

    def test_is_immutable(self):
        with pytest.raises(AttributeError):
            ProviderSettings(name="openai").timeout = 1.0  # type: ignore[misc]


class TestAuthSettings:
    def test_defaults_enable_verification_and_fallback(self):
        settings = AuthSettings()
        assert settings.verify_on_login is True
        assert settings.fallback is True
        assert settings.allow_local is True

    def test_rejects_a_non_positive_timeout(self):
        with pytest.raises(InvalidConfigurationError):
            AuthSettings(verify_timeout=0)

    def test_rejects_negative_max_fallbacks(self):
        with pytest.raises(InvalidConfigurationError):
            AuthSettings(max_fallbacks=-1)


class TestCacheSettings:
    def test_allows_a_null_ttl_meaning_never_expire(self):
        assert CacheSettings(ttl=None).ttl is None

    def test_rejects_a_non_positive_ttl(self):
        with pytest.raises(InvalidConfigurationError):
            CacheSettings(ttl=0)

    def test_rejects_a_zero_entry_cap(self):
        with pytest.raises(InvalidConfigurationError):
            CacheSettings(max_entries=0)


class TestLoggingSettings:
    def test_coerces_string_inputs_to_enums(self):
        settings = LoggingSettings(level="debug", format="json")  # type: ignore[arg-type]
        assert settings.level is LogLevel.DEBUG
        assert settings.format is LogFormat.JSON

    def test_rejects_an_unknown_level_with_the_valid_options(self):
        with pytest.raises(InvalidConfigurationError, match="DEBUG"):
            LoggingSettings(level="loud")  # type: ignore[arg-type]


class TestAnalysisSettings:
    def test_excludes_cover_the_usual_noise_directories(self):
        excludes = AnalysisSettings().exclude
        for name in (".git", "__pycache__", ".venv", "node_modules", "build", "dist"):
            assert name in excludes

    def test_does_not_follow_symlinks_by_default(self):
        assert AnalysisSettings().follow_symlinks is False

    def test_coerces_the_blocking_severity(self):
        assert AnalysisSettings(blocking_severity="critical").blocking_severity is Severity.CRITICAL  # type: ignore[arg-type]

    def test_rejects_an_unknown_severity(self):
        with pytest.raises(InvalidConfigurationError):
            AnalysisSettings(blocking_severity="apocalyptic")  # type: ignore[arg-type]

    def test_effective_workers_is_bounded(self):
        assert 2 <= AnalysisSettings().effective_workers <= 8

    def test_effective_workers_honours_an_explicit_value(self):
        assert AnalysisSettings(workers=3).effective_workers == 3

    def test_rejects_a_zero_worker_count(self):
        with pytest.raises(InvalidConfigurationError):
            AnalysisSettings(workers=0)


class TestConfig:
    def test_resolves_the_project_root_to_an_absolute_path(self, tmp_path):
        assert Config(project_root=tmp_path).project_root.is_absolute()

    def test_confirm_writes_defaults_to_true(self):
        # The safety default: never modify a workspace unless asked.
        assert Config().confirm_writes is True

    def test_rejects_a_tiny_context_budget(self):
        with pytest.raises(InvalidConfigurationError, match="256"):
            Config(max_context_tokens=10)

    def test_rejects_a_blank_default_provider(self):
        with pytest.raises(InvalidConfigurationError):
            Config(default_provider="   ")

    def test_provider_settings_synthesises_defaults_when_unconfigured(self):
        settings = Config().provider_settings("openai")
        assert settings.name == "openai"
        assert settings.timeout == 60.0

    def test_provider_settings_is_case_insensitive(self):
        config = Config(providers={"openai": ProviderSettings(name="openai", model="gpt-4o")})
        assert config.provider_settings("OpenAI").model == "gpt-4o"

    def test_with_overrides_returns_a_new_instance(self):
        original = Config()
        updated = original.with_overrides(offline=True)
        assert updated.offline is True
        assert original.offline is False

    def test_with_overrides_ignores_none(self):
        assert Config(offline=True).with_overrides(offline=None).offline is True

    def test_with_overrides_rejects_an_unknown_field(self):
        with pytest.raises(InvalidConfigurationError, match="not a known"):
            Config().with_overrides(nonexistent=1)

    def test_to_dict_is_json_safe(self):
        import json

        payload = Config().to_dict()
        assert json.loads(json.dumps(payload, default=str))["logging"]["level"] == "WARNING"

    def test_to_dict_contains_no_credential_fields(self):
        # Credentials are resolved separately, so this output is safe to print.
        flat = str(Config().to_dict()).lower()
        for term in ("api_key", "secret", "password", "credential"):
            assert term not in flat
        # "token" legitimately appears in max_context_tokens, so assert on the
        # thing that actually matters: no credential-shaped value is present.
        assert "sk-" not in flat

    def test_default_factory_uses_the_detected_root(self, project):
        assert Config.default(project_root=project).project_root == project.resolve()


class TestPaths:
    def test_user_dir_honours_the_env_override(self, isolate_environment):
        assert user_dir() == isolate_environment / "config"

    def test_cache_dir_honours_the_env_override(self, isolate_environment):
        assert cache_dir() == isolate_environment / "cache"

    def test_credentials_file_honours_the_env_override(self, isolate_environment):
        assert credentials_file() == isolate_environment / "config" / "credentials.toml"

    def test_user_config_file_sits_inside_the_user_dir(self):
        assert user_config_file().parent == user_dir()

    def test_find_project_root_detects_a_pyproject_marker(self, project):
        nested = project / "src" / "sample"
        assert find_project_root(nested) == project.resolve()

    def test_find_project_root_accepts_a_file_path(self, project):
        assert find_project_root(project / "src" / "sample" / "core.py") == project.resolve()

    def test_find_project_root_falls_back_to_the_start_directory(self, tmp_path):
        bare = tmp_path / "bare"
        bare.mkdir()
        assert find_project_root(bare) == bare.resolve()

    def test_find_project_config_prefers_a_dedicated_file(self, project):
        (project / "vibewithai.toml").write_text('default_provider = "openai"\n', encoding="utf-8")
        assert find_project_config(project).name == "vibewithai.toml"

    def test_find_project_config_ignores_pyproject_without_our_table(self, project):
        # A bare pyproject.toml must not shadow "no configuration".
        assert find_project_config(project) is None

    def test_find_project_config_accepts_pyproject_with_our_table(self, project):
        (project / "pyproject.toml").write_text(
            '[project]\nname = "s"\n\n[tool.vibewithai]\noffline = true\n', encoding="utf-8"
        )
        assert find_project_config(project).name == "pyproject.toml"


class TestLoadConfig:
    def test_returns_defaults_with_no_sources(self, project):
        config = load_config(project_root=project, env={}, use_user_config=False)
        assert config.offline is False
        assert config.source_files == ()

    def test_reads_a_project_toml_file(self, project):
        (project / "vibewithai.toml").write_text(
            'default_provider = "openai"\noffline = true\n\n'
            '[providers.openai]\nmodel = "gpt-4o-mini"\ntimeout = 30.0\n',
            encoding="utf-8",
        )
        config = load_config(project_root=project, env={}, use_user_config=False)
        assert config.default_provider == "openai"
        assert config.offline is True
        assert config.provider_settings("openai").model == "gpt-4o-mini"
        assert config.provider_settings("openai").timeout == 30.0

    def test_reads_the_pyproject_tool_table(self, project):
        (project / "pyproject.toml").write_text(
            '[project]\nname = "s"\n\n[tool.vibewithai]\nmax_context_tokens = 5000\n',
            encoding="utf-8",
        )
        config = load_config(project_root=project, env={}, use_user_config=False)
        assert config.max_context_tokens == 5000

    def test_environment_overrides_the_project_file(self, project):
        (project / "vibewithai.toml").write_text('default_provider = "openai"\n', encoding="utf-8")
        config = load_config(
            project_root=project,
            env={"VIBEWITHAI_PROVIDER": "anthropic"},
            use_user_config=False,
        )
        assert config.default_provider == "anthropic"

    def test_explicit_overrides_beat_the_environment(self, project):
        config = load_config(
            project_root=project,
            env={"VIBEWITHAI_OFFLINE": "true"},
            use_user_config=False,
            offline=False,
        )
        assert config.offline is False

    def test_user_config_is_the_weakest_file_layer(self, project, isolate_environment):
        (isolate_environment / "config" / "config.toml").write_text(
            "max_context_tokens = 1000\n", encoding="utf-8"
        )
        (project / "vibewithai.toml").write_text("max_context_tokens = 2000\n", encoding="utf-8")
        config = load_config(project_root=project, env={})
        assert config.max_context_tokens == 2000

    def test_user_config_applies_when_the_project_is_silent(self, project, isolate_environment):
        (isolate_environment / "config" / "config.toml").write_text(
            "max_context_tokens = 1000\n", encoding="utf-8"
        )
        config = load_config(project_root=project, env={})
        assert config.max_context_tokens == 1000

    def test_user_config_can_be_disabled(self, project, isolate_environment):
        (isolate_environment / "config" / "config.toml").write_text(
            "max_context_tokens = 1000\n", encoding="utf-8"
        )
        config = load_config(project_root=project, env={}, use_user_config=False)
        assert config.max_context_tokens == 12_000

    def test_records_contributing_source_files(self, project):
        (project / "vibewithai.toml").write_text("offline = true\n", encoding="utf-8")
        config = load_config(project_root=project, env={}, use_user_config=False)
        assert [p.name for p in config.source_files] == ["vibewithai.toml"]

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("true", True),
            ("1", True),
            ("yes", True),
            ("false", False),
            ("0", False),
            ("off", False),
        ],
    )
    def test_boolean_env_values_are_coerced(self, project, raw, expected):
        config = load_config(
            project_root=project, env={"VIBEWITHAI_OFFLINE": raw}, use_user_config=False
        )
        assert config.offline is expected

    def test_rejects_an_unparseable_boolean(self, project):
        with pytest.raises(InvalidConfigurationError, match="boolean"):
            load_config(
                project_root=project, env={"VIBEWITHAI_OFFLINE": "maybe"}, use_user_config=False
            )

    def test_rejects_a_non_numeric_integer(self, project):
        with pytest.raises(InvalidConfigurationError, match="integer"):
            load_config(
                project_root=project, env={"VIBEWITHAI_MAX_FILES": "lots"}, use_user_config=False
            )

    def test_comma_separated_lists_are_split(self, project):
        config = load_config(
            project_root=project,
            env={"VIBEWITHAI_ANALYZERS": "ast, ruff , bandit"},
            use_user_config=False,
        )
        assert config.analysis.analyzers == ("ast", "ruff", "bandit")

    def test_unknown_env_vars_are_ignored(self, project):
        # The VIBEWITHAI_ namespace also carries credentials and path overrides.
        config = load_config(
            project_root=project,
            env={"VIBEWITHAI_TOTALLY_UNKNOWN": "x", "VIBEWITHAI_OPENAI_API_KEY": "sk-secret-value"},
            use_user_config=False,
        )
        assert "sk-secret-value" not in str(config.to_dict())

    def test_a_top_level_model_reaches_the_default_provider(self, project):
        config = load_config(
            project_root=project,
            env={"VIBEWITHAI_PROVIDER": "openai", "VIBEWITHAI_MODEL": "gpt-4o"},
            use_user_config=False,
        )
        assert config.provider_settings("openai").model == "gpt-4o"

    def test_provider_specific_settings_beat_top_level_defaults(self, project):
        (project / "vibewithai.toml").write_text(
            "timeout = 10.0\n\n[providers.openai]\ntimeout = 99.0\n", encoding="utf-8"
        )
        config = load_config(project_root=project, env={}, use_user_config=False)
        assert config.provider_settings("openai").timeout == 99.0

    def test_unknown_provider_options_land_in_extra(self, project):
        (project / "vibewithai.toml").write_text(
            '[providers.azure]\napi_version = "2024-10-21"\n', encoding="utf-8"
        )
        config = load_config(project_root=project, env={}, use_user_config=False)
        assert config.provider_settings("azure").extra["api_version"] == "2024-10-21"

    def test_malformed_toml_raises_an_actionable_error(self, project):
        (project / "vibewithai.toml").write_text("this is [not toml", encoding="utf-8")
        with pytest.raises(ConfigurationError, match="invalid TOML"):
            load_config(project_root=project, env={}, use_user_config=False)

    def test_a_non_table_providers_key_is_rejected(self, project):
        (project / "vibewithai.toml").write_text('providers = "openai"\n', encoding="utf-8")
        with pytest.raises(InvalidConfigurationError, match="table"):
            load_config(project_root=project, env={}, use_user_config=False)

    def test_an_explicit_config_file_bypasses_discovery(self, project, tmp_path):
        external = tmp_path / "external.toml"
        external.write_text("offline = true\n", encoding="utf-8")
        config = load_config(
            project_root=project, config_file=external, env={}, use_user_config=False
        )
        assert config.offline is True

    def test_a_missing_explicit_file_is_not_an_error(self, project, tmp_path):
        config = load_config(
            project_root=project, config_file=tmp_path / "nope.toml", env={}, use_user_config=False
        )
        assert config.offline is False


class TestSession:
    def test_lazily_loads_on_first_access(self, project):
        reset_active_config()
        assert isinstance(get_active_config(project_root=project), Config)

    def test_returns_the_same_instance_on_repeat_access(self, project):
        reset_active_config()
        first = get_active_config(project_root=project)
        assert get_active_config() is first

    def test_set_active_config_installs_the_instance(self, project):
        config = Config.default(project_root=project).with_overrides(offline=True)
        assert set_active_config(config) is config
        assert get_active_config().offline is True

    def test_set_active_config_rejects_a_wrong_type(self):
        with pytest.raises(TypeError, match="Config"):
            set_active_config({"offline": True})  # type: ignore[arg-type]

    def test_update_active_config_applies_changes(self, project):
        set_active_config(Config.default(project_root=project))
        assert update_active_config(offline=True).offline is True

    def test_using_config_restores_the_previous_configuration(self, project):
        original = set_active_config(Config.default(project_root=project))
        with using_config(original.with_overrides(offline=True)) as temporary:
            assert temporary.offline is True
            assert get_active_config().offline is True
        assert get_active_config() is original

    def test_using_config_restores_even_when_the_block_raises(self, project):
        original = set_active_config(Config.default(project_root=project))
        with pytest.raises(RuntimeError), using_config(original.with_overrides(offline=True)):
            raise RuntimeError("boom")
        assert get_active_config() is original
