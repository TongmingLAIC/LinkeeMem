"""C2 核心层的 SQL 范围、公开字段、分区简报和交接隔离。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core import Core, MemoryDraft
from linkeemem.core.brief import brief, checkpoint, latest
from linkeemem.core.store import Store, _create_v1, _segments_v2
from linkeemem.core.visibility import memory_hit, segment_hit, where

AT = "2026-03-04T00:00:00+00:00"
LATER = "2026-03-05T00:00:00+00:00"


class VisibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "core.db"
        self.core = Core(self.path)
        self.store = Store(self.path)
        self.member = dict(owner="甲", member_persons=["甲"], include_team=True, projects=["", "A"])

    def save(self, text: str, person: str = "甲", layer: str = "member", project: str = "A",
             kind: str = "decision", occurred: str = AT, **options) -> str:
        return self.core.remember(MemoryDraft(text, person=person, layer=layer, project=project,
                                              kind=kind, occurred_at=occurred, **options))[0]

    def note(self, text: str, person: str = "甲", layer: str = "member", project: str = "A",
             kind: str = "note", **options) -> str:
        result = self.core.ingest([{"type": kind, "data": {"text": text, "hidden": "内部字段"}, "timestamp": AT}],
                                  person=person, project=project, layer=layer, **options)
        return result["ids"][0]

    def hits(self, filters: dict, *, segment: bool = False) -> list[dict]:
        condition, params = where(filters, segment=segment)
        select = ("SELECT s.*,src.person,src.project,src.layer,src.agent,src.session_key,src.device_id,src.device_type "
                  "FROM segments s JOIN sources src ON src.id=s.source_id") if segment else "SELECT m.* FROM memories m"
        project = segment_hit if segment else memory_hit
        with self.store.read() as db:
            return [project(row) for row in db.execute(f"{select} WHERE {condition}", params)]

    def ids(self, filters: dict, *, segment: bool = False) -> set[str]:
        return {hit["id"] for hit in self.hits(filters, segment=segment)}

    def test_projects_intersect_member_and_kind_grants_for_both_tables(self) -> None:
        for segment in (False, True):
            with self.subTest(segment=segment):
                save = self.note if segment else self.save
                mine = save("本人")
                team = save("共享", layer="team", person="管理", project="")
                other = save("授权", person="乙")
                save("另一种类型", person="乙", kind="clipboard" if segment else "preference")
                save("另一个项目", person="乙", project="B")
                save("未授予公共条目", person="乙", project="")
                save("别人", person="丙")
                save("越界", person="管理", layer="team", project="B")
                self.assertEqual(self.ids(self.member, segment=segment), {mine, team})
                grants = {"乙": {"projects": ["A", "B"], "kinds": ["note" if segment else "decision"]}}
                allowed = {**self.member, "member_scopes": grants}
                self.assertEqual(self.ids(allowed, segment=segment), {mine, team, other})
                self.assertEqual(self.ids(dict(allowed, person="乙"), segment=segment), {other})
                self.assertEqual(self.ids(dict(allowed, layer="member"), segment=segment), {other, mine})
                self.assertEqual(self.ids(dict(allowed, projects=[]), segment=segment), set())
                bot = {"include_team": True, "projects": [""]}
                self.assertEqual(self.ids(bot, segment=segment), {team})
                self.assertFalse(self.ids({"member_persons": []}, segment=segment))
                self.assertFalse(self.ids({"member_persons": ["乙' OR 1=1 --"]}, segment=segment))
                self.assertEqual(len(self.ids({}, segment=segment)), 8)

    def test_grant_uses_public_memory_kind_and_actual_segment_source_type(self) -> None:
        flow = self.save("团队约定", person="乙", kind="workflow")
        self.save("未授权", person="乙", kind="skill")
        note = self.note("授权笔记", person="乙")
        self.note("未授权剪贴板", person="乙", kind="clipboard")
        filters = {"member_scopes": {"乙": {"projects": [], "kinds": ["workflow", "note"]}}}
        self.assertEqual(self.ids(filters), {flow})
        self.assertEqual(self.ids(filters, segment=True), {note})
        self.assertFalse(self.ids(dict(filters, source_type=["clipboard"]), segment=True))
        self.assertFalse(self.ids({"member_scopes": {"乙": {"kinds": ["decision"]}}}, segment=True))

    def test_session_memory_has_to_match_key_and_requested_scope(self) -> None:
        shared = self.save("库级", session_id="s1")
        all_projects = self.save("全局", scope="global")
        one = self.save("交谈", scope="session", session_id="s1")
        self.save("另一交谈", scope="session", session_id="s2")
        self.assertEqual(self.ids({}), {shared, all_projects})
        self.assertEqual(self.ids({"sessionKey": "s1"}), {shared, all_projects, one})
        self.assertEqual(self.ids({"session_id": "s1", "scope_filter": ["session"]}), {one})
        self.assertFalse(self.ids({"scope_filter": ["session"]}))
        self.assertFalse(self.ids({"scope_filter": []}))
        self.assertEqual(self.ids({"scope_filter": ["global"]}), {all_projects})
        with self.assertRaises(ValueError):
            self.ids({"scope_filter": ["bogus"]})
        a = self.note("来自会话", session_key="s1")
        self.note("来自其他会话", session_key="s2")
        self.assertEqual(self.ids({"sessionKey": "s1"}, segment=True), {a})
        self.assertFalse(self.ids({"scope_filter": ["global"]}, segment=True))

    def test_public_projection_and_device_origin_time_filters(self) -> None:
        device = {"id": "pc-A", "type": "pc", "platform": "desktop", "secret": "内部字段"}
        meta = {"device": device, "agent": "agent-A", "extra": "内部字段"}
        mid = self.save("答复用中文", metadata=meta, subject="偏好")
        self.save("用英文", metadata=meta, subject="偏好", occurred=LATER)
        self.save("手机", metadata={"agent": "pc-A", "device": {"id": "phone-A", "type": "phone"}})
        old = self.save("历史", metadata={"agent": "pc-A"})
        sid = self.note("原文", device=device, agent="agent-A")
        self.note("其他", device={"id": "pc-B", "type": "pc"})
        filters = dict(device_id="pc-A", device_type="pc", between=[AT, AT])
        self.assertEqual(self.ids({"device_id": "pc-A", "between": [AT, AT]}), {mid, old})
        for segment in (False, True):
            row, = self.hits(filters, segment=segment)
            self.assertEqual(row["id"], sid if segment else mid)
            self.assertEqual((row["person"], row["project"], row["layer"]), ("甲", "A", "member"))
            self.assertEqual((row["occurredAt"], row["agent"], row["device"]["id"]), (AT, "agent-A", "pc-A"))
            self.assertNotIn("内部字段", json.dumps(row, ensure_ascii=False))
            self.assertFalse(self.ids(dict(filters, origins=["model"]), segment=segment))
            if segment:
                self.assertEqual((row["type"], row["kind"], row["sourceType"]), ("record", "record", "note"))
                self.assertEqual(row["origin"], "import")
                self.assertFalse(self.ids(dict(filters, origins=["agent"]), segment=True))
            else:
                self.assertTrue(row["conflictGroup"])
                self.assertTrue(row["conflict"])
                self.assertEqual((row["sourceTier"], row["confidence"], row["subject"]), ("direct", 1.0, "偏好"))
        untimed = self.save("没有事件时间", occurred="")
        now = self.core.get(untimed).recorded_at
        self.assertEqual(self.ids({"between": [now, now]}), {untimed})

    def test_inactive_or_expired_rows_never_enter_candidates(self) -> None:
        old = self.save("旧值")
        current = self.save("改口", supersedes=old)
        self.core.archive(self.save("已归档"))
        timed = self.save("过期")
        segment = self.note("过期片段")
        self.core.archive_segment(self.note("归档片段"))
        with self.core.write() as db:
            db.execute("UPDATE memories SET valid_to='2000-01-01' WHERE id=?", (timed,))
            db.execute("UPDATE segments SET expires_at='2000-01-01' WHERE id=?", (segment,))
        self.assertEqual(self.ids({}), {current})
        self.assertFalse(self.ids({}, segment=True))

    def test_brief_applies_visibility_before_limit_and_sections_are_independent(self) -> None:
        mine = self.save("本人内容")
        later = self.save("已授权内容", person="乙", occurred=LATER)
        for i in range(4):
            self.save(f"无权的更新内容{i}", person="丙", occurred="2026-04-01")
        pinned = self.save("置顶流程", layer="team", kind="workflow", metadata={"pinned": True})
        support = self.save("多人确认", layer="team", kind="fact", metadata={"support": 9})
        self.save("团队材料", layer="team", kind="fact")
        with self.store.read() as db:
            rows, more = brief(db, self.member, 1)
            self.assertEqual(([item["id"] for item in rows], more), ([mine], False))
            both = dict(self.member, member_persons=["甲", "乙"])
            rows, more = brief(db, both, 1)
            self.assertEqual(([item["id"] for item in rows], more), ([later], True))
            rows, more = brief(db, dict(both, section="member"), 1)
            self.assertEqual(([item["id"] for item in rows], more), ([mine], False))
            rows, more = brief(db, dict(both, section="team"), 2)
            self.assertEqual(([item["id"] for item in rows], more), ([pinned, support], True))
            self.assertEqual(brief(db, {"include_team": True, "section": "member", "owner": "甲"}, 1), ([], False))

    def test_default_brief_omits_model_and_unreviewed_experiences(self) -> None:
        model = self.save("抽取偏好", kind="preference")
        approved = self.save("已通过", kind="experience", metadata={"status": "approved"})
        self.save("无审批", kind="experience")
        self.save("待审批", kind="experience", metadata={"status": "pending"})
        with self.core.write() as db:
            db.execute("UPDATE memories SET origin='model' WHERE id=?", (model,))
        with self.store.read() as db:
            self.assertEqual(brief(db, self.member, 5), ([], False))
            rows, _ = brief(db, dict(self.member, origins=["model"]), 5)
            self.assertEqual([row["id"] for row in rows], [model])
            rows, _ = brief(db, dict(self.member, kinds=["experience"]), 5)
            self.assertEqual([row["id"] for row in rows], [approved])

    def test_checkpoint_replacement_is_atomic_private_redacted_and_revokes_evidence(self) -> None:
        with self.core.write() as db:
            a = checkpoint(db, "甲", "s", "A", "测试验证码 365478", [{"text": "验证码为 546744", "kind": "下一步"}])
            b = checkpoint(db, "乙", "s", "A", "乙的交接")
            c = checkpoint(db, "甲", "s", "B", "其他项目")
            d = checkpoint(db, "甲", "s2", "A", "另一会话")
        with self.store.read() as db:
            row, = latest(db, "甲", "s", "A")
            self.assertEqual(row["id"], a["id"])
            self.assertIn("<验证码>", row["content"])
            self.assertIn("<验证码>", row["items"][0]["text"])
            self.assertFalse(latest(db, "丙", "s", "A"))
            self.assertFalse(latest(db, "甲", "s", ""))
            self.assertEqual(latest(db, "乙", "s", "A")[0]["id"], b["id"])
            self.assertEqual(latest(db, "甲", "s", "B")[0]["id"], c["id"])
            self.assertEqual(latest(db, "甲", "s2", "A")[0]["id"], d["id"])
        self.assertFalse(self.ids({}, segment=True))
        self.assertEqual(self.ids(dict(self.member, member_persons=["甲", "乙"]), segment=True), {a["id"], d["id"]})
        mid = self.save("需复查", evidence=(a["id"],))
        with self.assertRaises(RuntimeError), self.core.write() as db:
            checkpoint(db, "甲", "s", "A", "模拟失败")
            raise RuntimeError("回滚")
        self.assertEqual(self.core.evidence(mid), [a["id"]])
        with self.core.write() as db:
            saved = checkpoint(db, "甲", "s", "A", "明日更新", days=0)
            self.assertEqual(saved["replaced"], a["id"])
            self.assertEqual(latest(db, "甲", "s", "A")[0]["id"], saved["id"])
        self.assertEqual(self.core.evidence(mid), [])
        self.assertTrue(self.core.get(mid).metadata["no_evidence"])
        self.assertEqual(self.core.segment(a["id"])["status"], "archived")
        with self.core.write() as db:
            db.execute("UPDATE segments SET expires_at='2001-01-01' WHERE id=?", (saved["id"],))
            self.assertFalse(latest(db, "甲", "s", "A"))

    def test_concurrent_checkpoints_leave_one_active_row(self) -> None:
        def write(i: int) -> dict:
            with self.core.write() as db:
                return checkpoint(db, "甲", "s", "A", f"交接{i}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            saved = list(pool.map(write, range(8)))
        self.assertEqual(sum("replaced" in row for row in saved), 7)
        with self.store.read() as db:
            latest_id = latest(db, "甲", "s", "A")[0]["id"]
        self.assertEqual(self.ids(self.member, segment=True), {latest_id})

    def test_checkpoint_is_not_a_normal_turn_and_grant_does_not_expand_to_it(self) -> None:
        from linkeemem.core.recall import rank

        note = "海星展板交接原文"
        first = self.core.checkpoint("甲", "s", "A", note)["id"]
        ref = self.core.checkpoint("甲", "s", "A", note)["id"]
        self.assertNotEqual(first, ref)
        mid = self.save("海星展板复核", evidence=(ref,))
        with self.store.read() as db:
            for owner in ("甲", "乙"):
                filters = {"owner": owner, "member_persons": ["甲", "乙"]}
                memories, segments = rank(db, "海星展板", filters, top_k=5)
                self.assertEqual([m["id"] for m in memories], [mid])
                public = [ref] if owner == "甲" else []
                self.assertEqual([s["id"] for s in segments], public)
                self.assertEqual([s["id"] for s in memories[0]["_quotes"]], public)

        conversation = [{"type": "conversation", "data": {"role": "assistant", "content": note}, "timestamp": AT}]
        ordinary = self.core.ingest(conversation, person="甲", project="A", session_key="s", raw_turn=True)
        self.assertEqual(ordinary["written"], 1)
        self.assertNotIn(ref, ordinary["ids"])
        self.assertEqual(self.core.latest("甲", "s", "A")[0]["id"], ref)

    def test_v1_v2_reads_do_not_force_an_upgrade(self) -> None:
        for version in (1, 2):
            path = self.path.with_name(f"v{version}.db")
            with closing(sqlite3.connect(path)) as db, db:
                _create_v1(db)
                if version == 2:
                    _segments_v2(db)
                    db.execute("UPDATE schema_meta SET value='2' WHERE key='core_version'")
                db.execute("INSERT INTO memories(id,text,kind,public_kind) VALUES ('old','原有决定','decision','decision')")
            with Store(path).read() as db:
                self.assertEqual(brief(db, {}, 1)[0][0]["id"], "old")
                self.assertEqual(latest(db, "甲", "s", "A"), [])
            self.assertEqual(Store(path).version(), version)
