# 14. The event bus serves progress and telemetry from one stream

**Status:** Accepted · **Since:** 1.0.0

**Decision.** One `EventBus`. The terminal progress display and any telemetry
sink are both subscribers.

**Why.** Two streams drift. A progress indicator that shows a stage the telemetry
never records is a bug nobody notices until they are debugging from logs.

**Redaction happens in the bus**, before dispatch, so a third-party sink cannot
receive a credential. **A sink that raises is disabled, not propagated** — losing
telemetry is a nuisance; losing the analysis because a dashboard was down is not.
