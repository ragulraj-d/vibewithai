# 7. Built-in analyzers are opt-in; plugin analyzers are opt-out

**Status:** Accepted · **Since:** 1.0.0

**Decision.** `analysis.analyzers` lists built-ins to run. A plugin analyzer runs
by default and is silenced through `analysis.disable`.

**Why.** Installing a plugin is already an explicit act. Requiring its name to
also appear in config is a second step everyone forgets, and the symptom is an
analyzer that silently does nothing — the worst failure mode available, because
nothing errors.

**Discovery happens on first analysis, not at import.** `import vibewithai` must
stay side-effect free and under 100 ms; scanning entry points is neither. But
leaving discovery to the caller makes the entry-point group decorative.
