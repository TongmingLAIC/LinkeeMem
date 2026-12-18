"""知识库的并发写入、跨请求可见性和缓存一致性。"""
from __future__ import annotations

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from test_compat_legacy import DataSettings, build_app, environment
from linkeemem.engine.plane_cache import kb_generation


class KBGenerationTests(unittest.TestCase):
    def test_mixed_reads_writes_and_deletion(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch.dict(os.environ, environment(Path(tmp)), clear=True), \
                patch.dict(DataSettings.model_config, env_file=None):
            app = build_app()
            barrier = Barrier(32, timeout=30)
            try:
                op = app.call_tool("operation_begin", {"mode": "write", "pin_workspace": False})["operation_id"]

                def call(name: str, **args: str) -> dict:
                    result = app.call_tool(name, {"operation_id": op, **args})
                    for receipt in result.get("results", []):
                        self.assertNotEqual(receipt.get("status"), "failed", receipt)
                    return result

                def search(q: str) -> list[str]:
                    return [r["text"] for r in call("kb_search", query=q)["results"]]

                call("kb_add_text", source="seed.md", text="sentinel")
                self.assertEqual(search("sentinel"), ["sentinel"])

                def mixed(i: int) -> None:
                    barrier.wait()
                    if i % 2:
                        call("kb_add_text", text=f"ticket{i}", source=f"ticket{i}.md")
                    else:
                        self.assertEqual(search("sentinel"), ["sentinel"])

                with ThreadPoolExecutor(32) as pool:
                    list(pool.map(mixed, range(32)))
                self.assertEqual(kb_generation(Path(tmp) / "memory/storage/shared"), 17)
                self.assertEqual(search("ticket31"), ["ticket31"])
                with patch.dict(os.environ, LINKEE_PLANE_CACHE="0"):
                    self.assertEqual(search("ticket31"), ["ticket31"])
                path = Path(tmp) / "memory/data/profiles/shared/notes/ticket31.md"
                call("kb_delete_file", path=str(path))
                self.assertEqual(search("ticket31"), [])
                call("operation_close")
            finally:
                app.evolution.close()
