"""Credential handling: opaque secret values and an on-disk credential store.

Threat model
------------
The realistic ways an API key leaks from a developer tool are:

1. Printed by ``repr()`` in a traceback, log line, or debugger frame.
2. Committed to version control inside a project config file.
3. Left world-readable in a home-directory file.
4. Echoed back by a ``config show`` style command.

:class:`Secret` closes (1) and (4) by making the plaintext reachable only through
an explicit :meth:`Secret.reveal` call — there is no accidental path to it.
:class:`CredentialStore` closes (2) by writing only to the *user* config
directory, never the project tree, and (3) by enforcing ``0600`` on the file and
``0700`` on its directory.

Note:
    This module provides defence in depth, not encryption at rest. A local
    attacker running as the same user can always read the file. For stronger
    guarantees, keep credentials in your OS keychain or a secret manager and
    expose them through the ``VIBEWITHAI_<PROVIDER>_API_KEY`` environment
    variables, which always take precedence over the stored file.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Final

from vibewithai.core.logging import REDACTED, get_logger, redact_text
from vibewithai.exceptions import (
    ConfigurationError,
    FileAccessError,
    MissingCredentialsError,
    ValidationError,
)

__all__ = ["CredentialStore", "Secret", "redact", "redact_mapping"]

_log = get_logger(__name__)

#: Minimum plausible length for a provider API key. Guards against typos and
#: against accidentally storing a shell variable name like ``$MY_KEY``.
_MIN_KEY_LENGTH: Final = 8

#: Characters permitted in an API key. Deliberately conservative: printable
#: ASCII without whitespace, quotes, or shell metacharacters.
_KEY_PATTERN: Final = re.compile(r"^[A-Za-z0-9._\-:+/=~]{8,512}$")

#: Provider identifiers must be simple slugs so they are safe as TOML keys,
#: filenames and environment-variable fragments.
_PROVIDER_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


class Secret:
    """An opaque wrapper around a sensitive string.

    The plaintext is available only via :meth:`reveal`. Every implicit
    stringification path — ``str()``, ``repr()``, f-strings, ``%``-formatting,
    :mod:`json` (which raises), :mod:`copy`, and :mod:`pickle` (which refuses) —
    yields a masked placeholder instead.

    Args:
        value: The sensitive plaintext.

    Raises:
        ValidationError: If ``value`` is not a non-empty string.

    Example:
        >>> secret = Secret("sk-averyrealisticlookingkey")  # pragma: allowlist secret
        >>> str(secret)
        '***REDACTED***'
        >>> f"{secret}"
        '***REDACTED***'
        >>> secret.reveal()
        'sk-averyrealisticlookingkey'
        >>> secret.hint
        'sk-a…'
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise ValidationError("secret", "must be a non-empty string", value=value)
        self._value = value

    def reveal(self) -> str:
        """Return the plaintext value.

        This is the only way to read the secret. Call it as late as possible —
        ideally directly at the point where the value is placed in an outbound
        request header — so the plaintext never lands in a local variable that a
        traceback might render.

        Returns:
            The unmasked secret.
        """
        return self._value

    @property
    def hint(self) -> str:
        """Return a short non-reversible prefix for display, e.g. ``'sk-a…'``.

        Shows at most the first four characters, and only when the secret is long
        enough that four characters reveal a negligible fraction of it.
        """
        if len(self._value) <= _MIN_KEY_LENGTH:
            return REDACTED
        return f"{self._value[:4]}…"

    def __str__(self) -> str:
        """Return the redaction placeholder, never the plaintext."""
        return REDACTED

    def __repr__(self) -> str:
        """Return a masked representation including the display hint."""
        return f"Secret({self.hint!r})"

    def __format__(self, spec: str) -> str:
        """Return the placeholder, so f-strings cannot leak the plaintext."""
        return REDACTED

    def __bool__(self) -> bool:
        """Return whether the secret holds a non-empty value."""
        return bool(self._value)

    def __len__(self) -> int:
        """Return the plaintext length (safe: reveals no content)."""
        return len(self._value)

    def __eq__(self, other: object) -> bool:
        """Compare two secrets in constant time.

        Uses :func:`hmac.compare_digest` so equality checks do not leak the
        matching prefix length through timing. Comparison against a bare
        :class:`str` always returns ``False``: callers must be explicit and
        compare ``secret.reveal()`` if that is really what they mean.
        """
        if not isinstance(other, Secret):
            return NotImplemented
        import hmac

        return hmac.compare_digest(self._value, other._value)

    def __hash__(self) -> int:
        """Hash the plaintext so secrets can be dict keys and set members."""
        return hash(self._value)

    def __reduce__(self) -> Any:
        """Refuse pickling, which would serialise the plaintext to disk or wire."""
        msg = "Secret objects cannot be pickled; they must not be serialised."
        raise TypeError(msg)

    def __copy__(self) -> Secret:
        """Return a new wrapper around the same plaintext."""
        return Secret(self._value)

    def __deepcopy__(self, memo: dict[int, Any]) -> Secret:
        """Return a new wrapper around the same plaintext."""
        return Secret(self._value)


def redact(value: Any) -> Any:
    """Return ``value`` with secrets masked, safe for logging or display.

    Args:
        value: A :class:`Secret`, string, mapping, sequence, or scalar.

    Returns:
        :data:`~vibewithai.core.logging.REDACTED` for secrets, a structurally
        identical container with redacted members for collections, otherwise the
        value unchanged.
    """
    if isinstance(value, Secret):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return redact_mapping(value)
    if isinstance(value, (list, tuple)):
        return type(value)(redact(item) for item in value)
    return value


def redact_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    """Recursively redact a mapping's values based on key names and content.

    Args:
        mapping: Mapping to sanitise.

    Returns:
        A new mapping with sensitive values replaced.
    """
    from vibewithai.core.logging import redact_value

    return {key: redact_value(str(key), redact(value)) for key, value in mapping.items()}


def validate_provider_name(provider: str) -> str:
    """Validate and normalise a provider identifier.

    Args:
        provider: Candidate provider name, case-insensitive.

    Returns:
        The lower-cased name.

    Raises:
        ValidationError: If the name is not a lowercase slug of 2–32 characters.
    """
    normalised = provider.strip().lower()
    if not _PROVIDER_PATTERN.match(normalised):
        raise ValidationError(
            "provider",
            "must be 2-32 characters of lowercase letters, digits and underscores",
            value=provider,
        )
    return normalised


def validate_api_key(api_key: str) -> str:
    """Validate the shape of an API key without contacting the provider.

    Catches the common mistakes — empty strings, unexpanded shell variables,
    pasted quotes, embedded newlines — before a network round trip.

    Args:
        api_key: Candidate key.

    Returns:
        The whitespace-stripped key.

    Raises:
        ValidationError: If the key is empty, too short, or contains characters
            no known provider uses.
    """
    candidate = api_key.strip().strip("\"'")
    if not candidate:
        raise ValidationError("api_key", "must not be empty", value=api_key)
    if candidate.startswith("$"):
        raise ValidationError(
            "api_key",
            "looks like an unexpanded shell variable; pass the value, not its name",
            value=api_key,
        )
    if len(candidate) < _MIN_KEY_LENGTH:
        raise ValidationError(
            "api_key", f"must be at least {_MIN_KEY_LENGTH} characters", value=api_key
        )
    if not _KEY_PATTERN.match(candidate):
        raise ValidationError(
            "api_key",
            "contains characters not used by any supported provider "
            "(expected letters, digits and ._-:+/=~)",
            value=api_key,
        )
    return candidate


def vendor_env_vars(provider: str) -> tuple[str, ...]:
    """Return the conventional environment variables carrying ``provider``'s key.

    Read from the provider catalogue rather than a second table here. A private
    copy would inevitably drift: the catalogue lists conventional variables for
    every provider, and a duplicate that covered only a few made the rest
    silently inoperative despite being documented.

    Args:
        provider: Provider identifier.

    Returns:
        Variable names such as ``("OPENAI_API_KEY",)``, empty when unknown.
    """
    from vibewithai.providers.specs import PROVIDER_SPECS

    spec = PROVIDER_SPECS.get(provider)
    return spec.env_vars if spec is not None else ()


class CredentialStore:
    """Reads and writes provider credentials in the user configuration directory.

    Resolution order for :meth:`get`, highest precedence first:

    1. ``VIBEWITHAI_<PROVIDER>_API_KEY`` environment variable.
    2. The provider's own conventional variable (``OPENAI_API_KEY``,
       ``ANTHROPIC_API_KEY``, ``GEMINI_API_KEY``, ...), so existing developer
       setups work with no extra configuration.
    3. The stored credentials file.

    Args:
        path: Location of the credentials file. Defaults to
            ``<user-config-dir>/credentials.toml``.

    Example:
        >>> import tempfile
        >>> with tempfile.TemporaryDirectory() as tmp:
        ...     store = CredentialStore(Path(tmp) / "credentials.toml")
        ...     store.set("openai", "sk-testkeyvalue12345")
        ...     store.get("openai").hint
        'sk-t…'
    """

    _FILE_MODE: Final = 0o600
    _DIR_MODE: Final = 0o700

    def __init__(self, path: Path | None = None) -> None:
        from vibewithai.config.paths import credentials_file

        self.path = Path(path) if path is not None else credentials_file()

    # -- read -------------------------------------------------------------- #

    def env_var_for(self, provider: str) -> str:
        """Return the canonical environment variable name for ``provider``.

        Args:
            provider: Provider identifier.

        Returns:
            The ``VIBEWITHAI_<PROVIDER>_API_KEY`` variable name.
        """
        return f"VIBEWITHAI_{validate_provider_name(provider).upper()}_API_KEY"

    def get(self, provider: str) -> Secret | None:
        """Return the credential for ``provider``, or ``None`` if unset.

        Args:
            provider: Provider identifier.

        Returns:
            A :class:`Secret`, or ``None`` when no source supplies a value.

        Raises:
            ValidationError: If ``provider`` is not a valid identifier.
        """
        name = validate_provider_name(provider)
        for env_var in (self.env_var_for(name), *vendor_env_vars(name)):
            raw = os.environ.get(env_var)
            if raw and raw.strip():
                _log.debug(
                    "credential resolved from environment",
                    extra={"provider": name, "env_var": env_var},
                )
                return Secret(raw.strip())

        stored = self._read_file().get(name)
        if isinstance(stored, str) and stored.strip():
            return Secret(stored.strip())
        return None

    def require(self, provider: str) -> Secret:
        """Return the credential for ``provider`` or fail with guidance.

        Args:
            provider: Provider identifier.

        Returns:
            The resolved :class:`Secret`.

        Raises:
            MissingCredentialsError: If no source supplies a credential.
        """
        secret = self.get(provider)
        if secret is None:
            raise MissingCredentialsError(provider, env_var=self.env_var_for(provider))
        return secret

    def has(self, provider: str) -> bool:
        """Return whether a credential is available for ``provider``."""
        try:
            return self.get(provider) is not None
        except ValidationError:
            return False

    def providers(self) -> list[str]:
        """Return the sorted names of providers with a stored or env credential."""
        from vibewithai.providers.specs import PROVIDER_SPECS

        names = set(self._read_file())
        names.update(name for name in PROVIDER_SPECS if self.has(name))
        return sorted(names)

    # -- write ------------------------------------------------------------- #

    def set(self, provider: str, api_key: str) -> Secret:
        """Persist a credential for ``provider``.

        The file is rewritten atomically with ``0600`` permissions.

        Args:
            provider: Provider identifier.
            api_key: The plaintext key to store.

        Returns:
            The stored value as a :class:`Secret`.

        Raises:
            ValidationError: If the provider name or key shape is invalid.
            FileAccessError: If the credentials file cannot be written.
        """
        name = validate_provider_name(provider)
        key = validate_api_key(api_key)
        data = self._read_file()
        data[name] = key
        self._write_file(data)
        _log.info("credential stored", extra={"provider": name, "path": str(self.path)})
        return Secret(key)

    def delete(self, provider: str) -> bool:
        """Remove a stored credential.

        Note:
            Only the stored file is affected. A credential supplied through the
            environment remains in effect; :meth:`get` will still return it.

        Args:
            provider: Provider identifier.

        Returns:
            ``True`` if an entry was removed from the file.

        Raises:
            FileAccessError: If the credentials file cannot be rewritten.
        """
        name = validate_provider_name(provider)
        data = self._read_file()
        if name not in data:
            return False
        del data[name]
        self._write_file(data)
        _log.info("credential removed", extra={"provider": name})
        return True

    # -- internals --------------------------------------------------------- #

    def _read_file(self) -> dict[str, Any]:
        """Return the parsed credentials file, or an empty mapping if absent.

        Raises:
            ConfigurationError: If the file exists but is not valid TOML.
        """
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise FileAccessError(
                str(self.path), "credentials file is unreadable", cause=exc
            ) from exc

        self._warn_on_loose_permissions()
        try:
            parsed = tomllib.loads(raw.decode("utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ConfigurationError(
                f"Credentials file at {self.path} is not valid TOML.",
                remediation="Fix the syntax, or delete the file and run `vibewithai login` again.",
                context={"path": str(self.path)},
                cause=exc,
            ) from exc
        credentials = parsed.get("credentials", parsed)
        return {str(k): v for k, v in credentials.items() if isinstance(v, str)}

    def _write_file(self, data: dict[str, Any]) -> None:
        """Atomically persist ``data`` with owner-only permissions.

        Raises:
            FileAccessError: If the directory or file cannot be written.
        """
        lines = [
            "# vibewithai credentials — DO NOT COMMIT THIS FILE.",
            "# Managed by `vibewithai login`. Environment variables take precedence.",
            "",
            "[credentials]",
        ]
        lines.extend(f'{name} = "{_escape_toml(value)}"' for name, value in sorted(data.items()))
        payload = "\n".join(lines) + "\n"

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=self._DIR_MODE)
            fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), prefix=".cred-")
            tmp_path = Path(tmp_name)
            try:
                os.fchmod(fd, self._FILE_MODE)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                tmp_path.replace(self.path)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
            self.path.chmod(self._FILE_MODE)
        except OSError as exc:
            raise FileAccessError(
                str(self.path), "credentials file could not be written", cause=exc
            ) from exc

    def _warn_on_loose_permissions(self) -> None:
        """Log a warning if the credentials file is readable by other users."""
        try:
            mode = self.path.stat().st_mode
        except OSError:  # pragma: no cover - checked immediately after a read
            return
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            _log.warning(
                "credentials file is accessible to other users; tightening is recommended",
                extra={"path": str(self.path), "mode": oct(stat.S_IMODE(mode)), "fix": "chmod 600"},
            )

    def __repr__(self) -> str:
        """Return a debug representation that never includes credential values."""
        return f"CredentialStore(path={str(self.path)!r})"


def _escape_toml(value: str) -> str:
    """Escape a string for embedding in a TOML basic string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')
