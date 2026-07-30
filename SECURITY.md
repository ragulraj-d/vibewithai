# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x | ✅ |

Until 1.0, security fixes land on the latest minor release only.

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report privately via GitHub's [private vulnerability
reporting](https://github.com/ragulraj-d/vibewithai/security/advisories/new).

Please include:

- A description of the issue and its impact
- Steps to reproduce, or a proof of concept
- Affected version(s) and platform
- Any suggested mitigation

**What to expect:** acknowledgement within 3 working days, an initial assessment
within 10 working days, and coordinated disclosure once a fix is available. We
will credit you in the advisory unless you prefer otherwise.

## Security model

### What this library protects

**Credential confidentiality.** API keys are wrapped in `Secret`, which masks
itself in `str()`, `repr()`, `__format__` (so f-strings are safe) and refuses to
be pickled. The plaintext is reachable only via an explicit `.reveal()` call.
A redaction filter is attached to every logger this library creates, so a record
is scrubbed inside `Logger.handle` — before it reaches *any* handler, including
ones your application configured. Even a careless
`logger.debug("headers=%s", headers)` cannot leak a key, and the protection does
not depend on you calling `configure_logging`. The event bus redacts on the same
principle: a telemetry sink never sees a credential.

**No credentials in version control.** Credentials are read only from environment
variables and the user-level credential store. The project configuration loader
does not consult credential keys at all, so a key cannot be committed by
accident. The credential file is written with `0600` inside a `0700` directory,
and the library warns if those permissions loosen.

**No implicit code execution.** AI-generated code is *never* executed,
`eval`-ed, `exec`-ed or imported. It is returned to the caller as data.

**No implicit writes.** Any command that would modify the workspace raises
`ConfirmationRequiredError` unless the caller explicitly opts in, and existing
files are snapshotted before replacement. Every destination path is verified to
resolve inside the project root, which blocks path traversal via AI- or
user-supplied paths.

**Atomic writes.** Files are written to a temporary file, `fsync`-ed, then
atomically renamed, so an interrupted run cannot truncate a source file.

**Input validation.** Provider names, API key shapes and all configuration values
are validated before use. Malformed input fails fast with a clear message rather
than reaching a network client or the filesystem.

### What it does not protect against

- **A local attacker running as your user.** The credential file is protected by
  filesystem permissions, not encryption. Anyone able to run code as you can read
  it, and can equally read your shell history and environment. For stronger
  isolation, keep keys in an OS keychain or secret manager and expose them
  through `VIBEWITHAI_<PROVIDER>_API_KEY`, which takes precedence over the file.
- **Your source code reaching a third party.** Any AI command sends a bounded,
  relevant slice of your code to the configured provider. This is the library's
  purpose, but it is a data-egress decision only you can make. Use `offline=True`
  to restrict operation to local static analysis, and review your provider's data
  retention terms before enabling AI features on proprietary code.
- **Provider-side compromise.** We cannot vouch for the security of third-party
  AI services.
- **Correctness of AI output.** Suggestions are probabilistic. Review every
  proposed change before applying it, particularly security-relevant fixes.
  Findings carry a `confidence` score and a `source` field so AI output is always
  distinguishable from deterministic static analysis.

### How these guarantees are kept

Every claim on this page has a corresponding test in
`tests/unit/test_security_guarantees.py`, named after the claim. A documented
guarantee that nothing enforces holds only until someone refactors past it, and
the person who discovers that would be you, after the fact.

## Hardening recommendations

- Prefer environment variables in CI over the credential file.
- Set `offline = true` for repositories whose source must not leave your network.
- Use a per-project API key with the narrowest available scope so a leak is
  cheap to revoke.
- Review `vibewithai fix` and `vibewithai refactor` diffs before applying, and
  keep a clean working tree so changes are easy to inspect and revert.
- Pin the version in production tooling and review the changelog before upgrading.

## Our own supply chain

- Runtime dependencies are kept minimal and pinned to compatible ranges.
- CI runs Bandit for static security analysis and fails the build on findings.
- Releases are built with `hatchling` from a clean checkout and published from a
  tagged commit.
