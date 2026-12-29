"""资料片段的图谱关系抽取：引文校验、证据写入、撤回联动、开关与发布策略。全部使用临时库和假模型。"""
from __future__ import annotations

import json
import sqlite3
import time
import unittest
from contextlib import closing

from test_device_awareness import isolated_env
from linkeemem.core import Core, docs as core_docs
from linkeemem.graph_extract import queue, run_core
from linkeemem.paths import memory_root
from linkeemem.settings_store import library_setting, set_library_settings

PROFILE = "shared"
DOC = ("订单服务在结算前会调用支付服务的预授权接口。"
       "支付服务由李四负责维护，日常值班由李四安排。"
       "订单服务依赖支付服务完成扣款，单号 JD7701 的退款需要人工确认。")
Q1 = "订单服务在结算前会调用支付服务的预授权接口"
Q2 = "支付服务由李四负责维护，日常值班由李四安排"
Q3 = "订单服务依赖支付服务完成扣款，单号 JD7701 的退款需要人工确认"


class FakeLLM:
    configured = True

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)

    def complete_schema(self, prompt, schema, max_tokens=3000):
        return self.replies.pop(0)


def relation(subject: str, rel: str, obj: str, quote: str, confidence: float = 0.8) -> dict:
    return {"subject": subject, "relation": rel, "object": obj, "confidence": confidence, "quote": quote}


def reply(*relations: dict) -> str:
    return json.dumps({"relations": list(relations)}, ensure_ascii=False)


class GraphExtractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(isolated_env({"LINKEE_CORE": "core"}))
        self.path = memory_root() / "storage" / PROFILE / "core.db"
        self.core = Core(self.path)

    def add_doc(self, text: str = DOC, name: str = "架构手册", person: str = "甲",
                layer: str = "team", project: str = "望舒") -> list[str]:
        result = core_docs.add_text(self.core, text, name, person=person, layer=layer, project=project)
        return result["ids"]

    def sql(self, query: str, args=()) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, args).fetchall()
            db.commit()
            return rows

    def archive(self, segment_id: str) -> None:
        from linkeemem.core.lifecycle import archive_segment, settle_withdrawals

        with self.core.write() as db:
            now = time.time()
            archive_segment(db, segment_id, "test", now)
            settle_withdrawals(db, now)

    def enable(self, **extra) -> None:
        set_library_settings(PROFILE, {"graph.extract": True, **extra})

    # ---- 开关与设置 ----

    def test_disabled_by_default_and_settings_are_validated(self) -> None:
        self.add_doc()
        self.assertEqual(queue(PROFILE), 0)
        self.assertEqual(run_core(self.core, FakeLLM([reply()]), PROFILE), [])
        self.assertFalse(library_setting(PROFILE, "graph.extract", False))
        answer = set_library_settings(PROFILE, {
            "graph.extract": True, "graph.extract.minConfidence": 0.5,
            "graph.extract.maxPerSegment": 3, "graph.relations": ["依赖", "依赖", " 负责 "],
            "graph.extract.maxPerSegmentBad": 1,
        })
        self.assertIn("graph.extract.maxPerSegmentBad", answer["ignored"])
        self.assertEqual(answer["settings"]["graph.extract"], True)
        self.assertEqual(answer["settings"]["graph.extract.minConfidence"], 0.5)
        self.assertEqual(answer["settings"]["graph.extract.maxPerSegment"], 3)
        self.assertEqual(answer["settings"]["graph.relations"], ["依赖", "负责"])
        bad = set_library_settings(PROFILE, {"graph.extract.maxPerSegment": 99, "graph.relations": [""]})
        self.assertIn("graph.extract.maxPerSegment", bad["ignored"])
        self.assertIn("graph.relations", bad["ignored"])
        self.assertEqual(bad["settings"]["graph.extract.maxPerSegment"], 3)

    # ---- 引文校验与证据写入 ----

    def test_extracts_valid_relation_with_evidence_and_drops_unverified(self) -> None:
        segments = self.add_doc()
        self.enable()
        good = relation("订单服务", "依赖", "支付服务", Q3, 0.8)
        bad_quote = relation("订单服务", "依赖", "支付服务", "完全不存在的一段原文内容用来测试引文校验")
        bad_subject = relation("库存服务", "依赖", "支付服务", Q1)
        bad_number = relation("订单服务JD9999", "依赖", "支付服务", Q3)
        low = relation("订单服务", "依赖", "支付服务", Q3, 0.3)
        outcomes = run_core(self.core, FakeLLM([reply(good, bad_quote, bad_subject, bad_number, low)]), PROFILE)
        self.assertEqual(outcomes, [{"ref": f"{PROFILE}:{segments[0]}", "status": "done", "edges": 1}])
        rows = self.sql("SELECT id, subject, text, origin, metadata FROM memories WHERE status='active'")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["subject"], "订单服务")
        self.assertEqual(row["origin"], "model")
        meta = json.loads(row["metadata"])
        self.assertEqual(meta["relation"], "依赖")
        self.assertEqual(meta["object"], "支付服务")
        self.assertTrue(meta["extracted"])
        self.assertTrue(meta["graphSource"].startswith("架构手册"))
        self.assertTrue(meta["quoteLocator"])
        self.assertNotIn("reviewStatus", meta)
        evidence = self.sql("SELECT segment_id, method FROM evidence WHERE memory_id=?", (row["id"],))
        self.assertEqual([(r["segment_id"], r["method"]) for r in evidence], [(segments[0], "extract")])
        self.assertEqual(self.core.evidence(row["id"]), [segments[0]])
        # 再跑一轮没有待办任务，不重复调用模型。
        llm = FakeLLM([])
        self.assertEqual(run_core(self.core, llm, PROFILE), [])

    def test_review_policy_marks_pending_and_auto_applies_directly(self) -> None:
        segments = self.add_doc()
        self.enable(**{"team.publish": "review"})
        run_core(self.core, FakeLLM([reply(relation("订单服务", "依赖", "支付服务", Q3))]), PROFILE)
        meta = json.loads(self.sql("SELECT metadata FROM memories WHERE status='active'")[0]["metadata"])
        self.assertEqual(meta["reviewStatus"], "pending")
        self.assertEqual(meta["submittedBy"], "dream")
        # auto 策略下直接生效。
        other = self.add_doc(DOC, name="架构手册二")
        set_library_settings(PROFILE, {"team.publish": "auto"})
        run_core(self.core, FakeLLM([reply(relation("订单服务", "依赖", "预授权接口", Q1))]), PROFILE)
        active = self.sql("SELECT metadata FROM memories WHERE status='active'")
        self.assertEqual(len(active), 2)
        metas = [json.loads(r["metadata"]) for r in active]
        self.assertEqual(sum(1 for m in metas if "reviewStatus" not in m), 1)
        self.assertNotEqual(segments[0], other[0])

    # ---- 重导与撤回 ----

    def test_document_reimport_archives_old_edge(self) -> None:
        segments = self.add_doc()
        self.enable()
        run_core(self.core, FakeLLM([reply(relation("订单服务", "依赖", "支付服务", Q3))]), PROFILE)
        memory_id = self.sql("SELECT id FROM memories WHERE status='active'")[0]["id"]
        changed = DOC.replace("订单服务依赖支付服务完成扣款", "订单服务改为依赖库存服务完成扣款")
        core_docs.add_text(self.core, changed, "架构手册", person="甲", layer="team", project="望舒")
        row = self.sql("SELECT status, archived_by FROM memories WHERE id=?", (memory_id,))[0]
        self.assertEqual((row["status"], row["archived_by"]), ("archived", "source_withdrawn"))
        self.assertEqual(self.sql("SELECT status FROM segments WHERE id=?", (segments[0],))[0]["status"], "archived")

    def test_same_relation_from_two_segments_keeps_multiple_evidence(self) -> None:
        first = self.add_doc(DOC, name="手册一")
        second = self.add_doc(DOC, name="手册二")
        self.enable()
        triple = reply(relation("订单服务", "依赖", "支付服务", Q3))
        outcomes = run_core(self.core, FakeLLM([triple, triple]), PROFILE)
        self.assertEqual([o["status"] for o in outcomes], ["done", "done"])
        rows = self.sql("SELECT id FROM memories WHERE status='active'")
        self.assertEqual(len(rows), 1)
        memory_id = rows[0]["id"]
        evidence = self.sql("SELECT segment_id FROM evidence WHERE memory_id=?", (memory_id,))
        self.assertCountEqual([r["segment_id"] for r in evidence], [first[0], second[0]])
        self.archive(first[0])
        self.assertEqual(self.sql("SELECT status FROM memories WHERE id=?", (memory_id,))[0]["status"], "active")
        self.assertEqual(self.core.evidence(memory_id), [second[0]])
        self.archive(second[0])
        self.assertEqual(self.sql("SELECT status FROM memories WHERE id=?", (memory_id,))[0]["status"], "archived")

    # ---- 别名归一、白名单与上限 ----

    def test_alias_resolves_to_canonical_entity(self) -> None:
        text = "老张负责支付服务的发布，每周三执行支付服务的发布检查。"
        quote = "老张负责支付服务的发布，每周三执行支付服务的发布检查"
        with self.core.write() as db:
            db.execute("INSERT INTO entities(id,name,kind,aliases,project,updated_at) VALUES (?,?,?,?,?,?)",
                       ("ent_zhang", "张三", "term", json.dumps(["老张"], ensure_ascii=False), "", "2026-01-01"))
        self.add_doc(text, name="值班手册")
        self.enable()
        run_core(self.core, FakeLLM([reply(relation("老张", "负责", "支付服务", quote))]), PROFILE)
        row = self.sql("SELECT subject, text FROM memories WHERE status='active'")[0]
        self.assertEqual(row["subject"], "张三")
        self.assertEqual(row["text"], "张三 负责 支付服务")

    def test_relation_whitelist_and_per_segment_cap(self) -> None:
        self.add_doc()
        self.enable(**{"graph.relations": ["依赖"], "graph.extract.maxPerSegment": 1})
        # 不在白名单的关系被丢弃。
        run_core(self.core, FakeLLM([reply(relation("李四", "负责", "支付服务", Q2))]), PROFILE)
        self.assertEqual(self.sql("SELECT count(*) FROM memories")[0][0], 0)
        # 同一片段最多写 maxPerSegment 条。
        second = self.add_doc(DOC, name="第二份")
        many = reply(relation("订单服务", "依赖", "支付服务", Q3), relation("订单服务", "依赖", "预授权接口", Q1))
        outcomes = run_core(self.core, FakeLLM([many]), PROFILE)
        self.assertEqual(outcomes[0]["edges"], 1)
        self.assertEqual(self.sql("SELECT count(*) FROM memories WHERE status='active'")[0][0], 1)
        self.assertNotEqual(second[0], "")

    # ---- 失败重试 ----

    def test_model_failure_retries_then_fails_without_partial_writes(self) -> None:
        self.add_doc()
        self.enable()
        first = run_core(self.core, FakeLLM(["这不是 JSON"]), PROFILE)
        self.assertEqual(first[0]["status"], "pending")
        self.assertEqual(self.sql("SELECT count(*) FROM memories")[0][0], 0)
        second = run_core(self.core, FakeLLM(["仍然不是 JSON"]), PROFILE)
        self.assertEqual(second[0]["status"], "pending")
        third = run_core(self.core, FakeLLM(["第三次仍然不是 JSON"]), PROFILE)
        self.assertEqual(third[0]["status"], "failed")
        self.assertEqual(self.sql("SELECT count(*) FROM memories")[0][0], 0)

    def test_dream_decision_memory_extracts_relation_and_cascades_archive(self) -> None:
        from linkeemem.core import MemoryDraft

        segments = self.add_doc()
        text = "订单服务统一改用支付服务完成结算，不再直接调用旧网关。"
        quote = "订单服务统一改用支付服务完成结算，不再直接调用旧网关"
        self.core.remember(MemoryDraft(text=text, kind="decision", person="甲", layer="team", project="望舒",
                                       metadata={"source": "dream"}, origin="model",
                                       evidence=(segments[0],), evidence_method="model"))
        self.enable()

        class PromptLLM:
            configured = True

            def complete_schema(self, prompt, schema, max_tokens=3000):
                return reply(relation("订单服务", "改用", "支付服务", quote)) if "订单服务统一改用" in prompt else reply()

        outcomes = run_core(self.core, PromptLLM(), PROFILE)
        self.assertEqual([o["status"] for o in outcomes], ["done", "done"])
        edge = self.sql("""SELECT id, metadata FROM memories WHERE status='active'
                           AND json_extract(metadata,'$.relation') IS NOT NULL""")[0]
        meta = json.loads(edge["metadata"])
        self.assertEqual(meta["graphSource"], "对话沉淀")
        source = self.sql("SELECT id FROM memories WHERE public_kind='decision'")[0]["id"]
        self.assertEqual(meta["extractedFrom"], source)
        self.assertEqual(self.core.evidence(edge["id"]), [segments[0]])
        # 来源记忆归档，抽取出的关系跟着归档。
        self.assertTrue(self.core.archive_memory(source, "test"))
        self.assertEqual(self.sql("SELECT status FROM memories WHERE id=?", (edge["id"],))[0]["status"], "archived")

    def test_admin_graph_extract_stats_aggregate_by_source(self) -> None:
        from linkeemem import admin_core

        segments = self.add_doc()
        self.enable()
        run_core(self.core, FakeLLM([reply(relation("订单服务", "依赖", "支付服务", Q3, 0.9))]), PROFILE)
        memory_id = self.sql("SELECT id FROM memories WHERE status='active'")[0]["id"]
        with self.core.write() as db:
            db.execute("UPDATE memories SET recall_count=2, last_recalled_at='2026-01-01' WHERE id=?", (memory_id,))
        stats = admin_core.graph(PROFILE)["extractStats"]
        self.assertEqual(len(stats), 1)
        self.assertTrue(stats[0]["source"].startswith("架构手册"))
        self.assertEqual((stats[0]["total"], stats[0]["active"], stats[0]["recalls"], stats[0]["recalled"]),
                         (1, 1, 2, 1))
        self.assertAlmostEqual(stats[0]["confidence"], 0.9)
        self.archive(segments[0])
        stats = admin_core.graph(PROFILE)["extractStats"]
        self.assertEqual((stats[0]["active"], stats[0]["archived"], stats[0]["withdrawn"]), (0, 1, 1))

    def test_queue_enqueues_only_active_doc_segments_once(self) -> None:
        self.add_doc()
        self.enable()
        self.assertEqual(queue(PROFILE), 1)
        self.assertEqual(queue(PROFILE), 0)
        self.archive(self.sql("SELECT id FROM segments LIMIT 1")[0]["id"])
        self.assertEqual(queue(PROFILE), 0)

    def test_queue_keeps_enqueuing_older_candidates_across_rounds(self) -> None:
        for i in range(3):
            self.add_doc(f"第 {i} 份文档：订单服务依赖预授权接口。", name=f"手册{i}")
        self.enable()
        self.assertEqual(queue(PROFILE, limit=2), 2)
        self.assertEqual(queue(PROFILE, limit=2), 1)
        self.assertEqual(queue(PROFILE, limit=2), 0)
        from linkeemem.admin_data import evolution_database

        with closing(sqlite3.connect(evolution_database())) as db:
            refs = [r[0] for r in db.execute("SELECT ref FROM dream_tasks")]
        self.assertEqual(len(refs), 3)


if __name__ == "__main__":
    unittest.main()
