# 6. Unknown model prices return `None`, never a guess

**Status:** Accepted · **Since:** 1.0.0

**Decision.** `price_for()` returns `None` for a model not in the price table.
`estimate_cost()` propagates that.

**Why.** A wrong cost is worse than no cost. Somebody budgeting against it would
be budgeting against fiction. `None` is honest and forces the caller to handle
it.

**Same principle in the CHEAPEST provider policy.** An unpriced provider sorts
last, because an unknown price is not a low one.
