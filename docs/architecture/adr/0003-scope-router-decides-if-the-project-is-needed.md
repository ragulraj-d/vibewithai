# 3. The scope router decides whether the project is needed at all

**Status:** Accepted · **Since:** 1.0.0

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
