# 17. Golden files pin output, but not the clock

**Status:** Accepted · **Since:** 1.0.0

**Decision.** Rendered reports are compared against checked-in golden files with
timestamps and versions normalised out.

**Why.** JSON keys and report structures are contracts no type checker sees. The
failure message asks whether the change is breaking rather than explaining how to
regenerate — regenerating is the easy part and the wrong first question.
