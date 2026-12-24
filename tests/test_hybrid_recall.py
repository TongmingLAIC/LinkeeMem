"""Vector recall fused with keyword recall: paraphrases, thresholds, failures, backfill and wiring."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import threading
import zlib
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore

# Each concept is one dimension; texts sharing a concept are similar, others are orthogonal.
CONCEPTS = [
    ("茶",), ("健身", "运动", "锻炼"), ("发布", "上线"), ("李四",), ("王五",), ("张三",), ("方案",),
]


BUCKETS = 256


def concept_vector(text: str) -> list[float]:
    """Shared concepts make texts similar; a per-text bucket keeps unrelated texts apart."""
    vec = [1.0 if any(word in text for word in words) else 0.0 for words in CONCEPTS]
    buckets = [0.0] * BUCKETS
    buckets[zlib.crc32(text.encode("utf-8")) % BUCKETS] = 0.3
    return vec + buckets


class FakeEmbedder:
    name = "fake"

    def __init__(self, model="concepts-v1", *, fail=False, hang=False):
        self.model = model
        self.dimension = len(CONCEPTS) + BUCKETS
        self.fail = fail
        self.hang = hang
        self.calls = 0

    async def _vectors(self, texts):
        self.calls += 1
        if self.hang:
            await asyncio.sleep(30)
        if self.fail:
            raise RuntimeError("embedding service down")
        return [concept_vector(text) for text in texts]

    async def embed_texts(self, texts):
        return await self._vectors(list(texts))

    async def embed_query(self, query):
        return (await self._vectors([query]))[0]

    async def aclose(self):
        pass


def run(coro):
    return asyncio.run(coro)


class StoreHybridTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self._tmp.name) / "memory.db"
        self.embedder = FakeEmbedder()
        self.store = SQLiteMemoryStore(db_path=self.path, embedding=self.embedder)

    def tearDown(self):
        self._tmp.cleanup()

    def save(self, content, store=None, **meta):
        meta.setdefault("person", "张三")
        return run((store or self.store).save(content, scope="profile", profile="shared", metadata=meta))

    def recall(self, query, store=None, **kwargs):
        kwargs.setdefault("profile", "shared")
        return run((store or self.store).recall(query, **kwargs))

    def keyword_only(self):
        return SQLiteMemoryStore(db_path=self.path)

    def vectors(self):
        with closing(sqlite3.connect(self.path)) as conn:
            return dict(conn.execute("SELECT id, model FROM memory_vec").fetchall())

    def test_paraphrase_is_found_only_with_vectors(self):
        tea = self.save("李四喜欢喝绿茶")
        self.save("王五每周三下午去健身房")
        self.assertEqual(self.recall("李四爱喝什么茶", store=self.keyword_only()), [])
        self.assertEqual([hit.id for hit in self.recall("李四爱喝什么茶")], [tea])

    def test_unrelated_query_still_returns_nothing(self):
        self.save("李四喜欢喝绿茶")
        self.assertEqual(self.recall("明天天气怎么样"), [])

    def test_similarity_threshold_is_configurable(self):
        self.save("李四喜欢喝绿茶")
        with mock.patch.dict(os.environ, {"LINKEE_RECALL_MIN_SIMILARITY": "-1"}):
            self.assertEqual(len(self.recall("明天天气怎么样")), 1)

    def test_found_by_both_ranks_first_and_scores_stay_in_range(self):
        both = self.save("王五每周三下午去健身房")
        vector_only = self.save("周末去运动")
        hits = self.recall("王五什么时候去健身房")
        self.assertEqual(hits[0].id, both)
        self.assertIn(vector_only, [hit.id for hit in hits])
        self.assertEqual(hits[0].score, 1.0)
        self.assertTrue(all(0 < hit.score <= 1 for hit in hits))
        self.assertGreater(hits[0].score, hits[-1].score)

    def test_filters_apply_to_vector_results(self):
        self.save("李四喜欢喝绿茶", person="李四")
        mine = self.save("张三喜欢喝红茶", person="张三")
        self.save("团队下午茶定在周五", person="张三", layer="team")
        hits = self.recall("爱喝什么茶", person="张三", layer="member")
        self.assertEqual([hit.id for hit in hits], [mine])

    def test_visibility_scope_applies_to_vector_results(self):
        # 张三's memory is found by meaning only and loses to 李四's newer ones when they compete.
        mine = self.save("张三周末去运动")
        for i in range(60):
            self.save(f"李四每周三都去健身房锻炼 {i}", person="李四")
        hits = self.recall("平时怎么锻炼", top_k=3, member_persons=["张三"])
        self.assertEqual([hit.id for hit in hits], [mine])

    def test_top_k_counts_fused_results(self):
        for i in range(12):
            self.save(f"第 {i} 次版本上线")
        self.assertEqual(len(self.recall("发布", top_k=5)), 5)

    def test_save_succeeds_and_stays_keyword_only_when_embedding_fails(self):
        self.embedder.fail = True
        item = self.save("王五每周三下午去健身房")
        self.assertTrue(item)
        self.assertEqual(self.vectors(), {})
        # Recall falls back to keywords while the service is down.
        self.assertEqual([hit.id for hit in self.recall("王五健身")], [item])
        self.assertEqual(run(self.store.vector_status())["missing"], 1)
        self.embedder.fail = False
        result = run(self.store.backfill_vectors())
        self.assertEqual((result["embedded"], result["missing"], result["error"]), (1, 0, ""))
        self.assertEqual([hit.id for hit in self.recall("王五去哪运动")], [item])

    def test_slow_embedding_does_not_hold_up_save_or_recall(self):
        self.embedder.hang = True
        with mock.patch.dict(os.environ, {"LINKEE_MEMORY_EMBED_TIMEOUT": "0.2"}):
            started = time.perf_counter()
            item = self.save("王五每周三下午去健身房")
            hits = self.recall("王五健身")
            elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 3)
        self.assertEqual([hit.id for hit in hits], [item])

    def test_exact_lookup_never_calls_the_embedder(self):
        self.save("发布前先跑迁移")
        before = self.embedder.calls
        self.assertEqual(len(self.recall("发布前先跑迁移", exact=True)), 1)
        self.assertEqual(self.embedder.calls, before)

    def test_vectors_of_another_model_are_ignored_until_backfilled(self):
        item = self.save("李四喜欢喝绿茶")
        other = SQLiteMemoryStore(db_path=self.path, embedding=FakeEmbedder(model="concepts-v2"))
        self.assertEqual(self.recall("李四爱喝什么茶", store=other), [])
        self.assertEqual(run(other.vector_status())["missing"], 1)
        self.assertEqual(run(other.backfill_vectors())["embedded"], 1)
        self.assertEqual(self.vectors(), {item: "fake:concepts-v2"})
        self.assertEqual([hit.id for hit in self.recall("李四爱喝什么茶", store=other)], [item])

    def test_deleted_memories_lose_their_vectors(self):
        hard = self.save("李四喜欢喝绿茶")
        soft = self.save("张三喜欢喝红茶")
        run(self.store.forget(hard, hard=True))
        run(self.store.forget(soft))
        self.assertNotIn(hard, self.vectors())
        self.assertEqual(self.recall("爱喝什么茶"), [])
        self.assertEqual(run(self.store.vector_status())["active"], 0)

    def test_backfill_stops_at_a_failed_batch_and_resumes(self):
        self.embedder.fail = True
        for i in range(5):
            self.save(f"第 {i} 次版本上线")
        result = run(self.store.backfill_vectors(batch_size=2))
        self.assertEqual(result["embedded"], 0)
        self.assertIn("embedding service down", result["error"])
        self.embedder.fail = False
        self.assertEqual(run(self.store.backfill_vectors(batch_size=2, limit=3))["embedded"], 3)
        final = run(self.store.backfill_vectors(batch_size=2))
        self.assertEqual((final["embedded"], final["missing"]), (2, 0))

    def test_backfill_without_a_model_is_refused(self):
        with self.assertRaises(Exception):
            run(self.keyword_only().backfill_vectors())
        self.assertFalse(run(self.keyword_only().vector_status())["enabled"])


class _EmbeddingHandler(BaseHTTPRequestHandler):
    """A minimal OpenAI-compatible /v1/embeddings endpoint."""

    requests: list[dict] = []
    status = 200

    def do_POST(self):  # noqa: N802 - http.server API
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append({"path": self.path, "auth": self.headers.get("Authorization"), **body})
        if type(self).status != 200:
            self.send_response(type(self).status)
            self.end_headers()
            return
        payload = json.dumps({
            "data": [{"index": i, "embedding": concept_vector(text)} for i, text in enumerate(body["input"])],
            "usage": {"total_tokens": 1},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class EngineHybridTests(unittest.TestCase):
    """The real server, configured by environment variables, talking to a local embedding endpoint."""

    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), _EmbeddingHandler)
        cls.url = f"http://127.0.0.1:{cls.http.server_address[1]}/v1"
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()

    def start(self, **env):
        # Deployment .env credentials must not leak into a local test endpoint.
        dotenv = mock.patch("linkeemem.paths.load_dotenv", return_value=False)
        dotenv.start()
        self.addCleanup(dotenv.stop)
        from linkeemem.engine.config import Settings as EngineSettings
        settings_env = mock.patch.dict(EngineSettings.model_config, {"env_file": None})
        settings_env.start()
        self.addCleanup(settings_env.stop)
        _EmbeddingHandler.requests = []
        _EmbeddingHandler.status = 200
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        base = {
            "LINKEE_CORE": "legacy",
            "LINKEE_DATA_ROOT": str(root / "memory"),
            "SKILL_EVOLUTION_DATA_DIR": str(root / "evolution"),
            "LINKEE__EMBEDDING__MAX_RETRIES": "0",
        }
        self._env = mock.patch.dict(os.environ, {**base, **env})
        self._env.start()
        for name in ("LINKEE_MEMORY_DEDUP", "LINKEE__EMBEDDING__API_BASE", "LINKEE__EMBEDDING__API_KEY"):
            if name not in env:
                os.environ.pop(name, None)
        from linkeemem.server import build_app

        self.app = build_app()

    def tearDown(self):
        self.app.evolution.store.close()
        self._env.stop()
        self._tmp.cleanup()

    def call(self, name, arguments):
        return self.app.call_tool(name, arguments, "hybrid-test")

    def test_configured_endpoint_enables_paraphrase_recall(self):
        self.start(
            LINKEE__EMBEDDING__API_BASE=self.url,
            LINKEE__EMBEDDING__API_KEY="test-embedding-key",
            LINKEE__EMBEDDING__MODEL="concepts",
        )
        saved = self.call("memory_save", {"content": "李四喜欢喝绿茶", "person": "李四"})
        hits = self.call("memory_recall", {"query": "李四爱喝什么茶"})["results"]
        self.assertEqual([hit["id"] for hit in hits], [saved["id"]])
        sent = _EmbeddingHandler.requests
        self.assertEqual({request["model"] for request in sent}, {"concepts"})
        self.assertEqual(sent[0]["path"], "/v1/embeddings")
        self.assertEqual(sent[0]["auth"], "Bearer test-embedding-key")

    def test_recall_results_report_how_often_a_memory_was_recalled(self):
        self.start()  # keywords only
        saved = self.call("memory_save", {"content": "王五每周三下午去健身房", "person": "王五"})
        self.assertEqual(self.call("memory_recall", {"query": "王五健身"})["results"][0]["recallCount"], 0)
        hit = self.call("memory_recall", {"query": "王五健身"})["results"][0]
        self.assertEqual(hit["recallCount"], 1)
        self.assertTrue(hit["lastRecalledAt"])
        self.assertEqual(self.call("memory_get", {"id": saved["id"]})["item"]["recallCount"], 2)

    def test_vector_hits_report_their_counters_too(self):
        self.start(
            LINKEE__EMBEDDING__API_BASE=self.url,
            LINKEE__EMBEDDING__API_KEY="test-embedding-key",
            LINKEE__EMBEDDING__MODEL="concepts",
        )
        self.call("memory_save", {"content": "李四喜欢喝绿茶", "person": "李四"})
        first = self.call("memory_recall", {"query": "李四爱喝什么茶"})["results"][0]
        self.assertEqual((first["matchSource"], first["recallCount"]), ("vector", 0))
        second = self.call("memory_recall", {"query": "李四爱喝什么茶"})["results"][0]
        self.assertEqual((second["recallCount"], bool(second["lastRecalledAt"])), (1, True))

    def test_without_an_embedding_base_no_request_is_made_even_with_a_text_model_key(self):
        self.start(LINKEE__LLM__API_BASE=self.url, LINKEE__LLM__API_KEY="test-llm-key")
        saved = self.call("memory_save", {"content": "王五每周三下午去健身房", "person": "王五"})
        hits = self.call("memory_recall", {"query": "王五健身"})["results"]
        self.assertEqual([hit["id"] for hit in hits], [saved["id"]])
        self.assertEqual(_EmbeddingHandler.requests, [])

    def test_endpoint_without_a_key_works(self):
        self.start(LINKEE__EMBEDDING__API_BASE=self.url, LINKEE__EMBEDDING__MODEL="concepts")
        saved = self.call("memory_save", {"content": "李四喜欢喝绿茶", "person": "李四"})
        hits = self.call("memory_recall", {"query": "李四爱喝什么茶"})["results"]
        self.assertEqual([hit["id"] for hit in hits], [saved["id"]])
        self.assertIsNone(_EmbeddingHandler.requests[0]["auth"])

    def test_failing_endpoint_never_blocks_saves(self):
        self.start(LINKEE__EMBEDDING__API_BASE=self.url, LINKEE__EMBEDDING__MODEL="concepts")
        _EmbeddingHandler.status = 500
        saved = self.call("memory_save", {"content": "王五每周三下午去健身房", "person": "王五"})
        self.assertTrue(saved["id"])
        hits = self.call("memory_recall", {"query": "王五健身"})["results"]
        self.assertEqual([hit["id"] for hit in hits], [saved["id"]])
        self.assertTrue(_EmbeddingHandler.requests)


if __name__ == "__main__":
    unittest.main()
