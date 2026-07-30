"""Tests for universal login, verification and runtime fallback.

The behaviours locked down here are the product promises: keys are matched to
providers without the user naming one, a rejected key moves on rather than
failing the whole login, and a rate-limited provider is replaced transparently
mid-run — but a bad credential never is, because that would hide a real
misconfiguration.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from vibewithai.auth import AuthManager, AuthResult, ProviderStatus, reset_auth_manager
from vibewithai.config import Config, CredentialStore
from vibewithai.exceptions import (
    InvalidCredentialsError,
    MissingCredentialsError,
    ProviderError,
    RateLimitError,
    ValidationError,
)
from vibewithai.providers import close_all_clients, reset_registry

OPENAI_KEY = "sk-proj-openaikeyvalue12"  # pragma: allowlist secret
ANTHROPIC_KEY = "sk-ant-api03-claudekey12"  # pragma: allowlist secret
GEMINI_KEY = "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ0123"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean():
    """Reset global auth and provider state between tests."""
    reset_auth_manager()
    yield
    reset_auth_manager()
    reset_registry()
    close_all_clients()


@pytest.fixture
def manager(project) -> AuthManager:
    """Return an isolated auth manager scoped to the sample project."""
    return AuthManager(Config.default(project_root=project))


def _ok(url: str) -> None:
    """Stub a successful models listing at ``url``."""
    respx.get(url).mock(return_value=httpx.Response(200, json={"data": []}))


def _reject(url: str) -> None:
    """Stub a 401 at ``url``."""
    respx.get(url).mock(return_value=httpx.Response(401, json={"error": "bad key"}))


def _reject_rest() -> None:
    """Reject every other host.

    Register this *last*: respx matches routes in registration order, so a
    catch-all added first would shadow the specific stubs. A rejected key is
    probed against other providers, so those requests must be answered too.
    """
    respx.route().mock(return_value=httpx.Response(401, json={"error": "bad key"}))


class TestProviderStatus:
    def test_to_dict_contains_no_credential(self):
        status = ProviderStatus(provider="openai", label="OpenAI", verified=True, key_hint="sk-p…")
        assert "sk-proj" not in str(status.to_dict())
        assert status.to_dict()["key_hint"] == "sk-p…"


class TestAuthResult:
    def test_is_falsy_when_nothing_connected(self):
        assert not AuthResult()

    def test_is_truthy_when_a_provider_is_active(self):
        assert AuthResult(active="openai", model="gpt-4o-mini")

    def test_str_describes_the_connection(self):
        result = AuthResult(active="openai", model="gpt-4o-mini", verified=["openai", "gemini"])
        assert "openai" in str(result)
        assert "1 fallback" in str(result)

    def test_str_reports_a_failure_plainly(self):
        assert "not connected" in str(AuthResult())


class TestLoginDetection:
    @respx.mock
    def test_matches_a_key_to_its_provider_without_being_told(self, manager):
        _ok("https://api.openai.com/v1/models")
        result = manager.login(OPENAI_KEY)
        assert result.active == "openai"
        assert result.ok

    @respx.mock
    def test_accepts_keys_for_several_providers_in_any_order(self, manager):
        _ok("https://api.openai.com/v1/models")
        _ok("https://api.anthropic.com/v1/models")
        _ok("https://generativelanguage.googleapis.com/v1beta/models")

        result = manager.login(GEMINI_KEY, ANTHROPIC_KEY, OPENAI_KEY)
        assert set(result.verified) == {"gemini", "anthropic", "openai"}
        # The first key supplied wins; the rest become fallbacks.
        assert result.active == "gemini"

    @respx.mock
    def test_a_rejected_key_does_not_abort_the_others(self, manager):
        _reject("https://api.openai.com/v1/models")
        _ok("https://api.anthropic.com/v1/models")
        _reject_rest()

        result = manager.login(OPENAI_KEY, ANTHROPIC_KEY)
        assert "anthropic" in result.verified
        # The rejection is recorded, so the user can see what was tried.
        rejected = [s for s in result.attempted if not s.verified]
        assert any(s.provider == "openai" for s in rejected)

    @respx.mock
    def test_records_why_each_attempt_failed(self, manager):
        _reject("https://api.openai.com/v1/models")
        _reject_rest()
        result = manager.login(OPENAI_KEY)
        assert not result.ok
        assert result.attempted[0].error == "credential rejected"

    @respx.mock
    def test_a_prefixless_key_is_matched_by_length(self, manager):
        # Mistral keys are 32 alphanumeric characters with no prefix, which is
        # still enough of a signal to rank it first.
        _ok("https://api.mistral.ai/v1/models")
        _reject_rest()
        result = manager.login("abcdefghijklmnopqrstuvwxyz012345")
        assert result.active == "mistral"

    @respx.mock
    def test_probes_when_the_key_shape_matches_nothing(self, manager):
        # A key resembling no known vendor format must still work: candidates
        # are tried by priority until one accepts it.
        _ok("https://api.x.ai/v1/models")
        _reject_rest()
        result = manager.login("weird~key~format~that~matches~nothing")
        assert result.active == "xai"
        assert result.attempted[-1].detected_from == "probe"

    @respx.mock
    def test_probing_is_bounded_by_max_fallbacks(self, manager):
        # Probing all 18 providers with a bad key would mean 18 network
        # round-trips per key. The window is capped at max_fallbacks + 1.
        _reject_rest()
        result = manager.login("weird~key~format~that~matches~nothing")
        assert not result.ok
        cloud = [s for s in result.attempted if s.detected_from != "local"]
        assert len(cloud) <= manager.config.auth.max_fallbacks + 1

    def test_malformed_keys_are_skipped_rather_than_raised(self, manager):
        result = manager.login("", "   ", "$NOT_EXPANDED")
        assert not result.ok

    @respx.mock
    def test_a_forced_provider_bypasses_detection(self, manager):
        route = respx.get("https://api.deepseek.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        result = manager.login(OPENAI_KEY, provider="deepseek")
        assert result.active == "deepseek"
        assert route.called

    def test_an_unknown_forced_provider_is_rejected(self, manager):
        with pytest.raises(ValidationError):
            manager.login(OPENAI_KEY, provider="not-a-provider")

    @respx.mock
    def test_verification_can_be_disabled_for_offline_use(self, project):
        from dataclasses import replace

        config = Config.default(project_root=project)
        config = config.with_overrides(auth=replace(config.auth, verify_on_login=False))
        result = AuthManager(config).login(OPENAI_KEY)
        assert result.active == "openai"
        assert respx.calls.call_count == 0


class TestKeylessLogin:
    @respx.mock
    def test_falls_back_to_a_local_ollama(self, manager):
        _ok("http://localhost:11434/v1/models")
        result = manager.login()
        assert result.active == "ollama"
        assert result.attempted[-1].detected_from == "local"

    @respx.mock
    def test_reports_failure_when_nothing_is_available(self, manager):
        respx.route().mock(side_effect=httpx.ConnectError("refused"))
        result = manager.login()
        assert not result.ok
        assert result.offline

    @respx.mock
    def test_uses_stored_credentials_when_no_keys_are_passed(self, manager):
        CredentialStore().set("openai", OPENAI_KEY)
        _ok("https://api.openai.com/v1/models")
        assert manager.login().active == "openai"

    @respx.mock
    def test_local_fallback_can_be_disabled(self, project):
        from dataclasses import replace

        config = Config.default(project_root=project)
        config = config.with_overrides(auth=replace(config.auth, allow_local=False))
        respx.route().mock(return_value=httpx.Response(200, json={"data": []}))
        assert not AuthManager(config).login().ok


class TestRuntimeFallback:
    @pytest.fixture
    def connected(self, manager):
        """Return a manager with two verified providers."""
        with respx.mock:
            _ok("https://api.openai.com/v1/models")
            _ok("https://api.anthropic.com/v1/models")
            manager.login(OPENAI_KEY, ANTHROPIC_KEY)
        return manager

    def test_uses_the_active_provider_when_it_works(self, connected):
        assert connected.execute(lambda p: p.name) == "openai"

    def test_switches_provider_on_a_rate_limit(self, connected):
        calls: list[str] = []

        def operation(provider):
            calls.append(provider.name)
            if provider.name == "openai":
                raise RateLimitError("openai")
            return provider.name

        assert connected.execute(operation) == "anthropic"
        assert calls == ["openai", "anthropic"]

    def test_switches_on_a_server_error(self, connected):
        def operation(provider):
            if provider.name == "openai":
                raise ProviderError("down", provider="openai", context={"status_code": 503})
            return provider.name

        assert connected.execute(operation) == "anthropic"

    def test_does_not_switch_on_a_credential_error(self, connected):
        # Switching here would hide a configuration mistake the user must fix.
        calls: list[str] = []

        def operation(provider):
            calls.append(provider.name)
            raise InvalidCredentialsError(provider.name)

        with pytest.raises(InvalidCredentialsError):
            connected.execute(operation)
        assert calls == ["openai"]

    def test_raises_the_last_error_when_every_provider_fails(self, connected):
        def operation(provider):
            raise RateLimitError(provider.name)

        with pytest.raises(RateLimitError) as info:
            connected.execute(operation)
        assert info.value.context["providers_tried"] == ["openai", "anthropic"]

    def test_a_rate_limited_provider_is_not_retried_later(self, connected):
        def once(provider):
            if provider.name == "openai":
                raise RateLimitError("openai")
            return provider.name

        connected.execute(once)
        # openai is now marked exhausted, so the next call starts at anthropic.
        assert connected.execute(lambda p: p.name) == "anthropic"

    def test_the_working_provider_becomes_active(self, connected):
        def operation(provider):
            if provider.name == "openai":
                raise RateLimitError("openai")
            return provider.name

        connected.execute(operation)
        assert connected.active == "anthropic"

    def test_fallback_can_be_disabled(self, project):
        from dataclasses import replace

        config = Config.default(project_root=project)
        config = config.with_overrides(auth=replace(config.auth, fallback=False))
        instance = AuthManager(config)
        with respx.mock:
            _ok("https://api.openai.com/v1/models")
            _ok("https://api.anthropic.com/v1/models")
            instance.login(OPENAI_KEY, ANTHROPIC_KEY)

        with pytest.raises(RateLimitError):
            instance.execute(lambda p: (_ for _ in ()).throw(RateLimitError(p.name)))

    def test_execute_without_authentication_is_actionable(self, manager):
        with pytest.raises(MissingCredentialsError) as info:
            manager.execute(lambda p: p.name)
        assert "login" in info.value.remediation


class TestManagerState:
    @respx.mock
    def test_status_never_exposes_a_credential(self, manager):
        _ok("https://api.openai.com/v1/models")
        manager.login(OPENAI_KEY)
        assert OPENAI_KEY not in str(manager.status())

    @respx.mock
    def test_logout_clears_everything(self, manager):
        _ok("https://api.openai.com/v1/models")
        manager.login(OPENAI_KEY)
        manager.logout()
        assert not manager.is_authenticated
        assert manager.verified == []

    @respx.mock
    def test_provider_lookup_by_name(self, manager):
        _ok("https://api.openai.com/v1/models")
        manager.login(OPENAI_KEY)
        assert manager.provider("openai").name == "openai"

    def test_provider_lookup_without_login_is_actionable(self, manager):
        with pytest.raises(MissingCredentialsError):
            manager.provider()


class TestLoginLogging:
    @respx.mock
    def test_no_log_record_contains_the_key(self, manager, captured_logs):
        _ok("https://api.openai.com/v1/models")
        manager.login(OPENAI_KEY)
        for record in captured_logs:
            assert OPENAI_KEY not in record.getMessage()
            assert OPENAI_KEY not in str(vars(record))

    @respx.mock
    def test_logs_the_provider_switch(self, manager, captured_logs):
        _ok("https://api.openai.com/v1/models")
        _ok("https://api.anthropic.com/v1/models")
        manager.login(OPENAI_KEY, ANTHROPIC_KEY)

        def operation(provider):
            if provider.name == "openai":
                raise RateLimitError("openai")
            return provider.name

        manager.execute(operation)
        assert any("switching provider" in r.getMessage() for r in captured_logs)


class TestSavingCredentials:
    @respx.mock
    def test_login_can_persist_a_verified_key(self):
        from vibewithai.auth import login as module_login

        _ok("https://api.openai.com/v1/models")
        module_login(OPENAI_KEY, save=True)
        stored = CredentialStore().get("openai")
        assert stored is not None
        assert stored.reveal() == OPENAI_KEY

    @respx.mock
    def test_login_does_not_persist_by_default(self):
        from vibewithai.auth import login as module_login

        _ok("https://api.openai.com/v1/models")
        module_login(OPENAI_KEY)
        assert CredentialStore()._read_file() == {}
