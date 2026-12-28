"""团队记忆的受众范围、不同视角和多人确认。

同一条内容对不同的人可以有不同但都成立的解读，也可能只适用于某些人或某些小组：
- audience（persons / groups）把团队记忆限定给名单里的人或小组，其他人召回不到、也读不到；
- memory_perspective 让成员并列写下自己的理解，不动正文也不藏这条记忆，管理员在管理端合并或忽略；
- memory_confirm 记录多人确认，审核时能看出这条记忆不是某个人一家之言。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import ADMIN_TOKEN, admin_get, mcp_call, mcp_init  # noqa: E402
from test_materials import team  # noqa: E402
from test_team_memory_review import admin_json, commit_rollup, raw_call, recalled  # noqa: E402


def commit(world, admin, content: str, **extra) -> str:
    committed = commit_rollup(
        world, admin, content,
        people=tuple(extra.get("people") or ("zhangsan",)),
        kind=extra.get("kind", "decision"),
        audience=extra.get("audience"),
    )
    return committed["results"][0]["id"]


class TeamAudienceTests(unittest.TestCase):
    def test_audience_limits_who_can_recall_and_read_the_memory(self):
        with team() as world:
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            lisi = mcp_init(world.transport, world.issue("lisi"), {"name": "KeeCo", "version": "1.0"})
            zhang = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            cs = world.issue("wangwu", groups=["cs"])
            cs_sid = mcp_init(world.transport, cs, {"name": "KeeCo", "version": "1.0"})

            candidate = commit(world, admin, "客服组工单先电话回访再关单",
                               people=["wangwu", "lisi"], audience={"groups": ["cs"]})
            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": candidate})

            # 不在受众里的成员召回不到，也读不到。
            self.assertEqual(recalled(world.transport, world.member, zhang, "工单", layer="team"), [])
            denied = raw_call(world.transport, world.member, zhang, "memory_get", {"id": candidate})
            self.assertTrue(denied.get("isError"))
            # 在 cs 小组里的成员看得到；管理员和团队机器人也看得到。
            self.assertEqual([hit["id"] for hit in recalled(world.transport, cs, cs_sid, "工单", layer="team")], [candidate])
            admin_view = recalled(world.transport, world.admin, admin, "工单", layer="team")
            self.assertEqual([hit["id"] for hit in admin_view], [candidate])
            self.assertEqual(admin_view[0]["audience"], {"persons": [], "groups": ["cs"]})
            bot = world.issue("meeting-bot", "team_bot")
            bot_sid = mcp_init(world.transport, bot, {"name": "KeeCo", "version": "1.0"})
            self.assertEqual([hit["id"] for hit in recalled(world.transport, bot, bot_sid, "工单", layer="team")], [candidate])

    def test_approval_can_narrow_a_proposal_to_named_people(self):
        with team() as world:
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            lisi = world.issue("lisi")
            lisi_sid = mcp_init(world.transport, lisi, {"name": "KeeCo", "version": "1.0"})
            zhang = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            candidate = commit(world, admin, "李四负责每周对账", people=["lisi", "zhangsan"])
            admin_json(world.transport, "/admin/team-proposals/approve",
                       {"workspace": "alpha", "id": candidate, "audience": {"persons": ["lisi"]}})
            self.assertEqual([hit["id"] for hit in recalled(world.transport, lisi, lisi_sid, "对账", layer="team")], [candidate])
            self.assertEqual(recalled(world.transport, world.member, zhang, "对账", layer="team"), [])
            # 面向全团队的条目（audience 为空）谁都看得到。
            other = commit(world, admin, "周会改到周四", people=["lisi", "zhangsan"])
            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": other})
            self.assertIn(other, [hit["id"] for hit in recalled(world.transport, world.member, zhang, "周会", layer="team")])

    def test_member_view_and_brief_follow_audience(self):
        with team() as world:
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            candidate = commit(world, admin, "客服组工单先电话回访再关单", people=["zhangsan", "lisi"],
                               audience={"groups": ["cs"]})
            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": candidate})

            # 成员视图（/member/*）按令牌里的 groups 过滤。
            from linkeemem.auth import AccessGate, AuthContext

            gate = world.transport.gate
            cs_auth = gate.verify(world.issue("wangwu", groups=["cs"]))
            other_auth = gate.verify(world.member)
            self.assertEqual(cs_auth.groups, frozenset({"cs"}))
            from linkeemem import member_views

            cs_items = member_views.visible_memories(cs_auth, world.transport.gate.store, 2_000_000_000.0)
            other_items = member_views.visible_memories(other_auth, world.transport.gate.store, 2_000_000_000.0)
            self.assertEqual([item["id"] for item in cs_items if item["id"] == candidate], [candidate])
            self.assertEqual([item["id"] for item in other_items if item["id"] == candidate], [])
            self.assertEqual(cs_items[0]["audience"], {"persons": [], "groups": ["cs"]})

            # memory_brief 同样按受众收窄。
            cs_sid = mcp_init(world.transport, world.issue("wangwu", groups=["cs"]), {"name": "KeeCo", "version": "1.0"})
            zhang_sid = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            brief_cs = mcp_call(world.transport, world.issue("wangwu", groups=["cs"]), cs_sid,
                                "memory_brief", {"limit": 20, "kinds": ["decision"], "origin": ["agent", "model", "import"]})["results"]
            brief_zhang = mcp_call(world.transport, world.member, zhang_sid,
                                   "memory_brief", {"limit": 20, "kinds": ["decision"], "origin": ["agent", "model", "import"]})["results"]
            self.assertIn(candidate, [hit["id"] for hit in brief_cs])
            self.assertNotIn(candidate, [hit["id"] for hit in brief_zhang])


class TeamPerspectiveTests(unittest.TestCase):
    def test_a_member_perspective_is_kept_beside_the_memory_until_admin_resolves_it(self):
        with team() as world:
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            lisi_jwt = world.issue("lisi")
            lisi = mcp_init(world.transport, lisi_jwt, {"name": "KeeCo", "version": "1.0"})
            zhang = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            candidate = commit(world, admin, "发布前先跑数据库迁移", people=["zhangsan", "lisi"])
            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": candidate})

            added = mcp_call(world.transport, lisi_jwt, lisi, "memory_perspective",
                             {"id": candidate, "content": "只针对主库；报表库只做只读迁移"})
            self.assertEqual(added["perspective"]["status"], "open")
            perspective_id = added["perspective"]["id"]

            # 正文不变，这条记忆照常被召回，召回结果里带上别人的视角。
            hits = recalled(world.transport, world.member, zhang, "迁移", layer="team")
            self.assertEqual(hits[0]["content"], "发布前先跑数据库迁移")
            self.assertEqual(hits[0]["perspectives"], [{"person": "lisi", "content": "只针对主库；报表库只做只读迁移"}])

            # 同一个人再次提交会更新自己那条还没处理的视角，不新增。
            again = mcp_call(world.transport, lisi_jwt, lisi, "memory_perspective",
                             {"id": candidate, "content": "主库必做；报表库只读迁移"})
            self.assertEqual(again["perspective"]["id"], perspective_id)
            listed = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha&state=approved")["items"]
            self.assertEqual(len(listed[0]["perspectives"]), 1)
            self.assertEqual(listed[0]["perspectives"][0]["content"], "主库必做；报表库只读迁移")

            # 管理员合并：改写正文，视角标为已合并，不再出现在召回里。
            merged = admin_json(world.transport, "/admin/team-proposals/resolve-perspective",
                                {"workspace": "alpha", "id": candidate, "perspectiveId": perspective_id,
                                 "action": "merge", "content": "发布前主库先跑数据库迁移；报表库只做只读迁移"})
            self.assertEqual((merged["status"], merged["contentUpdated"]), ("merged", True))
            hits = recalled(world.transport, world.member, zhang, "迁移", layer="team")
            self.assertEqual(hits[0]["content"], "发布前主库先跑数据库迁移；报表库只做只读迁移")
            self.assertNotIn("perspectives", hits[0])
            # 处理过的视角不能再处理。
            repeat = world.transport.handle(
                "POST", "/admin/team-proposals/resolve-perspective",
                {"Authorization": f"Bearer {ADMIN_TOKEN}", "Content-Type": "application/json",
                 "Content-Length": str(len(json.dumps({"workspace": "alpha", "id": candidate,
                                                       "perspectiveId": perspective_id, "action": "dismiss"})))},
                json.dumps({"workspace": "alpha", "id": candidate, "perspectiveId": perspective_id, "action": "dismiss"}).encode(),
            )
            self.assertEqual(repeat.status, 400)

    def test_dismiss_keeps_the_text_and_a_non_team_memory_has_no_perspective(self):
        with team() as world:
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            candidate = commit(world, admin, "发布前先跑数据库迁移", people=["zhangsan", "lisi"])
            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": candidate})
            added = mcp_call(world.transport, world.member, admin, "memory_perspective",
                             {"id": candidate, "content": "仅限生产环境"})
            admin_json(world.transport, "/admin/team-proposals/resolve-perspective",
                       {"workspace": "alpha", "id": candidate, "perspectiveId": added["perspective"]["id"],
                        "action": "dismiss"})
            hits = recalled(world.transport, world.member, admin, "迁移", layer="team")
            self.assertEqual(hits[0]["content"], "发布前先跑数据库迁移")
            self.assertNotIn("perspectives", hits[0])

            saved = mcp_call(world.transport, world.member, admin, "memory_save", {"content": "个人笔记"})
            personal_id = saved["id"]
            denied = raw_call(world.transport, world.member, admin, "memory_perspective",
                              {"id": personal_id, "content": "不该能写"})
            self.assertTrue(denied.get("isError"))


class TeamConfirmationTests(unittest.TestCase):
    def test_confirmations_from_several_people_show_up_for_reviewers(self):
        with team() as world:
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            lisi_jwt = world.issue("lisi")
            lisi = mcp_init(world.transport, lisi_jwt, {"name": "KeeCo", "version": "1.0"})
            candidate = commit(world, admin, "发布前先跑数据库迁移", people=["zhangsan"])
            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": candidate})

            first = mcp_call(world.transport, world.member, admin, "memory_confirm", {"id": candidate})
            second = mcp_call(world.transport, lisi_jwt, lisi, "memory_confirm", {"id": candidate})
            self.assertEqual((first["confirmCount"], second["confirmCount"]), (1, 2))
            # 同一个人再确认一次不会重复计数。
            again = mcp_call(world.transport, world.member, admin, "memory_confirm", {"id": candidate})
            self.assertEqual(again["confirmCount"], 2)

            hits = recalled(world.transport, lisi_jwt, lisi, "迁移", layer="team")
            self.assertEqual(hits[0]["confirmCount"], 2)
            listed = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha&state=approved")["items"]
            self.assertEqual(listed[0]["confirmCount"], 2)
            self.assertEqual(sorted(item["person"] for item in listed[0]["confirmations"]), ["lisi", "zhangsan"])


class SingleSourceTests(unittest.TestCase):
    def test_proposals_backed_by_one_person_are_flagged_for_reviewers(self):
        with team() as world:
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            solo = commit(world, admin, "发布前先跑数据库迁移", people=["zhangsan"])
            shared = commit(world, admin, "周会改到周四", people=["zhangsan", "lisi"])
            listed = {item["id"]: item for item in
                      admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha&state=pending")["items"]}
            self.assertTrue(listed[solo]["singleSource"])
            self.assertFalse(listed[shared]["singleSource"])
            self.assertEqual(listed[solo]["audience"], {"persons": [], "groups": []})
            self.assertEqual(listed[solo]["perspectives"], [])

    def test_rollup_commit_keeps_the_audience_the_model_gave(self):
        with team() as world:
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            candidate = commit(world, admin, "客服组工单先电话回访再关单", people=["wangwu", "lisi"],
                               audience={"persons": [], "groups": ["cs"]})
            listed = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha&state=pending")["items"]
            self.assertEqual(listed[0]["id"], candidate)
            self.assertEqual(listed[0]["audience"], {"persons": [], "groups": ["cs"]})


if __name__ == "__main__":
    unittest.main()
