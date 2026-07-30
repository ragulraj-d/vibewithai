# 5. Streamed usage is estimated, and labelled as estimated

**Status:** Accepted · **Since:** 1.0.0

**Decision.** Most providers report no token usage when streaming. Usage is
estimated from the text, and the result carries `usage_estimated` plus a warning.

**Why.** A cost derived from a guess must not look like a measurement. The
alternative — reporting zero, or omitting cost — is worse: zero is a lie, and
absence is indistinguishable from a free call.
