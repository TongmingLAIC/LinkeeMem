#!/usr/bin/env bash
# Start LinKeeMem HTTP. Logs go to stderr.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
RUNNER="${SCRIPT_DIR}/run_http.py"

if [[ -n "${LINKEE_PYTHON:-}" && -x "${LINKEE_PYTHON}" ]]; then
  exec "${LINKEE_PYTHON}" "${RUNNER}"
fi
if [[ -x "${ROOT}/.venv/bin/python" ]]; then
  exec "${ROOT}/.venv/bin/python" "${RUNNER}"
fi
if command -v python3 >/dev/null 2>&1; then
  exec python3 "${RUNNER}"
fi
exec python "${RUNNER}"
