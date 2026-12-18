"""进程缓存只复用只读快照；跨线程、外部写入与开关行为。"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from linkeemem.engine.capabilities.graph.providers.networkx_store import NetworkXGraphStore
from linkeemem.engine.capabilities.hooks import audit
from linkeemem.engine.capabilities.kb.providers.hybrid_retriever import HybridRetriever
from linkeemem.engine.capabilities.kb.providers.keyword_store import KeywordStore
from linkeemem.engine.core.protocols import GraphTriple
from linkeemem.engine.plane_cache import PlaneCache
from linkeemem.request_trace import Trace, current_trace


class PlaneCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LINKEE_PLANE_CACHE="1"))

    def test_ttl_lru_and_switch(self) -> None:
        cache = PlaneCache(capacity=2)
        with patch("time.monotonic", return_value=0) as now:
            for n in range(3):
                cache.put("graph", (n,), 1, n)
            self.assertIsNone(cache.get("graph", (0,), 1))
            self.assertEqual(cache.get("graph", (2,), 1), 2)
            self.assertIsNone(cache.get("graph", (2,), 2))
            with patch.dict(os.environ, LINKEE_PLANE_CACHE="0"):
                self.assertEqual(cache.get_or_build("graph", (2,), 1, lambda: 5), 5)
            now.return_value = 601
            self.assertIsNone(cache.get("graph", (2,), 1))

    def test_reopened_collection_skips_index_span(self) -> None:
        store = KeywordStore(persist_dir=self.root / "keyword", collection_name="example")
        asyncio.run(store.add(["a"], ["launch"]))
        for cold in (True, False):
            trace = Trace("kb_search", "shared", "test")
            token = current_trace.set(trace)
            try:
                retriever = HybridRetriever(vector_store=store, embedding=None)
                self.assertEqual(asyncio.run(retriever.aretrieve("launch"))[0].id, "a")
                self.assertEqual("kb.keyword_index" in {s["name"] for s in trace.spans}, cold)
            finally:
                current_trace.reset(token)

    def test_external_graph_and_isolated_mutations(self) -> None:
        path = self.root / "graph.json"
        path.write_text('{"nodes":[{"id":"a"}]}', encoding="utf-8")
        a = NetworkXGraphStore(persist_path=path)
        b = NetworkXGraphStore(persist_path=path)
        self.assertIs(a._g, b._g)
        asyncio.run(a.upsert_triples([GraphTriple(subject="a", relation="knows", object="b")]))
        self.assertEqual(b.stats()["edges"], 0)
        path.write_text(json.dumps({"nodes": [{"id": "external"}, {"id": "replacement"}]}), encoding="utf-8")
        self.assertEqual(NetworkXGraphStore(persist_path=path).stats(), {"nodes": 2, "edges": 0})

    def test_32_concurrent_audit_appenders_keep_the_chain(self) -> None:
        path = self.root / "audit.jsonl"

        def append(n: int) -> None:
            asyncio.run(audit.AuditLogHook(path)._append({"n": n}))

        with patch.object(audit, "_load_tail_hash", wraps=audit._load_tail_hash) as read:
            with ThreadPoolExecutor(32) as pool:
                list(pool.map(append, range(32)))
            self.assertEqual(read.call_count, 1)
        self.assertEqual(audit.verify_audit_log(path), (True, None, 32))
