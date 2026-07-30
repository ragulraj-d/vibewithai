## What this changes

<!-- One or two sentences. What behaviour is different afterwards? -->

## Why

<!-- The problem, not the patch. If it fixes an issue, link it. -->

## Checklist

- [ ] `./scripts/ci-local.sh` passes (lint, format, types, security scan, tests)
- [ ] New behaviour has tests that fail without the change
- [ ] Public API changes are reflected in `docs/api-reference.md`
- [ ] A non-obvious design choice is recorded in `DECISIONS.md`

## Output shape

<!--
Golden tests under tests/golden/ pin every rendered format. If one failed, say
whether the change is breaking for anyone parsing that output, and why it
belongs in this release.
-->

- [ ] No golden file changed, **or** the change is described above
