# Architecture decision records

One file per choice that had a credible alternative. If there was only one
sensible option, it is not here.

Read these before proposing a change to the architecture — most were arrived
at by trying the other thing first, and that is the part the code cannot tell
you.

| # | Decision | Status |
|---|---|---|
| 1 | [Static analysis runs first, and the model may not run at all](0001-static-analysis-runs-first.md) | Accepted |
| 2 | [Capabilities are data, not branches](0002-capabilities-are-data-not-branches.md) | Accepted |
| 3 | [The scope router decides whether the project is needed at all](0003-scope-router-decides-if-the-project-is-needed.md) | Accepted |
| 4 | [Streaming gives up structure, and says so](0004-streaming-gives-up-structure-and-says-so.md) | Accepted |
| 5 | [Streamed usage is estimated, and labelled as estimated](0005-streamed-usage-is-estimated-and-labelled-as-estimated.md) | Accepted |
| 6 | [Unknown model prices return `None`, never a guess](0006-unknown-model-prices-return-none-never-a-guess.md) | Accepted |
| 7 | [Built-in analyzers are opt-in; plugin analyzers are opt-out](0007-built-in-analyzers-are-opt-in-plugin-analyzers-are-opt-out.md) | Accepted |
| 8 | [Context ranking is question-aware, and containment is bidirectional](0008-context-ranking-is-question-aware.md) | Accepted |
| 9 | [Impossible line numbers are cleared, but the finding survives](0009-impossible-line-numbers-are-cleared-but-the-finding-survives.md) | Accepted |
| 10 | [Redaction lives on the logger, not on the handler](0010-redaction-lives-on-the-logger-not-on-the-handler.md) | Accepted |
| 11 | [Failures are returned, not raised](0011-failures-are-returned-not-raised.md) | Accepted |
| 12 | [Nothing is written without an explicit opt-in](0012-nothing-is-written-without-an-explicit-opt-in.md) | Accepted |
| 13 | [AI-generated code is never executed](0013-ai-generated-code-is-never-executed.md) | Accepted |
| 14 | [The event bus serves progress and telemetry from one stream](0014-one-event-stream-for-progress-and-telemetry.md) | Accepted |
| 15 | [Circuit breakers, not permanent exclusion](0015-circuit-breakers-not-permanent-exclusion.md) | Accepted |
| 16 | [Lazy imports at the package root](0016-lazy-imports-at-the-package-root.md) | Accepted |
| 17 | [Golden files pin output, but not the clock](0017-golden-files-pin-output-but-not-the-clock.md) | Accepted |

See also [deferred.md](../deferred.md) for what was considered and not done.

## Adding one

Copy the shape of an existing record: the decision, *why*, what it costs, and
what was rejected. A record that only states the decision is a comment in a
worse place.

A record is never edited once accepted. Supersede it with a new one and mark
the old `Superseded by NNNN` — the history of a decision is the useful part.
