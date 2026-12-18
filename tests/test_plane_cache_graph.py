"""图谱写回与设备投影共用文件锁。"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from linkeemem.device import DeviceContext, _project_device_to_graph
from linkeemem.engine.capabilities.graph.providers.networkx_store import NetworkXGraphStore
from linkeemem.engine.core.protocols import GraphTriple
from test_compat_legacy import DataSettings, build_app, environment


class GraphWriterTests(unittest.TestCase):
    def test_device_projection_and_triple_write(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch.dict(os.environ, environment(Path(tmp)), clear=True), \
                patch.dict(DataSettings.model_config, env_file=None):
            app = build_app()
            try:
                gate = Barrier(2, timeout=20)
                op = app.call_tool("operation_begin", {"mode": "write", "pin_workspace": False})["operation_id"]

                def register() -> None:
                    gate.wait()
                    self.assertTrue(_project_device_to_graph(
                        profile="shared", device=DeviceContext(id="demo", type="pc"),
                        owner_person="alice", agents=["assistant"], layer="member",
                    ))

                def write() -> None:
                    gate.wait()
                    result = app.call_tool("graph_upsert_triples", {
                        "operation_id": op, "triples": [{"subject": "alice", "relation": "owns", "object": "test"}],
                    })
                    self.assertNotEqual(result["results"][0]["status"], "failed")

                with ThreadPoolExecutor(2) as pool:
                    jobs = [pool.submit(register), pool.submit(write)]
                    for job in jobs:
                        job.result(timeout=30)
                app.call_tool("operation_close", {"operation_id": op})
                path = Path(tmp) / "memory/storage/shared/graph.json"
                edges = json.loads(path.read_bytes())["edges"]
                self.assertTrue({"uses_device", "runs_on", "owns"} <= {edge["rel"] for edge in edges})
            finally:
                app.evolution.close()

    def test_stale_writer_preserves_new_edges_and_removals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "graph.json"
            seed = NetworkXGraphStore(persist_path=path)
            asyncio.run(seed.upsert_triples([GraphTriple(subject="a", relation="knows", object="b")]))
            asyncio.run(seed.persist())
            first = NetworkXGraphStore(persist_path=path)
            second = NetworkXGraphStore(persist_path=path)
            asyncio.run(first.reset())
            asyncio.run(first.upsert_triples([GraphTriple(subject="c", relation="likes", object="d")]))
            asyncio.run(first.persist())
            asyncio.run(second.upsert_triples([GraphTriple(subject="e", relation="visits", object="f")]))
            asyncio.run(second.persist())
            self.assertEqual(NetworkXGraphStore(persist_path=path).schema()["relations"], {"likes": 1, "visits": 1})
