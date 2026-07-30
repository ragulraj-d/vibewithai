# 13. AI-generated code is never executed

**Status:** Accepted · **Since:** 1.0.0

**Decision.** No `exec`, no `eval`, no `__import__` anywhere in the source tree,
enforced by a test.

**Why.** It is the one guarantee that cannot be partially true. A test at
grep level is crude, but it is the level at which this is actually checkable, and
it means any future dynamic execution has to survive review.
