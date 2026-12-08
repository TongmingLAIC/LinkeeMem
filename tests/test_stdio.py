"""官方 SDK 客户端同时走新协议和旧握手。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

import anyio
from mcp import Client, Implementation, StdioServerParameters
from mcp.types.version import LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = {"auto": LATEST_MODERN_VERSION, "legacy": LATEST_HANDSHAKE_VERSION}


class StdioTests(unittest.TestCase):
    def test_shared_memory_over_both_protocols(self):
        for mode, version in VERSIONS.items():
            with self.subTest(mode=mode):
                self._run(mode, version, [str(ROOT / "scripts" / "run_mcp.py")], self._check_memory)

    def test_engine_keeps_its_direct_tool_interface(self):
        for mode, version in VERSIONS.items():
            with self.subTest(mode=mode):
                self._run(mode, version, ["-m", "linkeemem.engine.mcp"], self._check_engine)

    def _run(self, mode, version, args, check):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            params = StdioServerParameters(
                command=sys.executable,
                args=args,
                cwd=root,
                env={
                    **os.environ,
                    "PYTHONPATH": str(ROOT / "src"),
                    "LINKEE_PROFILE": "shared",
                    "LINKEE_DATA_ROOT": str(root / "memory"),
                    "SKILL_EVOLUTION_DATA_DIR": str(root / "evolution"),
                    # 这里只测协议握手；stdio 进程顺带开的本机页面在 test_local_console.py 里测。
                    "LINKEE_LOCAL_CONSOLE": "0",
                },
            )

            async def exercise():
                with anyio.fail_after(60):
                    async with Client(
                        params, mode=mode, client_info=Implementation(name="StdioTest", version="1")
                    ) as client:
                        self.assertEqual(client.protocol_version, version)
                        await check(client)

            anyio.run(exercise)

    async def _check_memory(self, client):
        tools = await client.list_tools()
        self.assertEqual(client.server_info.name, "linkeemem")
        self.assertIn("memory_save", {tool.name for tool in tools.tools})
        saved = await client.call_tool("memory_save", {"content": "protocol migration smoke test"})
        self.assertFalse(saved.is_error, saved.content)
        recalled = await client.call_tool("memory_recall", {"query": "protocol migration smoke test"})
        self.assertFalse(recalled.is_error, recalled.content)
        hits = recalled.structured_content["results"]
        self.assertTrue(
            any(hit["content"] == "protocol migration smoke test" and hit["agent"] == "StdioTest" for hit in hits)
        )

    async def _check_engine(self, client):
        tools = await client.list_tools()
        self.assertEqual(client.server_info.name, "linkeemem-context")
        self.assertIn("lk_operation_begin", {tool.name for tool in tools.tools})
        opened = await client.call_tool("lk_operation_begin", {"mode": "read", "pin_workspace": False})
        self.assertFalse(opened.is_error, opened.content)
        closed = await client.call_tool(
            "lk_operation_close", {"operation_id": opened.structured_content["operation_id"]}
        )
        self.assertFalse(closed.is_error, closed.content)
        self.assertTrue(closed.structured_content["closed"])
