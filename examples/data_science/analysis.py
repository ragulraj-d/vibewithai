"""Dependency-free data-analysis example."""

from statistics import mean


def average(values: list[float]) -> float:
    """Return the arithmetic mean of a non-empty data series."""
    return mean(values)


if __name__ == "__main__":
    print(average([1.0, 2.0, 3.0]))  # noqa: T201
