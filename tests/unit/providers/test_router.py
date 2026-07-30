"""Tests for provider routing: circuit breaking and selection policy.

The behaviour that matters most is recovery. An earlier version treated a
rate-limited provider as dead for the whole process, so a long-running session
never got its preferred provider back. A breaker that opens but never closes is
worse than none, because it silently degrades the session over time.
"""

from __future__ import annotations

import time

import httpx
import pytest
import respx

from vibewithai.auth import AuthManager, reset_auth_manager
from vibewithai.config import Config
from vibewithai.exceptions import InvalidConfigurationError, ProviderError, RateLimitError
from vibewithai.providers import close_all_clients
from vibewithai.providers.router import (
    CircuitBreaker,
    CircuitState,
    ProviderPolicy,
    ProviderRouter,
)

OPENAI_KEY = "sk-proj-routertestkey123"  # pragma: allowlist secret
ANTHROPIC_KEY = "sk-ant-api03-routertest12"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean():
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


class TestCircuitBreaker:
    def test_starts_closed(self):
        breaker = CircuitBreaker("openai")
        assert breaker.state is CircuitState.CLOSED
        assert breaker.available

    def test_stays_closed_below_the_threshold(self):
        breaker = CircuitBreaker("openai", failure_threshold=3)
        breaker.record_failure("timeout")
        breaker.record_failure("timeout")
        assert breaker.state is CircuitState.CLOSED

    def test_opens_at_the_threshold(self):
        breaker = CircuitBreaker("openai", failure_threshold=2)
        breaker.record_failure()
        assert breaker.record_failure() is True
        assert breaker.state is CircuitState.OPEN
        assert not breaker.available

    def test_becomes_half_open_after_the_cooldown(self):
        breaker = CircuitBreaker("openai", failure_threshold=1, cooldown=0.05)
        breaker.record_failure()
        assert breaker.state is CircuitState.OPEN
        time.sleep(0.06)
        assert breaker.state is CircuitState.HALF_OPEN
        assert breaker.available, "a probe must be allowed through"

    def test_a_successful_probe_closes_the_circuit(self):
        breaker = CircuitBreaker("openai", failure_threshold=1, cooldown=0.05)
        breaker.record_failure()
        time.sleep(0.06)
        breaker.record_success()
        assert breaker.state is CircuitState.CLOSED
        assert breaker.failures == 0

    def test_a_failed_probe_reopens_immediately(self):
        # The probe *was* the test. Waiting for the threshold again would mean
        # hammering a provider that has already told us it is down.
        breaker = CircuitBreaker("openai", failure_threshold=3, cooldown=0.05)
        for _ in range(3):
            breaker.record_failure()
        time.sleep(0.06)
        assert breaker.state is CircuitState.HALF_OPEN
        assert breaker.record_failure("still down") is True
        assert breaker.state is CircuitState.OPEN

    def test_success_resets_the_failure_count(self):
        breaker = CircuitBreaker("openai", failure_threshold=3)
        breaker.record_failure()
        breaker.record_failure()
        breaker.record_success()
        assert breaker.failures == 0
        breaker.record_failure()
        assert breaker.state is CircuitState.CLOSED

    def test_tracks_latency_for_the_fastest_policy(self):
        breaker = CircuitBreaker("openai")
        assert breaker.mean_latency is None
        breaker.record_success(0.2)
        breaker.record_success(0.4)
        assert breaker.mean_latency == pytest.approx(0.3)

    def test_reports_time_until_the_next_probe(self):
        breaker = CircuitBreaker("openai", failure_threshold=1, cooldown=10.0)
        assert breaker.retry_in == 0.0
        breaker.record_failure()
        assert 0 < breaker.retry_in <= 10.0

    def test_reset_returns_it_to_health(self):
        breaker = CircuitBreaker("openai", failure_threshold=1)
        breaker.record_failure("boom")
        breaker.reset()
        assert breaker.state is CircuitState.CLOSED
        assert breaker.last_error is None

    def test_snapshot_is_json_serialisable(self):
        import json

        breaker = CircuitBreaker("openai")
        breaker.record_success(0.1)
        assert json.loads(json.dumps(breaker.to_dict()))["state"] == "closed"


class TestPolicies:
    @pytest.fixture
    def candidates(self) -> list[str]:
        return ["openai", "anthropic", "ollama", "groq"]

    def test_auto_follows_the_catalogue_priority(self, candidates):
        router = ProviderRouter(policy=ProviderPolicy.AUTO)
        assert router.order(candidates)[0] == "anthropic"

    def test_cheapest_puts_the_free_local_provider_first(self, candidates):
        router = ProviderRouter(policy=ProviderPolicy.CHEAPEST)
        assert router.order(candidates)[0] == "ollama"

    def test_cheapest_ranks_by_price_not_by_priority(self, candidates):
        order = ProviderRouter(policy=ProviderPolicy.CHEAPEST).order(candidates)
        # Anthropic is the highest-priority provider and the most expensive, so
        # it must sort last under this policy.
        assert order.index("openai") < order.index("anthropic")

    def test_local_only_puts_local_providers_first(self, candidates):
        router = ProviderRouter(policy=ProviderPolicy.LOCAL_ONLY)
        assert router.order(candidates)[0] == "ollama"

    def test_fastest_prefers_the_lowest_measured_latency(self, candidates):
        router = ProviderRouter(policy=ProviderPolicy.FASTEST)
        router.record_success("groq", 0.05)
        router.record_success("openai", 2.0)
        order = router.order(candidates)
        assert order.index("groq") < order.index("openai")

    def test_unmeasured_providers_are_not_ranked_last(self, candidates):
        # A fresh process has no measurements; it must still pick sensibly
        # rather than treating everything as infinitely slow.
        router = ProviderRouter(policy=ProviderPolicy.FASTEST)
        router.record_success("openai", 5.0)
        order = router.order(candidates)
        assert order.index("anthropic") < order.index("openai")

    def test_an_unpriced_model_sorts_last_under_cheapest(self):
        # An unknown price is not a low one. Guessing would send bulk work to
        # whichever provider we happen to lack data for.
        router = ProviderRouter(policy=ProviderPolicy.CHEAPEST)
        assert router.order(["openai", "unknown-provider"])[-1] == "unknown-provider"

    def test_ordering_is_deterministic(self, candidates):
        router = ProviderRouter(policy=ProviderPolicy.AUTO)
        assert router.order(candidates) == router.order(candidates)


class TestRouterHealth:
    def test_unhealthy_providers_move_to_the_back(self):
        router = ProviderRouter(failure_threshold=1)
        router.record_failure("anthropic", "outage")
        assert router.order(["anthropic", "openai"])[0] == "openai"

    def test_unhealthy_providers_are_kept_as_a_last_resort(self):
        # Removing them entirely would turn a partial outage into a hard failure.
        router = ProviderRouter(failure_threshold=1)
        router.record_failure("anthropic", "outage")
        assert set(router.order(["anthropic", "openai"])) == {"anthropic", "openai"}

    def test_all_providers_down_still_returns_candidates(self):
        router = ProviderRouter(failure_threshold=1)
        for name in ("openai", "anthropic"):
            router.record_failure(name, "outage")
        assert router.available(["openai", "anthropic"]) == ["openai", "anthropic"]

    def test_status_reports_every_tracked_provider(self):
        router = ProviderRouter()
        router.record_success("openai", 0.1)
        router.record_failure("anthropic", "timeout")
        names = {entry["provider"] for entry in router.status()}
        assert names == {"openai", "anthropic"}

    def test_reset_clears_one_provider(self):
        router = ProviderRouter(failure_threshold=1)
        router.record_failure("openai")
        router.reset("openai")
        assert router.breaker("openai").available

    def test_reset_clears_all_providers(self):
        router = ProviderRouter(failure_threshold=1)
        router.record_failure("openai")
        router.record_failure("anthropic")
        router.reset()
        assert all(router.breaker(n).available for n in ("openai", "anthropic"))


class TestConfiguration:
    def test_the_policy_is_configurable(self, project):
        from dataclasses import replace

        config = Config.default(project_root=project)
        config = config.with_overrides(auth=replace(config.auth, policy="cheapest"))
        assert config.auth.provider_policy is ProviderPolicy.CHEAPEST

    def test_an_unknown_policy_is_rejected_with_the_valid_options(self, project):
        from dataclasses import replace

        config = Config.default(project_root=project)
        with pytest.raises(InvalidConfigurationError, match="cheapest"):
            replace(config.auth, policy="telepathy")

    def test_thresholds_are_validated(self, project):
        from dataclasses import replace

        config = Config.default(project_root=project)
        with pytest.raises(InvalidConfigurationError):
            replace(config.auth, failure_threshold=0)
        with pytest.raises(InvalidConfigurationError):
            replace(config.auth, cooldown=0)

    def test_the_manager_builds_its_router_from_configuration(self, project):
        from dataclasses import replace

        config = Config.default(project_root=project)
        config = config.with_overrides(
            auth=replace(config.auth, policy="local_only", failure_threshold=7)
        )
        manager = AuthManager(config)
        assert manager.router.policy is ProviderPolicy.LOCAL_ONLY
        assert manager.router.breaker("openai").failure_threshold == 7


class TestIntegrationWithFallback:
    @pytest.fixture
    def connected(self, project) -> AuthManager:
        from dataclasses import replace

        config = Config.default(project_root=project)
        config = config.with_overrides(auth=replace(config.auth, failure_threshold=1))
        manager = AuthManager(config)
        with respx.mock:
            respx.get("https://api.openai.com/v1/models").mock(
                return_value=httpx.Response(200, json={"data": []})
            )
            respx.get("https://api.anthropic.com/v1/models").mock(
                return_value=httpx.Response(200, json={"data": []})
            )
            manager.login(OPENAI_KEY, ANTHROPIC_KEY)
        return manager

    def test_a_failing_provider_is_skipped_on_the_next_call(self, connected):
        def fail_openai(provider):
            if provider.name == "openai":
                raise RateLimitError("openai")
            return provider.name

        assert connected.execute(fail_openai) == "anthropic"
        # openai's circuit is now open, so the next call starts elsewhere.
        assert connected.execute(lambda p: p.name) == "anthropic"

    def test_a_rate_limited_provider_recovers_after_the_cooldown(self, project):
        # The behaviour an earlier version got wrong: rate limits expire.
        from dataclasses import replace

        config = Config.default(project_root=project)
        config = config.with_overrides(
            auth=replace(config.auth, failure_threshold=1, cooldown=0.05)
        )
        manager = AuthManager(config)
        with respx.mock:
            respx.get("https://api.openai.com/v1/models").mock(
                return_value=httpx.Response(200, json={"data": []})
            )
            manager.login(OPENAI_KEY)

        manager.router.record_failure("openai", "rate_limit")
        assert not manager.router.breaker("openai").available

        time.sleep(0.06)
        assert manager.router.breaker("openai").available, "never recovered"

    def test_a_credential_error_still_does_not_trigger_fallback(self, connected):
        from vibewithai.exceptions import InvalidCredentialsError

        tried: list[str] = []

        def bad_key(provider):
            tried.append(provider.name)
            raise InvalidCredentialsError(provider.name)

        with pytest.raises(InvalidCredentialsError):
            connected.execute(bad_key)
        assert len(tried) == 1, "a bad credential must surface, not be routed around"

    def test_a_server_error_counts_towards_the_breaker(self, connected):
        def server_error(provider):
            if provider.name == "openai":
                raise ProviderError("down", provider="openai", context={"status_code": 503})
            return provider.name

        connected.execute(server_error)
        assert connected.router.breaker("openai").failures >= 1

    def test_status_exposes_provider_health(self, connected):
        status = connected.status()
        assert status["policy"] == "auto"
        assert isinstance(status["providers"], list)

    def test_status_never_contains_a_credential(self, connected):
        assert OPENAI_KEY not in str(connected.status())

    def test_logout_resets_provider_health(self, connected):
        connected.router.record_failure("openai", "boom")
        connected.logout()
        assert connected.router.breaker("openai").available
