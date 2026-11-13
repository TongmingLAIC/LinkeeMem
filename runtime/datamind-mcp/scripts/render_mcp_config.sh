#!/usr/bin/env bash
# Regenerate integrations/mcp.json for this operating system.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
RENDERER="${SCRIPT_DIR}/render_mcp_config.py"
if [[ -x "${ROOT}/.venv/bin/python" ]]; then
  exec "${ROOT}/.venv/bin/python" "${RENDERER}"
fi
exec python3 "${RENDERER}"
