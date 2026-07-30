"""The test suite.

Four kinds, kept apart because they fail for different reasons:

* ``unit`` mirrors ``src/vibewithai`` — one package per source package.
* ``integration`` wires several subsystems together.
* ``contract`` pins the shapes callers build against; a failure here is a
  release decision, not a bug fix.
* ``quality`` covers properties of the whole: layering, performance budgets
  and the guarantees in SECURITY.md."""
