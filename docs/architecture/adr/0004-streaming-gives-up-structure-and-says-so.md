# 4. Streaming gives up structure, and says so

**Status:** Accepted · **Since:** 1.0.0

**Decision.** Only prose tasks stream. A streamed answer is Markdown and carries
no findings. Asking a structured task to stream is refused, with the
non-streaming alternative named.

**Why.** A half-received JSON object cannot be displayed. Streaming and structure
are mutually exclusive at the wire level, so the choice is between refusing
clearly and degrading silently.

**Failover stops after the first chunk.** `_start` pulls one chunk inside the
auth manager's retry loop, which proves the provider works. After text has
reached the developer, switching providers would replay content they have
already read — a visible loss is better than silent duplication.
