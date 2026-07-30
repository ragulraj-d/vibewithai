# 8. Context ranking is question-aware, and containment is bidirectional

**Status:** Accepted · **Since:** 1.0.0

**Decision.** For a project-wide question, modules are scored against the
question — filename, symbols, package — with size as the fallback.

**Why.** This ranking *is* the answer quality for a project-wide question: the
model cannot reason about a file that was never sent. Ranking by size alone put
a question about authentication in competition with whichever file was biggest.

**Both directions matter.** Developers ask about "authentication" and the file is
`auth.py`; they ask about "auth" and the class is `TokenAuthenticator`. A
one-directional substring check misses half the matches, and the half it misses
is the common one — questions use full words, code uses abbreviations.
