"""临时库上的记录类型、脱敏、幂等、可见性及原话回归。"""
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from linkeemem import anchors, records
from linkeemem.memory_port import EnginePlane, SharedMemory, run_on_own_loop
from linkeemem.redact import redact

AT = "2026-01-01T00:00:00Z"


def row(kind, data, **extra):
    return {"type": kind, "timestamp": AT, "data": data, **extra}


class RecordTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "LINKEE_DATA_ROOT": str(tmp / "memory"), "SKILL_EVOLUTION_DATA_DIR": str(tmp / "evolution")
        }, clear=True))
        self.path = tmp / "memory" / "storage" / "shared" / "memory.db"

    def ingest(self, rows, **opts):
        return records.ingest("shared", rows, person="synthetic", **opts)

    def test_types_rejections_fallback_idempotence_and_fts(self):
        samples = [
            ("screen", {"app": "a", "title": "t", "ocr": "o"}, "a t o"),
            ("gallery", {"caption": "cat", "location": "hall"}, "cat hall"),
            ("sms", {"sender": "s", "text": "parcel"}, "s：parcel"),
            ("push", {"app": "a", "text": "p"}, "a p"),
            ("calendar", {"title": "sync", "start": AT, "participants": ["A", "B"]}, f"sync {AT} A B"),
            ("clipboard", {"text": "copy"}, "copy"),
            ("position", {"place": "hall"}, "hall"),
            ("chat", {"app": "a", "peer": "B", "text": "hello"}, "a B：hello"),
            ("recording", {"transcript": "transcript"}, "transcript"),
            ("note", {"title": "header", "text": "body"}, "header body"),
            ("conversation", {"role": "user", "content": "my turn"}, "my turn"),
            ("trajectory", {"role": "assistant", "content": "test run"}, "test run"),
            ("custom", {"key": "hot", "value": "tea"}, "hot tea"),
            ("unexpected", {"key": "fallback"}, "fallback"),
        ]
        batch = [row(k, d) for k, d, _ in samples] + [row("sms", {"text": "incomplete"})]
        batch[0]["id"] = "source-id-1"
        result = self.ingest(batch)
        self.assertEqual(result["written"], len(samples))
        self.assertEqual(result["rejected"][0]["index"], len(samples))
        self.assertIn("custom", result["note"])
        retry = self.ingest(batch)
        self.assertEqual((retry["ids"], retry["duplicates"]), (result["ids"], len(samples)))
        with closing(sqlite3.connect(self.path)) as db:
            data = db.execute("SELECT source_type,text,expires_at-created_at FROM records ORDER BY rowid").fetchall()
        self.assertEqual([r[1] for r in data], [s[2] for s in samples])
        for kind, _, seconds in data:
            self.assertEqual(seconds, 86400 * {"conversation": 90, "trajectory": 30}.get(kind, 180))
        self.assertEqual(records.search("shared", "parcel")["results"][0]["id"], result["ids"][2])

    def test_zero_retention_and_library_specific_settings(self):
        from linkeemem.settings_store import set_library_settings

        saved = set_library_settings("shared", {"retention.system_days": 0, "retention.trajectory_days": 4})
        self.assertEqual(saved["ignored"], [])
        self.ingest([row("note", {"text": "keep"}), row("trajectory", {"role": "user", "content": "task"})])
        with closing(sqlite3.connect(self.path)) as db:
            lifetime = dict(db.execute("SELECT source_type,expires_at-created_at FROM records"))
        self.assertEqual(lifetime, {"note": None, "trajectory": 4 * 86400})

    def test_redaction_and_labeled_anchors(self):
        original = "验证码：123456 code 9876 4111111111111111 11010519491231002X sk-examplefake 13800138000"
        clean, n = redact(original)
        self.assertEqual(n, 5)
        for marker in ("<验证码>", "<卡号>", "<身份证>", "<密钥>", "13800138000"):
            self.assertIn(marker, clean)
        self.ingest([row("position", {"place": original, "latitude": 0, "nested": [{"lng": 1}]})])
        with closing(sqlite3.connect(self.path)) as db:
            contents, text = db.execute("SELECT data,text FROM records").fetchone()
        self.assertEqual(json.loads(contents)["_redacted"], 7)
        self.assertNotIn("latitude", contents)
        self.assertNotIn("lng", contents)
        self.assertEqual(text, clean)
        # 采集端订单号用例改编自 OS-Memory tests/test_import_observations.py（Apache-2.0）。
        values = anchors.extract("Order #order-A 快递单号 K123 13800138000 demo@example.org IB921",
                                 [{"kind": "order_id", "value": "order-A"}])
        self.assertEqual(anchors.identity_anchors(values), [("order_id", "ORDER-A"), ("tracking_id", "K123")])
        self.assertEqual(next(a["method"] for a in values if a["kind"] == "order_id"), "given")
        two = anchors.extract("订单号 ABC12 订单号 ABC13")
        self.assertEqual(anchors.identity_anchors(two), [])

    def test_upgrade_from_one_preserves_existing_memories_and_backs_up_once(self):
        from linkeemem.engine.capabilities.memory.providers import migrations
        from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore

        with patch.object(migrations, "FUSION_VERSION", 1), patch.object(migrations, "STEPS", (migrations.enterprise,)):
            v1 = SQLiteMemoryStore(db_path=self.path)
            run_on_own_loop(v1.save("synthetic legacy", profile="shared", metadata={"person": "tester"}))
        with closing(sqlite3.connect(self.path)) as db:
            before = db.execute("SELECT * FROM memory_v2").fetchone()
        for _ in range(2):
            SQLiteMemoryStore(db_path=self.path)
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("SELECT * FROM memory_v2").fetchone()[:len(before)], before)
                self.assertEqual(migrations.read_version(db), migrations.FUSION_VERSION)
        copies = list((self.path.parents[3] / "backup").glob("*/shared/memory.db"))
        self.assertEqual([migrations.version_at(path) for path in copies], [1])

    def test_semantic_records_share_thresholds_and_respect_visibility(self):
        from test_hybrid_recall import FakeEmbedder

        with patch.object(records, "build_memory_embedding", return_value=FakeEmbedder()):
            result = self.ingest([row("note", {"text": "今天去健身"})])
            rows = records.search("shared", "锻炼", visibility={"member_persons": ["synthetic"]})["results"]
            self.assertEqual([(r["id"], r["matchSource"]) for r in rows], [(result["ids"][0], "vector")])
            self.assertFalse(records.search("shared", "锻炼", visibility={"include_team": True})["results"])
        with patch.object(records, "build_memory_embedding", return_value=FakeEmbedder(fail=True)):
            result = self.ingest([row("note", {"text": "关键词恢复"})])
            self.assertIn("关键词", result["note"])
            self.assertEqual(records.search("shared", "关键词恢复")["results"][0]["id"], result["ids"][0])

    def test_filters_and_archive(self):
        r1 = self.ingest([row("sms", {"sender": "s", "text": "unique B"})], project="p")
        r2 = records.ingest("shared", [row("sms", {"sender": "s", "text": "unique A"})], person="other", project="p")
        q = lambda **kw: [r["id"] for r in records.search("shared", "unique", **kw)["results"]]
        self.assertEqual(q(visibility={"member_persons": ["synthetic"], "projects": ["p"]}), r1["ids"])
        self.assertEqual(q(visibility={"include_team": True}), [])
        self.assertEqual(q(visibility={"member_persons": [], "member_scopes": {"other": {"kinds": ["fact"]}}}), [])
        self.assertEqual(q(project="other"), [])
        self.assertEqual(q(source_type=["push"]), [])
        self.assertEqual(set(q(between=[1767225600000, AT])), set(r1["ids"] + r2["ids"]))
        self.assertEqual(q(between=[0, 1000]), [])
        self.assertEqual(records.archive("shared", ids=r1["ids"]), {"archived": 1})
        self.assertEqual(q(), r2["ids"])

    def test_parallel_idempotence_checkpoint_and_turns(self):
        batch = [row("clipboard", {"text": "same"})]
        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(lambda _: self.ingest(batch), range(12)))
        self.assertEqual(sum(r["written"] for r in replies), 1)
        self.assertEqual(len(set(r["ids"][0] for r in replies)), 1)
        checkpoint = lambda text: self.ingest([row("conversation", {"checkpoint": True, "note": text})],
                                              session_key="handoff", replace_checkpoint=True)
        first = checkpoint("plan")
        self.assertEqual(checkpoint("revised")["replaced"], first["ids"][0])
        memory = SharedMemory(EnginePlane(), "shared")
        user = lambda text: {"role": "user", "content": text}
        self.assertEqual(memory.save_user_turns(agent_id="agent", session_key="s", messages=[user("hello")]), 1)
        self.assertEqual(memory.save_user_turns(agent_id="agent", session_key="s", messages=[user("new"), user("hello")]), 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory_v2").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE session_key='s'").fetchone()[0], 2)
