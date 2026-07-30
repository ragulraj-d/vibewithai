"""Single source of truth for the package version.

The build backend (``hatchling``) reads :data:`__version__` from this module, so
the version never has to be duplicated between ``pyproject.toml`` and the code.
"""

from __future__ import annotations

__all__ = ["__version__"]

#: Semantic version of the ``vibewithai`` distribution.
__version__ = "1.1.2"
