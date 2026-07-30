"""Entry point for ``python -m vibewithai.cli``.

A package needs this where a module did not: ``python -m pkg`` executes
``pkg.__main__``, not ``pkg.__init__``.
"""

from __future__ import annotations

from vibewithai.cli import main

if __name__ == "__main__":
    main()
