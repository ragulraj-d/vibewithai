"""Text measurement and truncation helpers used by the prompt context builder.

Token estimation is deliberately dependency-free. Loading a real tokeniser
(``tiktoken`` and friends) costs tens of megabytes and a multi-second import, and
every provider tokenises differently anyway — so an exact count for one provider
is wrong for the others. What the context builder actually needs is a *budget*,
and for that a calibrated heuristic that never under-estimates is both sufficient
and far cheaper.

The estimator is tuned against BPE behaviour on source code, which tokenises
denser than prose because of punctuation and identifier splitting.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = [
    "estimate_tokens",
    "fit_to_tokens",
    "indent",
    "mask_middle",
    "normalise_newlines",
    "truncate",
    "truncate_lines",
]

#: Average characters per token for prose. GPT-family BPE averages ~4.
_CHARS_PER_TOKEN_PROSE: Final = 4.0

#: Average characters per token for source code — denser due to punctuation.
_CHARS_PER_TOKEN_CODE: Final = 3.0

#: Safety margin so estimates round *up*. Overestimating wastes a little budget;
#: underestimating gets the request rejected by the provider.
_SAFETY_FACTOR: Final = 1.08

_CODE_HINT: Final = re.compile(r"[{}()\[\];=<>]|(?:^|\n)\s*(?:def|class|import|return|if|for)\b")

#: Marker inserted where content has been elided.
ELLIPSIS: Final = "…"


def estimate_tokens(text: str, *, code: bool | None = None) -> int:
    r"""Estimate the number of tokens ``text`` will consume.

    Args:
        text: The text to measure.
        code: Force the code or prose density. ``None`` auto-detects by looking
            for punctuation and keywords typical of source code.

    Returns:
        A conservative (rounded-up) token estimate; ``0`` for empty text.

    Example:
        >>> estimate_tokens("") == 0
        True
        >>> estimate_tokens("def add(a, b):\\n    return a + b") > 5
        True
    """
    if not text:
        return 0
    is_code = bool(_CODE_HINT.search(text)) if code is None else code
    density = _CHARS_PER_TOKEN_CODE if is_code else _CHARS_PER_TOKEN_PROSE
    return max(1, int((len(text) / density) * _SAFETY_FACTOR) + 1)


def truncate(text: str, max_chars: int, *, marker: str = ELLIPSIS) -> str:
    """Truncate ``text`` to ``max_chars``, appending ``marker`` when shortened.

    Args:
        text: Text to shorten.
        max_chars: Maximum length of the result, including ``marker``.
        marker: Elision indicator.

    Returns:
        ``text`` unchanged when it already fits, otherwise a shortened string of
        at most ``max_chars`` characters.

    Raises:
        ValueError: If ``max_chars`` is not positive.
    """
    if max_chars <= 0:
        msg = "max_chars must be greater than zero."
        raise ValueError(msg)
    if len(text) <= max_chars:
        return text
    if max_chars <= len(marker):
        return text[:max_chars]
    return text[: max_chars - len(marker)].rstrip() + marker


def fit_to_tokens(text: str, max_tokens: int, *, code: bool | None = None) -> str:
    """Shorten ``text`` so :func:`estimate_tokens` reports at most ``max_tokens``.

    Args:
        text: Text to shorten.
        max_tokens: Token budget.
        code: Density hint, as for :func:`estimate_tokens`.

    Returns:
        Text within the budget, truncated on a character boundary.

    Raises:
        ValueError: If ``max_tokens`` is not positive.
    """
    if max_tokens <= 0:
        msg = "max_tokens must be greater than zero."
        raise ValueError(msg)
    if estimate_tokens(text, code=code) <= max_tokens:
        return text
    is_code = bool(_CODE_HINT.search(text)) if code is None else code
    density = _CHARS_PER_TOKEN_CODE if is_code else _CHARS_PER_TOKEN_PROSE
    budget = max(1, int(max_tokens * density / _SAFETY_FACTOR))
    return truncate(text, budget)


def truncate_lines(text: str, max_lines: int, *, marker: str | None = None) -> str:
    """Keep at most ``max_lines`` lines, noting how many were dropped.

    Preferred over :func:`truncate` for source code, since it never cuts a line
    in half and the resulting snippet still parses far more often.

    Args:
        text: Text to shorten.
        max_lines: Maximum number of lines to keep.
        marker: Custom trailing note. Defaults to ``"… N more lines"``.

    Returns:
        The shortened text.

    Raises:
        ValueError: If ``max_lines`` is not positive.
    """
    if max_lines <= 0:
        msg = "max_lines must be greater than zero."
        raise ValueError(msg)
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    dropped = len(lines) - max_lines
    note = (
        marker
        if marker is not None
        else f"{ELLIPSIS} {dropped} more line{'s' if dropped > 1 else ''}"
    )
    return "\n".join([*lines[:max_lines], note])


def mask_middle(value: str, *, keep_start: int = 4, keep_end: int = 0) -> str:
    """Mask the middle of a string, keeping short prefixes and suffixes visible.

    Used for displaying identifiers that are recognisable but not reusable.

    Args:
        value: String to mask.
        keep_start: Leading characters to preserve.
        keep_end: Trailing characters to preserve.

    Returns:
        The masked string, or a fully masked value when it is too short for the
        requested visible portions to be safe.

    Example:
        >>> mask_middle("sk-proj-abcdefghijklmnop", keep_start=7, keep_end=2)
        'sk-proj…op'
    """
    keep_start = max(0, keep_start)
    keep_end = max(0, keep_end)
    if len(value) <= keep_start + keep_end + 2:
        return ELLIPSIS * 3
    return (
        f"{value[:keep_start]}{ELLIPSIS}{value[len(value) - keep_end :]}"
        if keep_end
        else f"{value[:keep_start]}{ELLIPSIS}"
    )


def normalise_newlines(text: str) -> str:
    r"""Convert CRLF and CR line endings to LF.

    Args:
        text: Text to normalise.

    Returns:
        Text using ``\\n`` exclusively, so line numbers and diffs are stable
        across platforms.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


def indent(text: str, prefix: str = "  ") -> str:
    """Prefix every non-empty line of ``text``.

    Args:
        text: Text to indent.
        prefix: String to prepend.

    Returns:
        The indented text, leaving blank lines untouched.
    """
    return "\n".join(f"{prefix}{line}" if line.strip() else line for line in text.splitlines())
