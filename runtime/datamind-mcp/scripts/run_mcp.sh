#!/usr/bin/env bash
# Start the bundled MCP server. Stdout is reserved for JSON-RPC.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
RUNNER="${SCRIPT_DIR}/run_mcp.py"

if [[ -n "${DATAMIND_PYTHON:-}" && -x "${DATAMIND_PYTHON}" ]]; then
  exec "${DATAMIND_PYTHON}" "${RUNNER}"
fi
if [[ -x "${ROOT}/.venv/bin/python" ]]; then
  exec "${ROOT}/.venv/bin/python" "${RUNNER}"
fi
if command -v python3 >/dev/null 2>&1; then
  exec python3 "${RUNNER}"
fi
exec python "${RUNNER}"
