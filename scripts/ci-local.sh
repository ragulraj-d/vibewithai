#!/usr/bin/env bash
# Run exactly what CI runs, in the same order, so a failure is found here rather
# than on a runner.
#
# CI is the minimum supported Python (3.11), not whatever happens to be on your
# machine. Passing on a newer interpreter proves nothing about 3.11, so this
# script builds a 3.11 environment if one is not already present.
#
# It also exports the environment variables a runner sets, because rendering
# and terminal detection depend on them.
#
#   ./scripts/ci-local.sh            # use ./.venv311, creating it if needed
#   PY=/path/to/python3.11 ./scripts/ci-local.sh
set -uo pipefail

cd "$(dirname "$0")/.."

# The environment a runner has, not the one a developer has. Rich renders
# differently under GITHUB_ACTIONS — it forces colour on, which splits styled
# words across escape sequences — and a v1.0.0 release was blocked by a test
# that passed on every developer machine and failed on all twelve runners.
# Parity means the variables too, not just the commands and the Python version.
export CI=true
export GITHUB_ACTIONS=true

VENV="${VENV:-.venv311}"
PY="${PY:-}"

if [ ! -x "$VENV/bin/python" ]; then
  if [ -z "$PY" ]; then
    if command -v uv >/dev/null 2>&1; then
      echo "creating $VENV with Python 3.11 via uv…"
      uv python install 3.11 >/dev/null
      PY="$(uv python find 3.11)"
    elif command -v python3.11 >/dev/null 2>&1; then
      PY="$(command -v python3.11)"
    else
      echo "error: no Python 3.11 found."
      echo "hint:  pip install uv && uv python install 3.11"
      echo "       or set PY=/path/to/python3.11"
      exit 2
    fi
  fi
  "$PY" -m venv "$VENV"
  "$VENV/bin/pip" install --quiet --upgrade pip
  "$VENV/bin/pip" install --quiet -e ".[dev]"
fi

echo "════ CI parity · $("$VENV/bin/python" -V) ════"
failed=0

step() {
  local name="$1"; shift
  printf "  %-24s" "$name"
  if "$@" >/tmp/ci-local.log 2>&1; then
    echo "PASS"
  else
    echo "FAIL"
    sed 's/^/      /' /tmp/ci-local.log | tail -20
    failed=1
  fi
}

step "ruff check"      "$VENV/bin/ruff" check .
step "black --check"   "$VENV/bin/black" --check .
step "mypy (strict)"   "$VENV/bin/mypy"
step "bandit"          "$VENV/bin/bandit" -c pyproject.toml -r src -ll
step "pytest"          "$VENV/bin/python" -m pytest -q

if [ "$failed" -eq 0 ]; then
  echo "════ all gates pass ════"
else
  echo "════ failures above ════"
fi
exit "$failed"
