# Design decisions

Why this library is shaped the way it is. Each entry records a choice that has a
credible alternative — if there was only one sensible option, it is not here.

Read this before proposing a change to the architecture. Most of these were
arrived at by trying the other thing first.

---

## 1. Static analysis runs first, and the model may not run at all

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

---

## 2. Capabilities are data, not branches

**Decision.** Tasks declare what they support as a `Capabilities` set. The engine
reads that set. Nothing in the engine mentions a command by name.

**Why.** The alternative — `if name == "check": ...` — means every new command is
an engine change, and every engine change risks every command. Twenty commands
sharing one pipeline only works if the pipeline cannot tell them apart.

**Consequence.** A plugin can add a command without touching the engine, because
a command *is* its declaration. `capabilities.supports_streaming` decides whether
streaming is allowed; `capabilities.needs_ai` decides whether a provider is
consulted.

---

## 3. The scope router decides whether the project is needed at all

**Decision.** Before scanning anything, a three-tier router classifies the
request as GENERAL, PROJECT, FILE or DIFF.

**Why.** "What is a Python decorator?" needs no repository. Scanning one to
answer it wastes seconds and sends the user's code to a provider for no reason.

**Why *scope*, not *intent*.** A reviewer suggested an "intent router". Intent is
already explicit — the user called `review()` rather than `explain()`. What
varies, and what nobody states, is *how much of the project the question is
about*. Routing the thing that is already known would be routing nothing.

**Ambiguity resolves to PROJECT.** The failure modes are asymmetric: answering a
project question without the project produces a confidently wrong answer, while
scanning for a general question wastes a few hundred milliseconds.

---

## 4. Streaming gives up structure, and says so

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

---

## 5. Streamed usage is estimated, and labelled as estimated

**Decision.** Most providers report no token usage when streaming. Usage is
estimated from the text, and the result carries `usage_estimated` plus a warning.

**Why.** A cost derived from a guess must not look like a measurement. The
alternative — reporting zero, or omitting cost — is worse: zero is a lie, and
absence is indistinguishable from a free call.

---

## 6. Unknown model prices return `None`, never a guess

**Decision.** `price_for()` returns `None` for a model not in the price table.
`estimate_cost()` propagates that.

**Why.** A wrong cost is worse than no cost. Somebody budgeting against it would
be budgeting against fiction. `None` is honest and forces the caller to handle
it.

**Same principle in the CHEAPEST provider policy.** An unpriced provider sorts
last, because an unknown price is not a low one.

---

## 7. Built-in analyzers are opt-in; plugin analyzers are opt-out

**Decision.** `analysis.analyzers` lists built-ins to run. A plugin analyzer runs
by default and is silenced through `analysis.disable`.

**Why.** Installing a plugin is already an explicit act. Requiring its name to
also appear in config is a second step everyone forgets, and the symptom is an
analyzer that silently does nothing — the worst failure mode available, because
nothing errors.

**Discovery happens on first analysis, not at import.** `import vibewithai` must
stay side-effect free and under 100 ms; scanning entry points is neither. But
leaving discovery to the caller makes the entry-point group decorative.

---

## 8. Context ranking is question-aware, and containment is bidirectional

**Decision.** For a project-wide question, modules are scored against the
question — filename, symbols, package — with size as the fallback.

**Why.** This ranking *is* the answer quality for a project-wide question: the
model cannot reason about a file that was never sent. Ranking by size alone put
a question about authentication in competition with whichever file was biggest.

**Both directions matter.** Developers ask about "authentication" and the file is
`auth.py`; they ask about "auth" and the class is `TokenAuthenticator`. A
one-directional substring check misses half the matches, and the half it misses
is the common one — questions use full words, code uses abbreviations.

---

## 9. Impossible line numbers are cleared, but the finding survives

**Decision.** A finding pointing past the end of its file has its line removed
and gains a `line-unverified` tag. The title and detail are kept.

**Why.** A line number the file does not have sends the developer somewhere that
does not exist, and they stop trusting every other finding in the report. But
the *claim* is usually still correct — the model identified a real problem and
guessed at where. Discarding the whole finding throws away the useful part.

---

## 10. Redaction lives on the logger, not on the handler

**Decision.** `get_logger()` attaches a `RedactingFilter` to every logger the
library creates.

**Why.** A filter on our own handler protects only our own output. Most
applications configure their own logging, and records propagating to their
handlers arrived unredacted. A logger's filters run inside `Logger.handle`,
before the record reaches any handler at all.

**This was a real bug**, found by writing a test for a claim SECURITY.md already
made. Every guarantee in that document now has a test named after it.

---

## 11. Failures are returned, not raised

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

---

## 12. Nothing is written without an explicit opt-in

**Decision.** Generated artifacts are returned as data. Writing requires
`apply=True`, goes through `safe_write`, and refuses any path outside the
project root.

**Why.** The blast radius of a wrong AI suggestion should be a diff you did not
apply, not a file you have to recover. Path containment specifically blocks
traversal through a model-supplied path, which is untrusted input by definition.

**Existing files are backed up before replacement, and writes are atomic** —
temp file, `fsync`, `os.replace` — so an interrupted run cannot truncate source.

---

## 13. AI-generated code is never executed

**Decision.** No `exec`, no `eval`, no `__import__` anywhere in the source tree,
enforced by a test.

**Why.** It is the one guarantee that cannot be partially true. A test at
grep level is crude, but it is the level at which this is actually checkable, and
it means any future dynamic execution has to survive review.

---

## 14. The event bus serves progress and telemetry from one stream

**Decision.** One `EventBus`. The terminal progress display and any telemetry
sink are both subscribers.

**Why.** Two streams drift. A progress indicator that shows a stage the telemetry
never records is a bug nobody notices until they are debugging from logs.

**Redaction happens in the bus**, before dispatch, so a third-party sink cannot
receive a credential. **A sink that raises is disabled, not propagated** — losing
telemetry is a nuisance; losing the analysis because a dashboard was down is not.

---

## 15. Circuit breakers, not permanent exclusion

**Decision.** A failing provider is skipped for a cooldown, then probed once.

**Why.** The earlier rule marked a rate-limited provider dead for the process.
Rate limits expire; treating them as permanent meant a long-running session never
recovered its preferred provider. Repeated failures are still worth acting on —
a provider that just rejected five calls will reject the sixth, and trying it
spends the user's latency budget to learn nothing.

---

## 16. Lazy imports at the package root

**Decision.** `__getattr__` (PEP 562) resolves public names on first access.
Import cost is ~2 ms against a 100 ms budget, enforced by a test.

**Why.** The SDK sits in pre-commit hooks and editor plugins, where import cost
is paid on every invocation. Eagerly importing `httpx`, `rich` and `typer` would
cost ~200 ms for a call that may only need `Severity`.

**The trap this creates.** A submodule named after a public function shadows it:
`from .stream import ...` rebinds `stream` to the module. It happened; there is
now a test asserting no exported name resolves to a module.

---

## 17. Golden files pin output, but not the clock

**Decision.** Rendered reports are compared against checked-in golden files with
timestamps and versions normalised out.

**Why.** JSON keys and report structures are contracts no type checker sees. The
failure message asks whether the change is breaking rather than explaining how to
regenerate — regenerating is the easy part and the wrong first question.

---

## Deferred

**Background file watcher.** A daemon re-analysing on save is genuinely useful
and genuinely a different product: it needs process supervision, resource limits
and a shutdown story. It belongs behind an explicit `vibewithai watch` command,
not inside a library import.

**MCP server.** Worth doing, but the protocol is moving quickly. Committing to a
surface now means either breaking it or carrying it. Deferred until the
specification settles.

**Semantic (embedding-based) context ranking.** The lexical ranking here is
cheap, deterministic and explainable. Embeddings would rank better on paraphrased
questions, at the cost of a model call, an index to invalidate, and answers that
cannot be explained to the person asking why a file was included.
