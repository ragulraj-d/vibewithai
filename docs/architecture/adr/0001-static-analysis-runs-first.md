# 1. Static analysis runs first, and the model may not run at all

**Status:** Accepted · **Since:** 1.0.0

**Decision.** Every command scans and analyses locally before considering an AI
provider. `check`, the flagship command, does not call a provider at all.

**Why.** Most questions about code have deterministic answers. An unused import
is an unused import; asking a model costs money, adds latency, and produces a
less reliable answer than `ruff` does in a millisecond. AI is reserved for
questions that genuinely need reasoning — is this logic correct, is this error
actually reachable — where no local tool can help.

**Consequence.** `vibewithai check` is free and instant on an unchanged project,
so it can live in a pre-commit hook. `review` is the AI-backed counterpart for
when you want judgement rather than rules.

**Rejected.** Making `check` AI-backed by default. It is the most-used entry
point; putting a per-run cost on it would make the tool something people run
occasionally rather than continuously.
