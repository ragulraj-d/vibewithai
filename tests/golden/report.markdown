## ❌ `vibewithai check`

3 issues found across 2 files.

**Status:** failed · **Score:** 68/100 · **Time:** 1.23s · **Provider:** openai (gpt-4o-mini) · **Source:** none

### Findings (3)

1 low · 1 medium · 1 critical

| Severity | Location | Issue |
|---|---|---|
| critical | `src/auth.py:41` | Hardcoded credential |
| medium | `src/auth.py:88` | Error is swallowed |
| low | `src/app.py:3` | Unused import |

### Suggestions

- **Extract token parsing** (medium effort) — It is duplicated in three call sites.

### Warnings

- Some related files were omitted to stay within the context budget.
