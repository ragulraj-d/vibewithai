# 9. Impossible line numbers are cleared, but the finding survives

**Status:** Accepted · **Since:** 1.0.0

**Decision.** A finding pointing past the end of its file has its line removed
and gains a `line-unverified` tag. The title and detail are kept.

**Why.** A line number the file does not have sends the developer somewhere that
does not exist, and they stop trusting every other finding in the report. But
the *claim* is usually still correct — the model identified a real problem and
guessed at where. Discarding the whole finding throws away the useful part.
