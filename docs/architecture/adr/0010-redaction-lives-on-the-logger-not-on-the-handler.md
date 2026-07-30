# 10. Redaction lives on the logger, not on the handler

**Status:** Accepted · **Since:** 1.0.0

**Decision.** `get_logger()` attaches a `RedactingFilter` to every logger the
library creates.

**Why.** A filter on our own handler protects only our own output. Most
applications configure their own logging, and records propagating to their
handlers arrived unredacted. A logger's filters run inside `Logger.handle`,
before the record reaches any handler at all.

**This was a real bug**, found by writing a test for a claim SECURITY.md already
made. Every guarantee in that document now has a test named after it.
