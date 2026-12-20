import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from test_device_awareness import isolated_env, make_server
from linkeemem import events, records, tidy
from linkeemem.admin_data import memory_database
from linkeemem.evidence import insert_evidence
from linkeemem.settings_store import set_library_settings


class TidyTests(unittest.TestCase):
    def setUp(self):
        self.env = isolated_env()
        self.root = self.env.__enter__()
        self.app = make_server(self.root)
        self.service = tidy.TidyService(self.app.memory, None, None)
        self.profile = "shared"
        self.path = memory_database("shared")
        self.addCleanup(self.env.__exit__, None, None, None)
        self.addCleanup(self.app.evolution.close)
        self.addCleanup(self.app.close)
        self.addCleanup(self.service.close)

    def write(self, contents, person="alice", layer="member", kind="fact"):
        return self.app.memory.save_records(
            items=[{"content": s, "kind": kind} for s in contents], person=person, layer=layer
        )["ids"]

    def test_duplicates_restore_identical_rows_and_evidence(self):
        ids = self.write(["相同的仓储规范", "相同的仓储规范"])
        with closing(tidy._db(self.profile)) as db, db:
            insert_evidence(db, ids[1], [{"source_kind": "material", "source_ref": "manual"}], 12)
            before = tidy._snapshot(db, ids)
        run = self.service.run("shared", quick=True)
        self.assertEqual(run["autoApplied"], 1)
        p = tidy.list_proposals("shared", kind="duplicate", status="applied")["items"][0]
        self.assertEqual(tidy.decide("shared", p["id"], "undo", actor="alice", person="alice")["status"], "undone")
        with closing(tidy._db("shared")) as db:
            self.assertEqual(tidy._snapshot(db, ids), before)
        from linkeemem.engine.capabilities.hooks.audit import verify_audit_log

        self.assertTrue(verify_audit_log(self.path.with_name("audit.jsonl"))[0])

    def test_team_duplicate_is_reviewed_and_member_cannot_apply_it(self):
        self.write(["团队仓储规范", "团队仓储规范"], person="team", layer="team")
        self.service.run("shared")
        p = tidy.list_proposals("shared", kind="duplicate")["items"][0]
        self.assertEqual(tidy.list_proposals("shared", kind="duplicate", person="alice")["items"], [])
        with self.assertRaises(ValueError):
            tidy.decide("shared", p["id"], "apply", actor="alice", person="alice")

    def test_conflict_actions_notification_dismiss_and_undo(self):
        ids = self.write(["仓储预算500元", "仓储预算700元用于新增耗材和运输"])
        self.service.run("shared")
        p = tidy.list_proposals("shared", kind="conflict", person="alice")["items"][0]
        self.assertEqual(tidy.detail("shared", p["id"], person="alice")["kind"], "conflict")
        self.assertRaises(ValueError, tidy.decide, "shared", p["id"], "pick", actor="bob", person="bob", winner=ids[0])
        tidy.decide("shared", p["id"], "pick", actor="alice", person="alice", winner=ids[0])
        self.assertEqual(tidy.notices("shared", "alice")[0]["memory"], ids[1])
        self.assertEqual(tidy.notices("shared", "alice"), [])
        tidy.decide("shared", p["id"], "undo", actor="alice", person="alice")

    def test_lease_is_shared_across_connections(self):
        path = tidy.ensure_library("shared")

        def claim(i):
            with closing(sqlite3.connect(path, timeout=30)) as db, db:
                return tidy._acquire(db, str(i), 100)

        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(sum(pool.map(claim, range(3))), 1)

    def test_event_merge_moves_all_members_and_undo_restores_both_events(self) -> None:
        texts = ["订单号 A12345 首条", "交易号 B12345 首条", "订单号 A12345 交易号 B12345 已处理"]
        for n, text in enumerate(texts):
            records.ingest(
                "shared",
                [
                    {
                        "type": "sms",
                        "id": f"case-{n}",
                        "timestamp": 1700000000000 + 1000 * n,
                        "data": {"sender": "shop", "text": text},
                    }
                ],
                person="alice",
            )
        before = events.list_page("shared")["events"]
        self.assertEqual(len(before), 2)
        (proposal,) = tidy.list_proposals("shared", kind="event_merge")["items"]
        tidy.decide("shared", proposal["id"], "apply", actor="alice", person="alice")
        (first,) = events.read("shared", key="A12345")["events"]
        (other,) = events.read("shared", key="B12345")["events"]
        self.assertEqual(first["id"], other["id"])
        self.assertEqual(len(first["members"]), 3)
        tidy.decide("shared", proposal["id"], "undo", actor="alice", person="alice")
        self.assertEqual(events.list_page("shared")["events"], before)

    def test_preference_without_correction_is_only_a_proposal(self) -> None:
        (old,) = self.write(["用户喜欢深色主题界面"], kind="preference")
        self.app.evolution._save_preference(
            "用户喜欢浅色主题界面", person="alice", layer="member", metadata={"quote": "我喜欢浅色主题界面"}
        )
        self.service.run("shared")
        (p,) = tidy.list_proposals("shared", kind="supersede")["items"]
        new = p["payload"]["winner"]
        with closing(tidy._db("shared")) as db:
            before = tidy._snapshot(db, [old, new])
            self.assertTrue(all(item["row"]["status"] == "active" for item in before.values()))
        tidy.decide("shared", p["id"], "apply", actor="alice", person="alice", winner=new)
        with closing(tidy._db("shared")) as db:
            first, second = tidy._memories(db, [old, new])
            self.assertEqual(first["status"], "archived")
            self.assertEqual(second["metadata"]["supersedes"], old)
        tidy.decide("shared", p["id"], "undo", actor="alice", person="alice")
        with closing(tidy._db("shared")) as db:
            self.assertEqual(tidy._snapshot(db, [old, new]), before)

    def test_near_duplicate_and_fold_switches(self) -> None:
        text = "出库前须逐一确认包装完整并且检查运输单据是否齐全"
        pair = [text, text + "哦"]
        self.write(pair)
        self.write(pair, person="team", layer="team")
        self.app.memory.save_records(
            items=[{"content": "用户原话", "metadata": {"sessionKey": "s"}}],
            person="alice",
            kind="summary",
            origin="import",
        )
        self.app.memory.save_records(
            items=[{"content": "偏好摘要", "metadata": {"sessionKey": "s"}}], person="alice", kind="preference"
        )
        result = self.service.run("shared")
        self.assertEqual(result["autoApplied"], 1)
        (pending,) = tidy.list_proposals("shared", kind="near_duplicate")["items"]
        self.assertEqual(pending["layer"], "team")
        self.assertEqual(len(tidy.list_proposals("shared", kind="fold")["items"]), 1)
        set_library_settings("shared", {"tidy.auto_member": False, "tidy.auto_fold": True})
        self.write(pair, person="bob")
        self.app.memory.save_records(
            items=[{"content": "另一条原话", "metadata": {"sessionKey": "s"}}],
            person="alice",
            kind="summary",
            origin="import",
        )
        self.service.run("shared")
        self.assertEqual(len(tidy.list_proposals("shared", kind="near_duplicate", person="bob")["items"]), 1)
        self.assertEqual(len(tidy.list_proposals("shared", kind="fold", status="applied")["items"]), 1)

    def test_team_review_age_and_new_evidence(self):
        ids = self.write(["配置中心升版流程", "供应商付款规范"], person="team", layer="team", kind="workflow")
        old = time.time() - 181 * 86400
        with closing(tidy._db("shared")) as db, db:
            db.execute("UPDATE memory_v2 SET created_at=?,last_recalled_at=?", (old, old))
            insert_evidence(db, ids[1], [{"source_kind": "material", "source_ref": "fresh"}], time.time())
        self.service.run("shared")
        items = tidy.list_proposals("shared", kind="review")["items"]
        self.assertEqual([p["targets"] for p in items], [[ids[0]]])
        tidy.decide("shared", items[0]["id"], "keep", actor="admin")
        self.service.run("shared")
        self.assertEqual(tidy.list_proposals("shared", kind="review")["items"], [])

    def test_same_body_on_separate_occasions_is_not_a_duplicate(self) -> None:
        for day in ("2026-01-01", "2026-01-02", "2026-01-02"):
            self.app.memory.save_records(items=[{"content": "完成巡检，设备正常"}], person="alice", occurred_at=day)
        for session in ("alpha", "beta"):
            self.app.memory.save_records(items=[{"content": "此会话使用中文"}], scope="session",
                                         session_id=session, person="alice")
        self.assertEqual(self.service.run("shared", quick=True)["autoApplied"], 1)
        self.assertEqual(self.service.run("shared")["autoApplied"], 0)
        with closing(tidy._db("shared")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory_v2 WHERE status='active'").fetchone()[0], 4)

    def test_identical_vectors_do_not_override_distinct_actions_numbers_or_identifiers(self) -> None:
        from struct import pack
        ids = self.write(["供应预算为800元", "供应预算为900元", "订单 AB7912 已发货", "订单 AB7912 已签收",
                          "订单 AB7913 已签收"])
        with closing(tidy._db("shared")) as db, db:
            for mid in ids:
                db.execute("INSERT OR REPLACE INTO memory_vec(id,model,dim,vec,updated_at) VALUES (?,?,?,?,?)",
                           (mid, "constant", 2, pack("ff", 1, 0), time.time()))
        self.assertEqual(self.service.run("shared")["autoApplied"], 0)
        self.assertFalse(tidy.list_proposals("shared", kind="near_duplicate")["items"])
        (ticket,) = tidy.list_proposals("shared", kind="conflict")["items"]
        self.assertCountEqual(ticket["targets"], ids[:2])

    def test_edited_duplicate_is_checked_again_before_applying(self) -> None:
        ids = self.write(["现场备份", "现场备份"], person="team", layer="team")
        self.service.run("shared", quick=True)
        (proposal,) = tidy.list_proposals("shared", kind="duplicate")["items"]
        with closing(tidy._db("shared")) as db, db:
            db.execute("UPDATE memory_v2 SET content=?, content_key=? WHERE id=?",
                       ("校验备份", tidy.content_key("校验备份"), ids[1]))
        with self.assertRaisesRegex(ValueError, "合并"):
            tidy.decide("shared", proposal["id"], "apply", actor="admin")

    def test_polarity_and_dates_must_describe_the_same_fact(self) -> None:
        from linkeemem.fact_comparison import trigger
        self.assertIsNone(trigger("供应商甲不同意使用预付款", "供应商乙同意使用预付款"))
        self.assertIsNone(trigger("申请日期为2026年4月2日", "申请日期为2026-04-02"))
        self.assertIsNone(trigger("订单 881199 已完成", "订单 881188 已完成"))
        self.assertIsNone(trigger("访问者允许查看日志", "访问者禁止修改日志"))
        self.assertEqual(trigger("截止日期为2026年4月2日", "截止日期为2026-04-03")[0], "value")
        self.assertEqual(trigger("实习生允许查看材料", "实习生禁止查看材料")[0], "negation")

    def test_team_conflicts_and_duplicates_compare_different_authors(self) -> None:
        (a,) = self.write(["仓储预算500元"], person="alice", layer="team")
        (b,) = self.write(["仓储预算700元用于新增耗材和运输"], person="bob", layer="team")
        self.write(["仓储预算500元"], person="carol", layer="member")
        self.write(["报销需附发票"], person="alice", layer="team")
        self.write(["报销需附发票"], person="bob", layer="team")
        self.service.run("shared")
        (conflict,) = tidy.list_proposals("shared", kind="conflict")["items"]
        self.assertCountEqual(conflict["targets"], [a, b])
        self.assertIn("suggestion", conflict["payload"])
        self.assertEqual(len(tidy.list_proposals("shared", kind="duplicate")["items"]), 1)
        tidy.decide("shared", conflict["id"], "pick", actor="admin", winner=a)
        self.assertEqual(tidy.notices("shared", "bob")[0]["memory"], b)
        self.assertFalse(tidy.notices("shared", "carol"))
