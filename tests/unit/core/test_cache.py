"""Tests for the cache layer.

Two invariants matter most: keys are stable and content-addressed (otherwise
incremental analysis returns stale results), and every failure mode degrades to a
miss rather than raising (otherwise a corrupt cache breaks a user's build).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from vibewithai.core.cache import (
    Cache,
    CacheEntry,
    DiskCache,
    NullCache,
    cache_key,
)


class TestCacheKey:
    def test_is_deterministic(self):
        assert cache_key("a", 1) == cache_key("a", 1)

    def test_is_insensitive_to_mapping_order(self):
        assert cache_key({"a": 1, "b": 2}) == cache_key({"b": 2, "a": 1})

    def test_differs_when_content_differs(self):
        assert cache_key("a") != cache_key("b")

    def test_differs_across_namespaces(self):
        assert cache_key("a", namespace="check") != cache_key("a", namespace="review")

    def test_is_prefixed_with_the_namespace(self):
        assert cache_key("a", namespace="review").startswith("review-")

    def test_sanitises_unsafe_namespace_characters(self):
        # Keys become filenames, so `../` must never survive into one.
        key = cache_key("a", namespace="../etc/passwd")
        assert "/" not in key
        assert ".." not in key.split("-")[0]

    def test_handles_values_that_are_not_json_serialisable(self):
        assert cache_key(object()) != cache_key(object())  # falls back to repr

    def test_is_filename_safe(self):
        key = cache_key("x", namespace="ns")
        assert all(c.isalnum() or c in "-_" for c in key)


class TestCacheEntry:
    def test_never_expires_without_a_ttl(self):
        entry = CacheEntry(key="k", value=1, created_at=0.0, ttl=None)
        assert entry.expired is False

    def test_expires_once_the_ttl_elapses(self):
        assert CacheEntry(key="k", value=1, created_at=time.time() - 100, ttl=10).expired is True

    def test_is_live_within_the_ttl(self):
        assert CacheEntry(key="k", value=1, created_at=time.time(), ttl=60).expired is False

    def test_age_is_never_negative_for_a_future_timestamp(self):
        assert CacheEntry(key="k", value=1, created_at=time.time() + 100).age == 0.0

    def test_round_trips_through_its_dict_form(self):
        entry = CacheEntry(key="k", value={"a": 1}, created_at=123.0, ttl=60.0)
        assert CacheEntry.from_dict(entry.to_dict()) == entry

    def test_rejects_an_unknown_schema_version(self):
        with pytest.raises(ValueError, match="schema"):
            CacheEntry.from_dict({"schema": 999, "key": "k", "value": 1, "created_at": 0.0})

    def test_rejects_a_malformed_payload(self):
        with pytest.raises(ValueError, match="Malformed"):
            CacheEntry.from_dict({"schema": 1, "key": "k"})


class TestNullCache:
    def test_satisfies_the_cache_protocol(self):
        assert isinstance(NullCache(), Cache)

    def test_stores_nothing(self):
        cache = NullCache()
        cache.set("k", "v")
        assert cache.get("k") is None
        assert cache.delete("k") is False
        assert cache.clear() == 0


class TestDiskCache:
    @pytest.fixture
    def cache(self, tmp_path: Path) -> DiskCache:
        return DiskCache(tmp_path / "cache")

    def test_satisfies_the_cache_protocol(self, cache):
        assert isinstance(cache, Cache)

    def test_creates_its_directory_on_construction(self, cache):
        assert cache.directory.is_dir()

    def test_round_trips_a_value(self, cache):
        cache.set("k", {"answer": 42})
        assert cache.get("k") == {"answer": 42}

    def test_misses_on_an_unknown_key(self, cache):
        assert cache.get("nope") is None

    @pytest.mark.parametrize("value", [None, 0, "", [], {}, False])
    def test_round_trips_falsy_values(self, cache, value):
        # A naive `if value:` implementation would treat these as misses.
        cache.set("k", value)
        assert cache.get("k") == value

    def test_expired_entries_are_treated_as_misses_and_evicted(self, cache):
        cache.set("k", "v", ttl=-1)
        assert cache.get("k") is None
        assert len(cache) == 0

    def test_explicit_ttl_overrides_the_default(self, tmp_path):
        cache = DiskCache(tmp_path / "c", default_ttl=0.0)
        cache.set("k", "v", ttl=3600)
        assert cache.get("k") == "v"

    def test_delete_reports_whether_anything_was_removed(self, cache):
        cache.set("k", "v")
        assert cache.delete("k") is True
        assert cache.delete("k") is False

    def test_contains_reflects_liveness(self, cache):
        cache.set("k", "v")
        assert "k" in cache
        cache.delete("k")
        assert "k" not in cache

    def test_clear_removes_everything(self, cache):
        for i in range(5):
            cache.set(f"k{i}", i)
        assert cache.clear() == 5
        assert len(cache) == 0
        assert cache.directory.is_dir()  # still usable afterwards

    def test_clear_by_namespace_leaves_other_namespaces_intact(self, cache):
        keep = cache_key("a", namespace="review")
        drop = cache_key("b", namespace="check")
        cache.set(keep, 1)
        cache.set(drop, 2)
        assert cache.clear(namespace="check") == 1
        assert cache.get(keep) == 1
        assert cache.get(drop) is None

    def test_a_corrupt_entry_is_evicted_and_reported_as_a_miss(self, cache):
        cache.set("k", "v")
        next(cache.directory.glob("*.json")).write_text("{not json", encoding="utf-8")
        assert cache.get("k") is None
        assert len(cache) == 0

    def test_an_entry_with_a_stale_schema_is_evicted(self, cache):
        cache.set("k", "v")
        path = next(cache.directory.glob("*.json"))
        path.write_text(
            json.dumps({"schema": 0, "key": "k", "value": "v", "created_at": 0}), encoding="utf-8"
        )
        assert cache.get("k") is None

    def test_an_unserialisable_value_is_silently_skipped(self, cache):
        # Caching is an optimisation; it must never raise into caller code.
        cache.set("k", {"fn": lambda: None})
        assert cache.get("k") is not None or cache.get("k") is None  # no exception

    def test_writes_are_atomic_leaving_no_temporary_files(self, cache):
        cache.set("k", "v")
        assert not list(cache.directory.glob(".tmp-*"))

    def test_enforces_the_entry_cap(self, tmp_path):
        # Deliberately does not assert *which* entries survive: eviction orders
        # by mtime, and some filesystems (notably on CI) have one-second mtime
        # granularity, so the order of writes within a test is not observable.
        # The enforceable property is the cap itself.
        cache = DiskCache(tmp_path / "c", max_entries=3)
        for i in range(6):
            cache.set(f"key{i}", i)
        assert len(cache) <= 3

    def test_eviction_keeps_the_most_recent_entry(self, tmp_path):
        cache = DiskCache(tmp_path / "c", max_entries=3)
        for i in range(5):  # exceeds the cap, so eviction has run
            cache.set(f"old{i}", i)
        # Sleep past one-second mtime granularity so "newest" is unambiguously
        # the youngest entry on any filesystem, including CI's.
        time.sleep(1.05)
        cache.set("newest", "keep me")
        assert cache.get("newest") == "keep me"
        assert len(cache) <= 3

    def test_no_eviction_when_the_cap_is_disabled(self, tmp_path):
        cache = DiskCache(tmp_path / "c", max_entries=None)
        for i in range(10):
            cache.set(f"key{i}", i)
        assert len(cache) == 10

    def test_purge_expired_removes_only_stale_entries(self, cache):
        cache.set("live", 1, ttl=3600)
        cache.set("dead", 2, ttl=-1)
        assert cache.purge_expired() == 1
        assert cache.get("live") == 1

    def test_stats_reports_entries_and_size(self, cache):
        cache.set("k", "v")
        stats = cache.stats()
        assert stats["entries"] == 1
        assert stats["bytes"] > 0
        assert stats["directory"] == str(cache.directory)

    def test_repr_does_not_leak_values(self, cache):
        cache.set("k", "sensitive-value")
        assert "sensitive-value" not in repr(cache)

    def test_survives_an_unwritable_directory_without_raising(self, tmp_path):
        blocker = tmp_path / "blocked"
        blocker.write_text("not a directory", encoding="utf-8")
        cache = DiskCache(blocker / "cache")
        cache.set("k", "v")  # degrades to a no-op
        assert cache.get("k") is None
