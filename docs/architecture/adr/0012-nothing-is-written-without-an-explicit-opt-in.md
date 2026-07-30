# 12. Nothing is written without an explicit opt-in

**Status:** Accepted · **Since:** 1.0.0

**Decision.** Generated artifacts are returned as data. Writing requires
`apply=True`, goes through `safe_write`, and refuses any path outside the
project root.

**Why.** The blast radius of a wrong AI suggestion should be a diff you did not
apply, not a file you have to recover. Path containment specifically blocks
traversal through a model-supplied path, which is untrusted input by definition.

**Existing files are backed up before replacement, and writes are atomic** —
temp file, `fsync`, `os.replace` — so an interrupted run cannot truncate source.
