"""Small repeatable local benchmarks for release comparisons."""

from __future__ import annotations

import argparse
import statistics
import subprocess
import sys
import time
from pathlib import Path


def _timed(command: list[str], cwd: Path) -> float:
    """Run a command and return elapsed wall-clock seconds."""
    started = time.perf_counter()
    subprocess.run(command, cwd=cwd, check=True, capture_output=True)  # noqa: S603
    return time.perf_counter() - started


def main() -> None:
    """Measure import time and cold versus cached local checks."""
    parser = argparse.ArgumentParser()
    parser.add_argument("path", nargs="?", type=Path, default=Path.cwd())
    args = parser.parse_args()
    root = args.path.resolve()
    imports = [_timed([sys.executable, "-c", "import vibewithai"], root) for _ in range(5)]
    cold = _timed([sys.executable, "-m", "vibewithai.cli", "check", "--offline"], root)
    cached = _timed([sys.executable, "-m", "vibewithai.cli", "check", "--offline"], root)
    print(f"import median: {statistics.median(imports) * 1000:.1f} ms")  # noqa: T201
    print(f"offline check: cold {cold:.3f}s; cached {cached:.3f}s")  # noqa: T201


if __name__ == "__main__":
    main()
