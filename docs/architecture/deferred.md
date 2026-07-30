# Deferred

Things considered and not done, with the reason. Recorded so the same conversation does not happen twice.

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
