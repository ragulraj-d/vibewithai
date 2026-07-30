# Release notes

## 0.1.0

Initial beta release with configuration and credential safety, multi-provider
authentication and fallback, local scanner and analysis pipeline, task-based
commands, report renderers, CLI diagnostics, a plugin extension facade, and
Git-diff-only scanning for pull requests.

Release artifacts are built and checked on tags. Publishing uses GitHub Actions
trusted publishing (OIDC); no PyPI API token is stored in the repository.
