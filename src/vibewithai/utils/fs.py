"""Safe filesystem operations.

Every write in this module is atomic and, by default, refuses to clobber existing
content without explicit authorisation. That policy exists because ``vibewithai``
routinely proposes changes to a user's source tree; losing uncommitted work
because an AI suggestion was applied silently would be unacceptable.

Reads are hardened too: size-capped, encoding-tolerant, and binary-aware, so a
1 GB vendored blob or a latin-1 legacy file degrades to a skip rather than an
``OutOfMemory`` or a ``UnicodeDecodeError`` mid-scan.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import ConfirmationRequiredError, FileAccessError

__all__ = [
    "atomic_write",
    "backup_file",
    "is_binary",
    "is_within",
    "read_text",
    "safe_write",
]

_log = get_logger(__name__)

#: Default cap for a single file read. Larger files are almost always generated,
#: vendored or data — not code a human wants reviewed.
DEFAULT_MAX_BYTES: Final = 512_000

#: Bytes sampled when sniffing for binary content.
_SNIFF_BYTES: Final = 8_192


def is_binary(path: Path, *, sniff: int = _SNIFF_BYTES) -> bool:
    """Return whether ``path`` appears to hold binary content.

    Detects a NUL byte in the leading sample — the same heuristic ``git`` uses.
    Cheap and reliable for the case that matters: skipping non-text files.

    Args:
        path: File to inspect.
        sniff: Number of leading bytes to sample.

    Returns:
        ``True`` if the file looks binary, and ``True`` when it cannot be read
        (fail closed: an unreadable file must not enter the analysis pipeline).
    """
    try:
        with path.open("rb") as handle:
            return b"\x00" in handle.read(sniff)
    except OSError:
        return True


def read_text(
    path: Path | str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    encoding: str = "utf-8",
) -> str:
    r"""Read a text file with size and encoding guards.

    Args:
        path: File to read.
        max_bytes: Refuse files larger than this.
        encoding: Primary encoding to try. On failure, a lossy latin-1 decode is
            used so legacy files still yield usable (if imperfect) text.

    Returns:
        The file contents with newlines normalised to ``\\n``.

    Raises:
        FileAccessError: If the file is missing, a directory, binary, too large,
            or unreadable due to permissions.
    """
    from vibewithai.utils.text import normalise_newlines

    target = Path(path)
    try:
        stat_result = target.stat()
    except FileNotFoundError as exc:
        raise FileAccessError(str(target), "file does not exist", cause=exc) from exc
    except OSError as exc:
        raise FileAccessError(str(target), "file metadata is unreadable", cause=exc) from exc

    if target.is_dir():
        raise FileAccessError(str(target), "path is a directory, not a file")
    if stat_result.st_size > max_bytes:
        raise FileAccessError(
            str(target),
            f"file is {stat_result.st_size} bytes, exceeding the {max_bytes} byte limit",
        )
    if is_binary(target):
        raise FileAccessError(str(target), "file appears to be binary")

    try:
        raw = target.read_bytes()
    except PermissionError as exc:
        raise FileAccessError(str(target), "permission denied", cause=exc) from exc
    except OSError as exc:
        raise FileAccessError(str(target), "file could not be read", cause=exc) from exc

    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        _log.debug("falling back to latin-1 decoding", extra={"path": str(target)})
        text = raw.decode("latin-1", errors="replace")
    return normalise_newlines(text)


def is_within(path: Path | str, root: Path | str) -> bool:
    """Return whether ``path`` resolves to a location inside ``root``.

    The guard against path traversal: any destination derived from AI output or
    user input is checked with this before being written to.

    Args:
        path: Candidate path.
        root: Directory that must contain it.

    Returns:
        ``True`` when ``path`` is ``root`` or a descendant of it.
    """
    try:
        resolved = Path(path).expanduser().resolve()
        base = Path(root).expanduser().resolve()
    except OSError:  # pragma: no cover - unresolvable path
        return False
    return resolved == base or base in resolved.parents


def atomic_write(
    path: Path | str,
    content: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
) -> Path:
    """Write ``content`` to ``path`` atomically.

    Writes to a temporary file in the destination directory, flushes, ``fsync``s,
    then :func:`os.replace`s it into position — atomic on POSIX and Windows. A
    crash therefore leaves either the old file or the new one, never a truncated
    hybrid.

    Args:
        path: Destination file.
        content: Text to write.
        encoding: Output encoding.
        mode: Permission bits for the result. ``None`` preserves the existing
            file's mode, or uses the process umask for a new file.

    Returns:
        The destination path.

    Raises:
        FileAccessError: If the directory or file cannot be written.
    """
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode is None and target.exists():
            mode = target.stat().st_mode & 0o777

        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding=encoding, newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                tmp_path.chmod(mode)
            tmp_path.replace(target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise FileAccessError(str(target), "file could not be written", cause=exc) from exc

    _log.debug("wrote file", extra={"path": str(target), "bytes": len(content.encode(encoding))})
    return target


def backup_file(path: Path | str, *, suffix: str = ".vibe.bak") -> Path | None:
    """Copy ``path`` alongside itself before it is modified.

    Args:
        path: File to back up.
        suffix: Suffix appended to the backup filename. A numeric counter is
            added if that name is already taken, so no backup is ever overwritten.

    Returns:
        Path to the backup, or ``None`` when the source does not exist.

    Raises:
        FileAccessError: If the backup cannot be created.
    """
    source = Path(path)
    if not source.exists():
        return None
    candidate = source.with_name(source.name + suffix)
    counter = 1
    while candidate.exists():
        candidate = source.with_name(f"{source.name}{suffix}.{counter}")
        counter += 1
    try:
        candidate.write_bytes(source.read_bytes())
    except OSError as exc:
        raise FileAccessError(str(candidate), "backup could not be created", cause=exc) from exc
    return candidate


def safe_write(  # noqa: PLR0913 - each flag is an independent safety control
    path: Path | str,
    content: str,
    *,
    root: Path | str,
    confirmed: bool = False,
    backup: bool = True,
    operation: str = "write",
) -> Path:
    r"""Write ``content`` to ``path`` with confirmation and containment checks.

    This is the only write path the command layer uses. It enforces the library's
    two safety invariants: nothing is written outside the project root, and no
    existing file is modified without the caller explicitly opting in.

    Args:
        path: Destination file.
        content: Text to write.
        root: Project root that ``path`` must live inside.
        confirmed: Whether the user authorised the change. Overwriting an
            existing file requires this.
        backup: Whether to snapshot an existing file before replacing it.
        operation: Name of the calling operation, used in the error message.

    Returns:
        The destination path.

    Raises:
        ConfirmationRequiredError: If the destination exists and ``confirmed`` is
            ``False``.
        FileAccessError: If the destination escapes ``root``, or the write fails.

    Example:
        >>> import tempfile
        >>> with tempfile.TemporaryDirectory() as tmp:
        ...     target = safe_write(Path(tmp) / "new.py", "x = 1\\n", root=tmp)
        ...     target.read_text()
        'x = 1\\n'
    """
    target = Path(path)
    if not is_within(target, root):
        raise FileAccessError(
            str(target),
            f"destination escapes the project root ({root})",
        )
    if target.exists() and not confirmed:
        raise ConfirmationRequiredError(operation, targets=[str(target)])
    if target.exists() and backup:
        created = backup_file(target)
        if created is not None:
            _log.info("backup created", extra={"backup": str(created)})
    return atomic_write(target, content)


def iter_files(
    root: Path | str,
    *,
    suffixes: tuple[str, ...] = (".py",),
    exclude: tuple[str, ...] = (),
    follow_symlinks: bool = False,
    max_files: int | None = None,
) -> Iterator[Path]:
    """Yield files beneath ``root``, pruning excluded directories as it walks.

    Uses :func:`os.walk` and prunes ``dirnames`` in place, so an excluded
    directory such as ``node_modules`` or ``.venv`` is never descended into at
    all. This is what keeps scanning large monorepos fast — the cost is
    proportional to the files that matter, not to the repository size.

    Args:
        root: Directory to walk.
        suffixes: File extensions to yield. Empty tuple yields every file.
        exclude: Directory names or glob patterns to prune.
        follow_symlinks: Whether to descend into symlinked directories. Off by
            default to avoid cycles and escapes outside ``root``.
        max_files: Stop after yielding this many files.

    Yields:
        Matching file paths, in directory-walk order.
    """
    from fnmatch import fnmatch

    base = Path(root).expanduser().resolve()
    yielded = 0

    def excluded(name: str) -> bool:
        return any(fnmatch(name, pattern) for pattern in exclude)

    for dirpath, dirnames, filenames in os.walk(base, followlinks=follow_symlinks):
        dirnames[:] = sorted(d for d in dirnames if not excluded(d))
        for filename in sorted(filenames):
            if suffixes and not filename.endswith(suffixes):
                continue
            if excluded(filename):
                continue
            candidate = Path(dirpath) / filename
            if not follow_symlinks and candidate.is_symlink():
                continue
            yield candidate
            yielded += 1
            if max_files is not None and yielded >= max_files:
                return
