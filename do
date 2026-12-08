#!/usr/bin/env bash
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="${REPO_ROOT}/scripts"
CLI_DIR="${SCRIPTS_DIR}/cli"
export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
export PYTHONDONTWRITEBYTECODE=1
unset RUST_LOG
export DO_CALLER_CWD="${PWD}"
export PYTHONPATH="${SCRIPTS_DIR}${PYTHONPATH:+:$PYTHONPATH}"

if [[ ! -x "${CLI_DIR}/.venv/bin/python" ]]; then
    uv sync --project "${CLI_DIR}" --frozen --offline --quiet >/dev/null 2>&1 ||
        uv sync --project "${CLI_DIR}" --frozen --quiet >&2
fi
cd "$REPO_ROOT"
exec uv run --project "${CLI_DIR}" --frozen --no-sync python -B -m cli "$@"
