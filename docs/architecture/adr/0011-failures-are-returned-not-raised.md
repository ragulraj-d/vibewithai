# 11. Failures are returned, not raised

**Status:** Accepted · **Since:** 1.0.0

**Decision.** Command functions return an errored `CommandResult` rather than
raising. `result.error` carries the code, message and remediation.

**Why.** A caller checking twenty commands should not need twenty `try` blocks,
and a CI script wants an exit code rather than a traceback. Configuration errors
and validation errors still raise, because those are programmer errors, not
outcomes.

**`ok` excludes only `ERROR`.** A failed quality gate is a completed run with a
verdict, not a failure to run. The GitHub annotation renderer keys on
`exit_code` instead, because there the distinction that matters is whether the
build should go red.
