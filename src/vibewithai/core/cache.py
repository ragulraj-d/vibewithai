"""Caching layer used to avoid redundant analysis and provider calls.

Architecture
------------
:class:`Cache` is a :class:`~typing.Protocol`, so any object with the right shape
qualifies — no inheritance required. Two implementations ship:

* :class:`DiskCache` — content-addressed JSON files under the user cache
  directory, with TTL expiry, atomic writes and size accounting.
* :class:`NullCache` — a no-op used when caching is disabled, so callers never
  need ``if cache is not None`` branches (Null Object pattern).

Cache failures are *never* fatal. Every operation degrades to a miss and logs at
debug level, because a broken cache must not break a user's build.

Keys are derived with :func:`cache_key`, which hashes the semantic inputs of an
operation (command, model, prompt, file content digests). Because keys include
content digests, editing a file naturally invalidates only its own entries —
this is what makes incremental analysis correct.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from vibewithai.core.logging import get_logger

__all__ = ["Cache", "CacheEntry", "DiskCache", "NullCache", "cache_key"]

_log = get_logger(__name__)

#: Schema version embedded in every key. Bump to invalidate all existing entries
#: after a change to how values are computed or serialised.
CACHE_SCHEMA_VERSION: Final = 1

#: Number of hex characters retained from the key digest. 32 hex chars = 128 bits,
#: far beyond collision risk for a local cache while keeping filenames short.
_KEY_LENGTH: Final = 32


def cache_key(*parts: Any, namespace: str = "default") -> str:
    """Derive a stable, content-addressed cache key.

    Values are canonicalised as sorted-key JSON before hashing, so mappings with
    the same content produce the same key regardless of insertion order. Objects
    that are not JSON-serialisable fall back to their ``repr``.

    Args:
        *parts: Semantic inputs to the cached operation.
        namespace: Logical grouping, typically the command or analyzer name.
            Keeps unrelated operations from colliding and enables bulk eviction.

    Returns:
        A ``<namespace>-<digest>`` string safe for use as a filename.

    Example:
        >>> cache_key("prompt", {"b": 1, "a": 2}, namespace="review") == cache_key(
        ...     "prompt", {"a": 2, "b": 1}, namespace="review"
        ... )
        True
    """
    hasher = hashlib.blake2b(digest_size=32)
    hasher.update(f"v{CACHE_SCHEMA_VERSION}\x00{namespace}\x00".encode())
    for part in parts:
        try:
            encoded = json.dumps(part, sort_keys=True, default=repr, ensure_ascii=False)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            encoded = repr(part)
        hasher.update(encoded.encode("utf-8"))
        hasher.update(b"\x00")
    safe_namespace = "".join(c if c.isalnum() or c in "-_" else "_" for c in namespace)[:32]
    return f"{safe_namespace}-{hasher.hexdigest()[:_KEY_LENGTH]}"


@dataclass(frozen=True, slots=True)
class CacheEntry:
    """A stored value together with its expiry metadata.

    Args:
        key: The cache key this entry was stored under.
        value: The cached payload; must be JSON-serialisable.
        created_at: Unix timestamp of when the entry was written.
        ttl: Lifetime in seconds; ``None`` means the entry never expires.
    """

    key: str
    value: Any
    created_at: float
    ttl: float | None = None

    @property
    def age(self) -> float:
        """Seconds elapsed since the entry was written."""
        return max(0.0, time.time() - self.created_at)

    @property
    def expired(self) -> bool:
        """Whether the entry has outlived its TTL."""
        return self.ttl is not None and self.age > self.ttl

    def to_dict(self) -> dict[str, Any]:
        """Return the on-disk representation."""
        return {
            "schema": CACHE_SCHEMA_VERSION,
            "key": self.key,
            "value": self.value,
            "created_at": self.created_at,
            "ttl": self.ttl,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CacheEntry:
        """Reconstruct an entry from its on-disk representation.

        Args:
            payload: Decoded JSON object previously produced by :meth:`to_dict`.

        Returns:
            The reconstructed entry.

        Raises:
            ValueError: If required keys are absent or the schema is unknown.
        """
        if payload.get("schema") != CACHE_SCHEMA_VERSION:
            msg = f"Unsupported cache schema: {payload.get('schema')!r}"
            raise ValueError(msg)
        try:
            return cls(
                key=str(payload["key"]),
                value=payload["value"],
                created_at=float(payload["created_at"]),
                ttl=None if payload.get("ttl") is None else float(payload["ttl"]),
            )
        except (KeyError, TypeError) as exc:
            msg = f"Malformed cache entry: {exc}"
            raise ValueError(msg) from exc


@runtime_checkable
class Cache(Protocol):
    """Structural interface every cache backend satisfies."""

    def get(self, key: str) -> Any | None:
        """Return the cached value for ``key``, or ``None`` on miss or expiry."""
        ...

    def set(self, key: str, value: Any, *, ttl: float | None = None) -> None:
        """Store ``value`` under ``key`` with an optional TTL in seconds."""
        ...

    def delete(self, key: str) -> bool:
        """Remove ``key``; return whether anything was removed."""
        ...

    def clear(self, *, namespace: str | None = None) -> int:
        """Remove all entries, or only those in ``namespace``; return the count."""
        ...


class NullCache:
    """Cache backend that stores nothing.

    Used when caching is disabled, so call sites can depend on the :class:`Cache`
    interface unconditionally instead of guarding every access.
    """

    def get(self, key: str) -> Any | None:
        """Always report a miss."""
        return None

    def set(self, key: str, value: Any, *, ttl: float | None = None) -> None:
        """Discard the value."""
        return

    def delete(self, key: str) -> bool:
        """Report that nothing was removed."""
        return False

    def clear(self, *, namespace: str | None = None) -> int:
        """Report that nothing was removed."""
        return 0

    def __repr__(self) -> str:
        """Return a debug representation."""
        return "NullCache()"


class DiskCache:
    """JSON-file cache rooted at a directory.

    Each entry is a single ``<key>.json`` file. Writes go to a temporary file in
    the same directory and are then :func:`os.replace`-d into position, which is
    atomic on POSIX and Windows — a crash mid-write can never leave a torn entry,
    and concurrent writers cannot interleave.

    Args:
        directory: Where to store entries. Created on demand.
        default_ttl: TTL applied when :meth:`set` is called without one.
        max_entries: Soft cap; the oldest entries are evicted once exceeded.
            ``None`` disables eviction.

    Example:
        >>> import tempfile
        >>> with tempfile.TemporaryDirectory() as tmp:
        ...     cache = DiskCache(Path(tmp))
        ...     cache.set("demo-1", {"answer": 42})
        ...     cache.get("demo-1")
        {'answer': 42}
    """

    #: Permissions for the cache directory: owner-only, since prompts and
    #: analysis output may reflect proprietary source code.
    _DIR_MODE: Final = 0o700
    _FILE_MODE: Final = 0o600

    def __init__(
        self,
        directory: Path,
        *,
        default_ttl: float | None = 86_400.0,
        max_entries: int | None = 5_000,
    ) -> None:
        self.directory = Path(directory)
        self.default_ttl = default_ttl
        self.max_entries = max_entries
        self._ensure_directory()

    # -- internals --------------------------------------------------------- #

    def _ensure_directory(self) -> None:
        """Create the cache directory with restrictive permissions, if possible."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=self._DIR_MODE)
        except OSError as exc:  # pragma: no cover - depends on host filesystem
            _log.debug(
                "cache directory unavailable",
                extra={"path": str(self.directory), "error": str(exc)},
            )

    def _path_for(self, key: str) -> Path:
        """Return the file path backing ``key``, rejecting traversal attempts."""
        safe = "".join(c for c in key if c.isalnum() or c in "-_")
        if not safe:
            safe = hashlib.blake2b(key.encode(), digest_size=16).hexdigest()
        return self.directory / f"{safe}.json"

    # -- Cache protocol ---------------------------------------------------- #

    def get(self, key: str) -> Any | None:
        """Return the cached value for ``key``.

        Expired or unreadable entries are deleted and reported as a miss.

        Args:
            key: Key produced by :func:`cache_key`.

        Returns:
            The stored value, or ``None`` on miss.
        """
        path = self._path_for(key)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            _log.debug("cache read failed", extra={"key": key, "error": str(exc)})
            return None

        try:
            entry = CacheEntry.from_dict(json.loads(raw))
        except (json.JSONDecodeError, ValueError) as exc:
            _log.debug("evicting corrupt cache entry", extra={"key": key, "error": str(exc)})
            self.delete(key)
            return None

        if entry.expired:
            self.delete(key)
            return None
        return entry.value

    def set(self, key: str, value: Any, *, ttl: float | None = None) -> None:
        """Store ``value`` under ``key``.

        Silently degrades to a no-op if the value cannot be serialised or the
        filesystem rejects the write; caching is an optimisation, not a contract.

        Args:
            key: Key produced by :func:`cache_key`.
            value: JSON-serialisable payload.
            ttl: Lifetime in seconds. Defaults to ``default_ttl``.
        """
        entry = CacheEntry(
            key=key,
            value=value,
            created_at=time.time(),
            ttl=self.default_ttl if ttl is None else ttl,
        )
        try:
            payload = json.dumps(entry.to_dict(), default=str, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            _log.debug("value not cacheable", extra={"key": key, "error": str(exc)})
            return

        self._ensure_directory()
        try:
            self._atomic_write(self._path_for(key), payload)
        except OSError as exc:
            _log.debug("cache write failed", extra={"key": key, "error": str(exc)})
            return
        self._enforce_capacity()

    def _atomic_write(self, path: Path, payload: str) -> None:
        """Write ``payload`` to ``path`` atomically with owner-only permissions."""
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            tmp_path.chmod(self._FILE_MODE)
            tmp_path.replace(path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def delete(self, key: str) -> bool:
        """Remove the entry for ``key``.

        Args:
            key: Key to remove.

        Returns:
            ``True`` if a file was deleted.
        """
        try:
            self._path_for(key).unlink()
        except FileNotFoundError:
            return False
        except OSError as exc:
            _log.debug("cache delete failed", extra={"key": key, "error": str(exc)})
            return False
        return True

    def clear(self, *, namespace: str | None = None) -> int:
        """Remove cached entries.

        Args:
            namespace: When given, only entries whose key starts with
                ``"<namespace>-"`` are removed. Otherwise the whole cache
                directory is emptied.

        Returns:
            Number of entries removed.
        """
        if namespace is None:
            count = sum(1 for _ in self._entry_paths())
            try:
                shutil.rmtree(self.directory, ignore_errors=True)
            finally:
                self._ensure_directory()
            return count

        removed = 0
        prefix = f"{namespace}-"
        for path in self._entry_paths():
            if path.stem.startswith(prefix):
                try:
                    path.unlink()
                    removed += 1
                except OSError:  # pragma: no cover - racing with another process
                    continue
        return removed

    # -- maintenance ------------------------------------------------------- #

    def _entry_paths(self) -> Iterator[Path]:
        """Yield every entry file, tolerating a missing directory."""
        try:
            yield from self.directory.glob("*.json")
        except OSError:  # pragma: no cover - defensive
            return

    def _enforce_capacity(self) -> None:
        """Evict the oldest entries when :attr:`max_entries` is exceeded."""
        if self.max_entries is None:
            return
        paths = list(self._entry_paths())
        overflow = len(paths) - self.max_entries
        if overflow <= 0:
            return
        try:
            paths.sort(key=lambda p: p.stat().st_mtime)
        except OSError:  # pragma: no cover - racing with another process
            return
        for path in paths[:overflow]:
            try:
                path.unlink()
            except OSError:  # pragma: no cover
                continue
        _log.debug("evicted cache entries", extra={"count": overflow})

    def purge_expired(self) -> int:
        """Delete every entry whose TTL has elapsed.

        Returns:
            Number of entries removed.
        """
        removed = 0
        for path in list(self._entry_paths()):
            try:
                entry = CacheEntry.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError, ValueError):
                path.unlink(missing_ok=True)
                removed += 1
                continue
            if entry.expired:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def stats(self) -> dict[str, Any]:
        """Return entry count and total size in bytes for diagnostics."""
        count = 0
        size = 0
        for path in self._entry_paths():
            try:
                size += path.stat().st_size
            except OSError:  # pragma: no cover
                continue
            count += 1
        return {"directory": str(self.directory), "entries": count, "bytes": size}

    def __len__(self) -> int:
        """Return the number of entry files present."""
        return sum(1 for _ in self._entry_paths())

    def __contains__(self, key: str) -> bool:
        """Return whether ``key`` resolves to a live (non-expired) entry."""
        return self.get(key) is not None

    def __repr__(self) -> str:
        """Return a debug representation."""
        return f"DiskCache(directory={str(self.directory)!r}, default_ttl={self.default_ttl})"
