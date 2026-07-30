"""Structured logging for :mod:`vibewithai`.

Principles
----------
* **Library-safe defaults.** Importing ``vibewithai`` attaches only a
  :class:`logging.NullHandler`. Nothing is ever emitted until the application (or
  our CLI) opts in via :func:`configure_logging`. Libraries must not hijack the
  root logger.
* **Structured by default.** Extra fields travel through the standard
  ``extra=`` mechanism and are rendered as ``key=value`` pairs in text mode or as
  JSON object members in JSON mode — the same call site serves humans and log
  aggregators.
* **Redacted by default.** A filter scrubs anything that looks like a credential
  from both the message and the structured fields, so an accidental
  ``logger.debug("headers=%s", headers)`` cannot leak an API key.
* **Correlated.** :func:`log_context` binds fields (command name, provider,
  request id) for the duration of a block using :mod:`contextvars`, so they
  appear on every record emitted inside it, including from coroutines and tasks.

Example:
    >>> configure_logging(level="INFO", fmt="json")
    >>> log = get_logger(__name__)
    >>> with log_context(command="check"):
    ...     log.info("scanning", extra={"files": 12})
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import IO, Any, Final

__all__ = [
    "LogFormat",
    "LogLevel",
    "RedactingFilter",
    "configure_logging",
    "get_logger",
    "log_context",
    "reset_logging",
]

#: Root logger name for the whole library. All loggers are children of this.
ROOT_LOGGER_NAME: Final = "vibewithai"

#: Record attributes present on every ``LogRecord``; anything else is user data.
_RESERVED_ATTRS: Final[frozenset[str]] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "stacklevel",
        "thread",
        "threadName",
        "taskName",
    }
)

# The default must be immutable and shared: a mutable `{}` default would be a
# single dict aliased by every context that never set a value, so one caller
# mutating it would silently leak fields into unrelated log records.
_EMPTY_CONTEXT: Final[Mapping[str, Any]] = MappingProxyType({})

_context: ContextVar[Mapping[str, Any]] = ContextVar(
    "vibewithai_log_context", default=_EMPTY_CONTEXT
)


class LogLevel(StrEnum):
    """Supported logging verbosity levels."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"

    @property
    def numeric(self) -> int:
        """Return the corresponding :mod:`logging` integer level."""
        return int(getattr(logging, self.value))


class LogFormat(StrEnum):
    """Supported log output encodings.

    Attributes:
        TEXT: Compact single-line ``key=value`` output for humans.
        JSON: One JSON object per line for log aggregators.
    """

    TEXT = "text"
    JSON = "json"


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #

#: Field names whose values are always replaced wholesale.
SENSITIVE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "api_key",
        "apikey",
        "access_token",
        "authorization",
        "auth",
        "bearer",
        "client_secret",
        "credential",
        "credentials",
        "key",
        "passphrase",
        "password",
        "private_key",
        "refresh_token",
        "secret",
        "session_token",
        "token",
        "x-api-key",
        "x-goog-api-key",
    }
)

#: Sensitive key names with separators normalised, for O(1) membership tests.
#: ``x-api-key``, ``x_api_key`` and ``X-API-Key`` must all resolve to the same
#: entry, so lookups normalise before comparing.
_NORMALISED_SENSITIVE_KEYS: Final[frozenset[str]] = frozenset(
    key.replace("-", "_") for key in SENSITIVE_KEYS
)

#: Placeholder substituted for any redacted value.
REDACTED: Final = "***REDACTED***"

# Vendor key shapes. Kept deliberately broad: a false positive costs a little log
# fidelity, a false negative leaks a credential.
#
# This list must cover every provider in `vibewithai.providers.specs`. It cannot
# import that catalogue — providers sit above core in the dependency graph — so
# `test_logging.py::test_every_supported_provider_key_shape_is_redacted` enforces
# the correspondence instead, and fails the build when a provider is added here
# without a matching pattern.
_VENDOR_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"sk-(?:proj-|ant-)?[A-Za-z0-9_\-]{16,}"),  # OpenAI / Anthropic
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),  # Google AI
    re.compile(r"github_pat_[A-Za-z0-9_]{16,}"),  # GitHub fine-grained PAT
    re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}"),  # GitHub classic token
    re.compile(r"xai-[A-Za-z0-9]{16,}"),  # xAI
    re.compile(r"hf_[A-Za-z0-9]{16,}"),  # Hugging Face
    re.compile(r"gsk_[A-Za-z0-9]{16,}"),  # Groq
    re.compile(r"fw_[A-Za-z0-9]{16,}"),  # Fireworks
    re.compile(r"pplx-[A-Za-z0-9]{16,}"),  # Perplexity
    re.compile(r"ocid1\.[a-z]+\.[A-Za-z0-9._\-]{16,}"),  # OCI resource ids
    re.compile(r"\bey[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b"),  # JWT
)

_KEY_NAMES: Final = "|".join(
    re.escape(key) for key in sorted(SENSITIVE_KEYS, key=len, reverse=True)
)

# `key = "value with spaces"` — quoted values may contain anything but the quote.
# Handled separately from the unquoted form because a single pattern using a
# backreference cannot match `authorization="Bearer abc123"`, whose value
# contains a space. That gap would have leaked every bearer token.
_ASSIGNMENT_QUOTED: Final = re.compile(
    rf"(?i)\b({_KEY_NAMES})\b(\s*[=:]\s*)(['\"])([^'\"\n]{{4,}})\3"
)

# `key=value` / `key: value` — unquoted values end at whitespace or a delimiter.
_ASSIGNMENT_BARE: Final = re.compile(rf"(?i)\b({_KEY_NAMES})\b(\s*[=:]\s*)([^\s,'\"}}\]]{{4,}})")


def redact_text(text: str) -> str:
    """Replace credential-like substrings in ``text`` with :data:`REDACTED`.

    Three classes of secret are recognised: known vendor key shapes, quoted
    assignments to a sensitive field name, and bare assignments to one. The field
    name itself is always preserved — losing it would make logs undebuggable
    while adding no security.

    Args:
        text: Arbitrary text, typically a log message or an exception string.

    Returns:
        ``text`` with recognised secrets masked. Non-secret content is unchanged.
        The function is idempotent, so re-redacting already-redacted text is safe.

    Example:
        >>> redact_text("using sk-abcdefghijklmnopqrstuv now")
        'using ***REDACTED*** now'
        >>> redact_text("password=hunter22")
        'password=***REDACTED***'
        >>> redact_text('authorization="Bearer abc123def456"')
        'authorization="***REDACTED***"'
    """
    result = text
    for pattern in _VENDOR_PATTERNS:
        result = pattern.sub(REDACTED, result)
    result = _ASSIGNMENT_QUOTED.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{REDACTED}{m.group(3)}", result
    )
    return _ASSIGNMENT_BARE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", result)


def redact_value(key: str, value: Any) -> Any:
    """Redact ``value`` based on its ``key`` name and its own content.

    Recurses through mappings and sequences so nested structures are covered.

    Args:
        key: Field name associated with ``value``.
        value: The value to inspect.

    Returns:
        Either :data:`REDACTED`, a structurally identical container with redacted
        members, or ``value`` unchanged.
    """
    if key.lower().replace("-", "_") in _NORMALISED_SENSITIVE_KEYS:
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {k: redact_value(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        redacted = [redact_value(key, item) for item in value]
        return type(value)(redacted) if not isinstance(value, set) else set(redacted)
    return value


class RedactingFilter(logging.Filter):
    """Logging filter that scrubs credentials from messages and extra fields.

    Attached by :func:`get_logger` to every logger this library creates, so a
    record is scrubbed inside ``Logger.handle`` — before it propagates to any
    handler at all. Attaching it only to our own handler would have protected
    only our own output: a host application that configures its own logging,
    which most do, would receive the record unredacted.

    It censors rather than drops, so a redacted record is still a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact ``record`` in place and always allow it through.

        Args:
            record: The record to sanitise.

        Returns:
            Always ``True``; this filter censors rather than drops.
        """
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if record.args:
            if isinstance(record.args, Mapping):
                record.args = {k: redact_value(str(k), v) for k, v in record.args.items()}
            else:
                record.args = tuple(redact_value("", a) for a in record.args)
        for name, value in _extra_fields(record).items():
            setattr(record, name, redact_value(name, value))
        return True


def _extra_fields(record: logging.LogRecord) -> dict[str, Any]:
    """Return the non-standard attributes attached to ``record`` via ``extra=``."""
    return {
        key: value
        for key, value in vars(record).items()
        if key not in _RESERVED_ATTRS and not key.startswith("_")
    }


# --------------------------------------------------------------------------- #
# Formatters
# --------------------------------------------------------------------------- #


class _ContextFilter(logging.Filter):
    """Copies the active :func:`log_context` bindings onto each record."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Attach context fields without clobbering explicit ``extra=`` values."""
        for key, value in _context.get().items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return True


class TextFormatter(logging.Formatter):
    """Human-readable single-line formatter with trailing ``key=value`` pairs."""

    def format(self, record: logging.LogRecord) -> str:
        """Render ``record`` as ``TIME LEVEL logger: message key=value``."""
        timestamp = datetime.fromtimestamp(record.created, tz=UTC).strftime("%H:%M:%S.%f")[:-3]
        base = f"{timestamp} {record.levelname:<8} {record.name}: {record.getMessage()}"
        extras = " ".join(f"{k}={v}" for k, v in sorted(_extra_fields(record).items()))
        if extras:
            base = f"{base} [{extras}]"
        if record.exc_info:
            base = f"{base}\n{self.formatException(record.exc_info)}"
        if record.stack_info:
            base = f"{base}\n{self.formatStack(record.stack_info)}"
        return base


class JsonFormatter(logging.Formatter):
    """Emits one JSON object per record, suitable for log aggregation."""

    def format(self, record: logging.LogRecord) -> str:
        """Render ``record`` as a compact JSON line."""
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        payload.update(_extra_fields(record))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a namespaced logger for library use.

    Args:
        name: Usually ``__name__``. Names outside the ``vibewithai`` namespace are
            re-parented beneath it so that a single level change affects the whole
            library. ``None`` returns the library root logger.

    Returns:
        A configured :class:`logging.Logger`.

    Example:
        >>> get_logger("vibewithai.core.cache").name
        'vibewithai.core.cache'
    """
    if not name or name == ROOT_LOGGER_NAME:
        resolved = ROOT_LOGGER_NAME
    elif name.startswith(f"{ROOT_LOGGER_NAME}."):
        resolved = name
    else:
        resolved = f"{ROOT_LOGGER_NAME}.{name}"
    return _redacted(logging.getLogger(resolved))


def _redacted(logger: logging.Logger) -> logging.Logger:
    """Attach the redaction filter to ``logger``, exactly once.

    On the logger rather than on a handler: a logger's filters run inside
    ``handle()``, before the record propagates anywhere, so the credential is
    gone before a host application's handler ever sees it. Handler-level
    filtering would only cover handlers we installed ourselves.

    Args:
        logger: The logger to protect.

    Returns:
        The same logger.
    """
    if not any(isinstance(f, RedactingFilter) for f in logger.filters):
        logger.addFilter(RedactingFilter())
    return logger


def configure_logging(
    *,
    level: LogLevel | str | int = LogLevel.WARNING,
    fmt: LogFormat | str = LogFormat.TEXT,
    stream: IO[str] | None = None,
    propagate: bool = False,
) -> logging.Logger:
    """Install handlers on the library root logger.

    Idempotent: repeated calls replace the previously installed handler rather
    than stacking duplicates. Intended to be called by applications and by our
    CLI — never implicitly at import time.

    Args:
        level: Verbosity, as a :class:`LogLevel`, a level name, or an integer.
        fmt: Output encoding, ``"text"`` or ``"json"``.
        stream: Destination stream; defaults to :data:`sys.stderr` so that
            machine-readable command output on stdout stays uncontaminated.
        propagate: Whether records should also reach the root logger. Keep
            ``False`` unless the host application owns all formatting.

    Returns:
        The configured library root logger.

    Raises:
        ValueError: If ``level`` or ``fmt`` is not recognised.
    """
    numeric = _coerce_level(level)
    encoding = LogFormat(fmt) if not isinstance(fmt, LogFormat) else fmt

    logger = logging.getLogger(ROOT_LOGGER_NAME)
    reset_logging()

    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter() if encoding is LogFormat.JSON else TextFormatter())
    handler.addFilter(_ContextFilter())
    handler.addFilter(RedactingFilter())
    handler.set_name("vibewithai")

    logger.addHandler(handler)
    logger.setLevel(numeric)
    logger.propagate = propagate
    return logger


def reset_logging() -> None:
    """Remove handlers installed by :func:`configure_logging`.

    Restores the library-safe default of a single :class:`logging.NullHandler`.
    Primarily used by tests and by applications that reconfigure logging late.
    """
    logger = logging.getLogger(ROOT_LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        if handler.name == "vibewithai":
            handler.close()
    logger.addHandler(logging.NullHandler())


def _coerce_level(level: LogLevel | str | int) -> int:
    """Normalise a level specifier to a :mod:`logging` integer.

    Args:
        level: A :class:`LogLevel`, level name (case-insensitive), or integer.

    Returns:
        The numeric level.

    Raises:
        ValueError: If the name is not a known level.
    """
    if isinstance(level, LogLevel):
        return level.numeric
    if isinstance(level, int):
        return level
    try:
        return LogLevel(level.upper()).numeric
    except ValueError as exc:
        valid = ", ".join(item.value for item in LogLevel)
        msg = f"Unknown log level {level!r}. Expected one of: {valid}."
        raise ValueError(msg) from exc


@contextmanager
def log_context(**fields: Any) -> Iterator[None]:
    """Bind structured fields onto every log record emitted inside the block.

    Nested contexts merge, with inner bindings winning.

    Args:
        **fields: Key/value pairs to attach. Values are redacted on output.

    Yields:
        ``None``.

    Note:
        Bindings live in a :class:`~contextvars.ContextVar`, so they are
        coroutine- and task-local: an ``asyncio`` task started inside the block
        inherits them. A plain :class:`threading.Thread` does **not** — threads
        start with a fresh context. To propagate bindings to a worker thread,
        capture the context explicitly with :func:`contextvars.copy_context` and
        run the worker through it, or re-bind inside the thread.

    Example:
        >>> with log_context(command="review", provider="openai"):
        ...     get_logger(__name__).info("started")
    """
    token: Token[Mapping[str, Any]] = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def current_log_context() -> Mapping[str, Any]:
    """Return a read-only view of the currently bound log context fields."""
    return dict(_context.get())


# Library-safe default: never emit until the application opts in.
logging.getLogger(ROOT_LOGGER_NAME).addHandler(logging.NullHandler())
