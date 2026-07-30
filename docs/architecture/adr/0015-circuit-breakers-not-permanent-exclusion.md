# 15. Circuit breakers, not permanent exclusion

**Status:** Accepted · **Since:** 1.0.0

**Decision.** A failing provider is skipped for a cooldown, then probed once.

**Why.** The earlier rule marked a rate-limited provider dead for the process.
Rate limits expire; treating them as permanent meant a long-running session never
recovered its preferred provider. Repeated failures are still worth acting on —
a provider that just rejected five calls will reject the sixth, and trying it
spends the user's latency budget to learn nothing.
