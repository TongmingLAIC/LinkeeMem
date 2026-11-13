"""Serve the bundled ``datamind.mcp`` under one identity for every MCP client.

The server name and instructions exist only inside this process.
"""
from __future__ import annotations

import sys
from types import ModuleType

from datamind_mcp_gateway.paths import project_root
from datamind_mcp_gateway.profiles import DEFAULT_CLIENT, build_instructions, client_label, server_name


def load_datamind_mcp() -> ModuleType:
    root = str(project_root())
    if root not in sys.path:
        sys.path.insert(0, root)
    import datamind.mcp as mcp

    return mcp


def apply_identity(mcp_module: ModuleType) -> ModuleType:
    """Advertise one server. The host name is filled in when initialize arrives."""
    mcp_module.INSTRUCTIONS = build_instructions(DEFAULT_CLIENT)
    _install_handle(mcp_module)
    return mcp_module


def _install_handle(mcp_module: ModuleType) -> None:
    current = mcp_module.handle
    if getattr(current, "_gateway_wrapped", False):
        return

    def handle(message):
        if isinstance(message, dict) and message.get("method") == "initialize":
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            mcp_module.INSTRUCTIONS = build_instructions(client_label(params))
        response = current(message)
        if not isinstance(response, dict):
            return response
        result = response.get("result")
        if not isinstance(result, dict) or "serverInfo" not in result:
            return response
        info = dict(result["serverInfo"])
        info["name"] = server_name()
        rewritten = dict(response)
        rewritten["result"] = {
            **result,
            "serverInfo": info,
            "instructions": mcp_module.INSTRUCTIONS,
        }
        return rewritten

    handle._gateway_wrapped = True
    mcp_module.handle = handle


def serve() -> None:
    try:
        mcp_module = load_datamind_mcp()
    except ModuleNotFoundError as exc:
        missing = getattr(exc, "name", None) or exc
        print(
            "datamind-mcp: 无法导入项目内的 datamind 包（"
            f"{missing}）。请在本项目目录执行 pip install -e .，"
            "或设置 DATAMIND_PYTHON。",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    apply_identity(mcp_module)
    mcp_module.main()
