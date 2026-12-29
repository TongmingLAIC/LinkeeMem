"""团队记忆候选的审核闸门。

模型汇总（memory_rollup_commit）在团队模式下先写成待审核候选，管理员通过前不会进入任何人的召回；
管理员通过后才成为全员可见的团队记忆；驳回的候选保留记录但不再召回；通过时可指定 supersedes 替换旧团队记忆。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import ADMIN_TOKEN, admin_get, mcp_call, mcp_init  # noqa: E402
from test_materials import FACTS, add_document, listed, team  # noqa: E402

from linkeemem import admin_data  # noqa: E402

ROLLUP = json.dumps(
    {"items": [{"content": "团队发布前先跑数据库迁移", "kind": "decision", "people": ["zhangsan"]}]},
    ensure_ascii=False,
)
ROLLUP_2 = json.dumps(
    {"items": [{"content": "团队发布改为周二进行", "kind": "decision", "people": ["zhangsan"]}]},
    ensure_ascii=False,
)

_LINE = re.compile(r"^\[(c\d+)\] \[[^\]]*\] (.*)$")


def labels_for(asked: dict, content: str) -> list[str]:
    """在 memory_rollup 的提示词里找到正文为 content 的候选编号。"""
    labels = []
    for line in str(asked.get("prompt") or "").splitlines():
        match = _LINE.match(line)
        if match and match.group(2).strip() == content.strip():
            labels.append(match.group(1))
    return labels


def commit_rollup(
    world, admin, content: str, *, people=("zhangsan",), kind: str = "decision",
    audience: dict | None = None, conflict: bool | None = None, query: str | None = None,
) -> dict:
    """按 develop 的汇总契约提交：先给每位来源人留一条已批准共享的记录，memory_rollup 拿 rollupId，再带 sources 提交。

    来源记录留在个人层（shared 已批准）：团队层召回与候选列表都不包含它们，但被来源人自己的成员视图看到；
    需要成员视图干净的测试请选一个不在断言范围里的人做来源人。
    """
    source_ids = []
    for person in people:
        saved = mcp_call(world.transport, world.admin, admin, "memory_save", {
            "content": content, "person": person, "kind": "fact",
            "metadata": {"shared": True, "shareStatus": "approved"},
        })
        source_ids.append(saved["id"])
    asked = mcp_call(world.transport, world.admin, admin, "memory_rollup", {"query": query or content})
    assert asked.get("needsModel"), asked
    labels = labels_for(asked, content)
    assert labels, (asked, content)
    item: dict = {"content": content, "kind": kind, "sources": labels}
    if audience is not None:
        item["audience"] = audience
    if conflict is True:
        item["conflict"] = True
    output = json.dumps({"items": [item]}, ensure_ascii=False)
    committed = mcp_call(world.transport, world.admin, admin, "memory_rollup_commit",
                         {"output": output, "rollupId": asked["rollupId"]})
    committed["_sourceIds"] = source_ids
    return committed


def admin_post(transport, path: str, payload: dict):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return transport.handle(
        "POST",
        path,
        {"Authorization": f"Bearer {ADMIN_TOKEN}", "Content-Type": "application/json", "Content-Length": str(len(raw))},
        raw,
    )


def admin_json(transport, path: str, payload: dict) -> dict:
    res = admin_post(transport, path, payload)
    assert res.status == 200, (res.status, res.body)
    return json.loads(res.body.decode("utf-8"))


def require_review(world, mode: str = "review") -> None:
    """设置库的 team.publish 策略：review 全部待审、off 仅管理员可写、auto 自动分级。"""
    admin_json(world.transport, "/admin/settings", {"workspace": "alpha", "settings": {"team.publish": mode}})


def raw_call(transport, token: str, session: str, tool: str, arguments: dict) -> dict:
    res = transport.handle(
        "POST",
        "/mcp",
        {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Mcp-Session-Id": session,
            "Content-Length": str(len(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                                   "params": {"name": tool, "arguments": arguments}}, ensure_ascii=False).encode("utf-8"))),
        },
        json.dumps(
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
            ensure_ascii=False,
        ).encode("utf-8"),
    )
    assert res.status == 200, (res.status, res.body)
    return json.loads(res.body.decode("utf-8"))["result"]


def recalled(transport, token: str, session: str, query: str, **extra) -> list[dict]:
    body = mcp_call(transport, token, session, "memory_recall", {"query": query, "top_k": 20, **extra})
    return body["results"]


class TeamMemoryReviewTests(unittest.TestCase):
    def test_rollup_candidate_waits_for_admin_approval(self):
        with team() as world:
            require_review(world)
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            committed = commit_rollup(world, admin, "团队发布前先跑数据库迁移", people=("zhangsan",))
            self.assertEqual(committed["reviewStatus"], "pending")
            candidate_id = committed["results"][0]["id"]

            # 待审候选对普通成员不可见，也读不到；管理员带 include_pending 能看到。
            self.assertEqual(recalled(world.transport, world.member, member, "发布", layer="team"), [])
            admin_view = recalled(world.transport, world.admin, admin, "发布", layer="team", include_pending=True)
            self.assertIn(candidate_id, [item["id"] for item in admin_view])
            self.assertEqual(admin_view[0]["reviewStatus"], "pending")
            denied = raw_call(world.transport, world.member, member, "memory_get", {"id": candidate_id})
            self.assertTrue(denied.get("isError"))

            listed = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha")["items"]
            self.assertEqual([item["id"] for item in listed], [candidate_id])

            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": candidate_id})
            seen = recalled(world.transport, world.member, member, "发布", layer="team")
            self.assertEqual([item["id"] for item in seen], [candidate_id])
            self.assertEqual(seen[0]["reviewStatus"], "approved")

    def test_rejected_candidate_stays_out_of_recall(self):
        with team() as world:
            require_review(world)
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            committed = commit_rollup(world, admin, "团队发布前先跑数据库迁移", people=("zhangsan",))
            candidate_id = committed["results"][0]["id"]
            admin_json(world.transport, "/admin/team-proposals/reject",
                       {"workspace": "alpha", "id": candidate_id, "reason": "重复"})
            self.assertEqual(recalled(world.transport, world.member, member, "发布", layer="team"), [])
            self.assertEqual(recalled(world.transport, world.admin, admin, "发布", layer="team", include_pending=True), [])
            rejected = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha&state=rejected")["items"]
            self.assertEqual([(item["id"], item["rejectedReason"]) for item in rejected], [(candidate_id, "重复")])

    def test_approval_with_supersedes_retires_the_old_team_memory(self):
        with team() as world:
            require_review(world)
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            old = mcp_call(world.transport, world.admin, admin, "memory_save",
                           {"content": "团队发布在周一进行", "kind": "decision", "layer": "team"})
            old_id = old["id"]
            committed = commit_rollup(world, admin, "团队发布改为周二进行", people=("zhangsan",))
            new_id = committed["results"][0]["id"]
            approved = admin_json(world.transport, "/admin/team-proposals/approve",
                                  {"workspace": "alpha", "id": new_id, "supersedes": old_id})
            self.assertEqual(approved["superseded"], old_id)
            contents = [item["content"] for item in recalled(world.transport, world.member, member, "发布", layer="team")]
            self.assertIn("团队发布改为周二进行", contents)
            self.assertNotIn("团队发布在周一进行", contents)
            old_row = admin_data.get_memory("alpha", old_id)
            self.assertEqual(old_row["recordStatus"], "archived")
            self.assertEqual(old_row["supersedes"], "")
            new_row = admin_data.get_memory("alpha", new_id)
            self.assertEqual(new_row["supersedes"], old_id)

    def test_personal_mode_keeps_rollup_live_and_hides_review_endpoints(self):
        with team() as world:
            # 个人模式（未启用团队令牌）走同一条 commit_team 路径，直接生效。
            from linkeemem.auth import current_auth

            token = current_auth.set(None)
            try:
                world.server.call_tool("memory_save", {"content": "发布前先跑数据库迁移", "layer": "team"})
                asked = world.server.call_tool("memory_rollup", {"query": "发布"})
                output = json.dumps(
                    {"items": [{"content": "团队发布前先跑数据库迁移", "kind": "decision", "sources": ["c1"]}]},
                    ensure_ascii=False,
                )
                answer = world.server.call_tool("memory_rollup_commit",
                                                {"output": output, "rollupId": asked["rollupId"]})
            finally:
                current_auth.reset(token)
            self.assertNotIn("reviewStatus", answer)
            self.assertNotIn("note", answer)


class TeamMemoryFlagAndConflictTests(unittest.TestCase):
    def test_a_member_flag_hides_the_team_memory_until_admin_resolves_it(self):
        with team() as world:
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            saved = mcp_call(world.transport, world.admin, admin, "memory_save",
                             {"content": "团队发布在周一进行", "kind": "decision", "layer": "team"})
            item_id = saved["id"]
            self.assertEqual(len(recalled(world.transport, world.member, member, "发布", layer="team")), 1)

            flagged = mcp_call(world.transport, world.member, member, "memory_flag",
                               {"id": item_id, "reason": "上周已改成周二"})
            self.assertTrue(flagged["flagged"])
            self.assertEqual(recalled(world.transport, world.member, member, "发布", layer="team"), [])
            listed = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha&state=flagged")["items"]
            self.assertEqual([item["id"] for item in listed], [item_id])
            self.assertEqual(listed[0]["flags"][0]["reason"], "上周已改成周二")

            kept = admin_json(world.transport, "/admin/team-proposals/resolve-flag",
                              {"workspace": "alpha", "id": item_id, "action": "keep"})
            self.assertEqual(kept["resolution"], "keep")
            self.assertEqual(len(recalled(world.transport, world.member, member, "发布", layer="team")), 1)

            mcp_call(world.transport, world.member, member, "memory_flag", {"id": item_id, "reason": "仍然不对"})
            archived = admin_json(world.transport, "/admin/team-proposals/resolve-flag",
                                  {"workspace": "alpha", "id": item_id, "action": "archive"})
            self.assertEqual(archived["recordStatus"], "archived")
            self.assertEqual(recalled(world.transport, world.member, member, "发布", layer="team"), [])

    def test_rollup_keeps_source_ids_and_flags_conflicting_candidates(self):
        with team() as world:
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            source = mcp_call(world.transport, world.admin, admin, "memory_save", {
                "content": "团队发布在周一进行", "person": "zhangsan", "kind": "fact",
                "metadata": {"shared": True, "shareStatus": "approved"},
            })
            mcp_call(world.transport, world.admin, admin, "memory_save",
                     {"content": "团队发布在周一进行，地点在三楼", "kind": "decision", "layer": "team"})
            asked = mcp_call(world.transport, world.admin, admin, "memory_rollup", {"query": "发布"})
            labels = labels_for(asked, "团队发布在周一进行")
            self.assertTrue(labels)
            output = json.dumps(
                {"items": [{"content": "团队发布在周一进行，地点在四楼", "kind": "decision",
                            "sources": labels[:1], "conflict": False}]},
                ensure_ascii=False,
            )
            committed = mcp_call(world.transport, world.admin, admin, "memory_rollup_commit",
                                 {"output": output, "rollupId": asked["rollupId"]})
            candidate_id = committed["results"][0]["id"]
            listed = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha")["items"]
            candidate = next(item for item in listed if item["id"] == candidate_id)
            self.assertEqual(candidate["sourceIds"], [source["id"]])
            # 与已发布的团队记忆高度相近：提示冲突并要求裁决，直接通过被拒绝。
            self.assertEqual(len(candidate["conflicts"]), 1)
            refused = admin_post(world.transport, "/admin/team-proposals/approve",
                                 {"workspace": "alpha", "id": candidate_id})
            self.assertEqual(refused.status, 400)
            old_id = candidate["conflicts"][0]
            admin_json(world.transport, "/admin/team-proposals/approve",
                       {"workspace": "alpha", "id": candidate_id, "supersedes": old_id})
            self.assertEqual(admin_data.get_memory("alpha", old_id)["recordStatus"], "archived")

    def test_conflict_item_from_the_model_is_marked_for_review(self):
        with team() as world:
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            committed = commit_rollup(world, admin, "周会时间有分歧：张三说周三，李四说周四",
                                      people=("zhangsan", "lisi"), kind="summary", conflict=True)
            candidate_id = committed["results"][0]["id"]
            listed = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha")["items"]
            candidate = next(item for item in listed if item["id"] == candidate_id)
            self.assertEqual(sorted(candidate["sourceIds"]), sorted(committed["_sourceIds"]))
            self.assertEqual(recalled(world.transport, world.member, member, "周会", layer="team"), [])


class TeamMemoryValidityTests(unittest.TestCase):
    def test_expired_team_memory_leaves_recall_but_stays_readable(self):
        with team() as world:
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            expired = mcp_call(world.transport, world.admin, admin, "memory_save",
                               {"content": "本周发布改到周四", "kind": "decision", "layer": "team",
                                "validFrom": "2026-01-01T00:00:00Z", "validTo": "2026-01-08T00:00:00Z"})
            current = mcp_call(world.transport, world.admin, admin, "memory_save",
                               {"content": "发布统一在周五", "kind": "decision", "layer": "team",
                                "validTo": "2099-01-01T00:00:00Z"})
            future = mcp_call(world.transport, world.admin, admin, "memory_save",
                              {"content": "明年发布改到周一", "kind": "decision", "layer": "team",
                               "validFrom": "2099-01-01T00:00:00Z"})
            seen = {item["id"] for item in recalled(world.transport, world.member, member, "发布", layer="team")}
            self.assertIn(current["id"], seen)
            self.assertNotIn(expired["id"], seen)
            self.assertNotIn(future["id"], seen)
            got = mcp_call(world.transport, world.admin, admin, "memory_get", {"id": expired["id"]})
            self.assertTrue(got["found"])
            self.assertEqual(got["item"]["validTo"], "2026-01-08T00:00:00+00:00")

    def test_validity_bounds_are_validated_and_approval_can_set_them(self):
        with team() as world:
            require_review(world)
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            bad = raw_call(world.transport, world.admin, admin, "memory_save",
                           {"content": "时间倒置", "layer": "team",
                            "validFrom": "2026-02-01T00:00:00Z", "validTo": "2026-01-01T00:00:00Z"})
            self.assertTrue(bad.get("isError"))
            committed = commit_rollup(world, admin, "团队发布前先跑数据库迁移", people=("zhangsan",))
            candidate_id = committed["results"][0]["id"]
            refused = admin_post(world.transport, "/admin/team-proposals/approve",
                                 {"workspace": "alpha", "id": candidate_id,
                                  "validFrom": "2026-02-01T00:00:00Z", "validTo": "2026-01-01T00:00:00Z"})
            self.assertEqual(refused.status, 400)
            approved = admin_json(world.transport, "/admin/team-proposals/approve",
                                  {"workspace": "alpha", "id": candidate_id, "validTo": "2026-01-01T00:00:00Z",
                                   "validFrom": "2025-01-01T00:00:00Z"})
            self.assertEqual(approved["validTo"], "2026-01-01T00:00:00+00:00")
            self.assertEqual(recalled(world.transport, world.member, member, "发布", layer="team"), [])


class DreamMaterialReviewTests(unittest.TestCase):
    def test_facts_drawn_from_a_document_wait_for_review_in_team_mode(self):
        with team([FACTS]) as world:
            require_review(world)
            add_document(world)
            world.server.evolution.dream_once()
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            self.assertEqual(recalled(world.transport, world.member, member, "数据库迁移", layer="team"), [])
            proposals = admin_get(world.transport, ADMIN_TOKEN, "/admin/team-proposals?workspace=alpha")["items"]
            self.assertEqual(sorted(item["content"] for item in proposals), ["上线后观察一小时", "发布前先跑数据库迁移"])
            self.assertTrue(all(item["reviewStatus"] == "pending" for item in proposals))
            self.assertTrue(all(item["submittedBy"] == "dream" for item in proposals))
            # 管理端素材计数仍能找回这些候选。
            self.assertEqual(listed(world)[0]["memoriesTotal"], 2)

            first = proposals[0]["id"]
            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": first})
            seen = recalled(world.transport, world.member, member, "发布 上线", layer="team")
            self.assertEqual([item["id"] for item in seen], [first])


class TeamReviewPolicyTests(unittest.TestCase):
    def test_auto_publishes_single_source_as_provisional_and_conflicts_as_pending(self):
        with team() as world:
            zhang_jwt = world.member
            zhang = mcp_init(world.transport, zhang_jwt, {"name": "KeeCo", "version": "1.0"})
            lisi_jwt = world.issue("lisi")
            lisi = mcp_init(world.transport, lisi_jwt, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            own = mcp_call(world.transport, zhang_jwt, zhang, "memory_save",
                           {"content": "发布前先跑数据库迁移", "kind": "decision"})
            shared = mcp_call(world.transport, zhang_jwt, zhang, "memory_share", {"id": own["id"]})
            self.assertEqual(shared["status"], "shared")
            self.assertEqual(shared["reviewStatus"], "provisional")
            team_id = shared["teamId"]
            hits = recalled(world.transport, lisi_jwt, lisi, "迁移", layer="team")
            self.assertEqual([item["id"] for item in hits], [team_id])
            self.assertEqual(hits[0]["reviewStatus"], "provisional")
            self.assertTrue(hits[0]["unverified"])
            self.assertEqual(hits[0]["submittedBy"], "zhangsan")
            self.assertIn("validTo", hits[0])
            # 待验证的单来源条目不会进入别人的汇总来源。
            asked = mcp_call(world.transport, lisi_jwt, lisi, "memory_rollup", {"query": "迁移"})
            self.assertNotIn("[team]", str(asked.get("prompt") or ""))

            # 另一位成员确认后自动转正，清除待验证有效期。
            confirmed = mcp_call(world.transport, lisi_jwt, lisi, "memory_confirm", {"id": team_id})
            self.assertTrue(confirmed.get("promoted"))
            hits = recalled(world.transport, lisi_jwt, lisi, "迁移", layer="team")
            self.assertEqual(hits[0]["reviewStatus"], "approved")
            self.assertNotIn("unverified", hits[0])
            self.assertNotIn("validTo", hits[0])

            # 冲突或模型标记为有分歧的条目仍进入待审。
            tricky = commit_rollup(world, admin, "周会时间有分歧：张三说周三，李四说周四",
                                   people=("zhangsan", "lisi"), kind="summary", conflict=True)
            self.assertEqual(tricky["reviewStatus"], "pending")
            self.assertEqual(recalled(world.transport, lisi_jwt, lisi, "周会", layer="team"), [])

    def test_independent_rollup_from_another_member_promotes_provisional(self):
        with team() as world:
            zhang = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            lisi_jwt = world.issue("lisi")
            lisi = mcp_init(world.transport, lisi_jwt, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            own = mcp_call(world.transport, world.member, zhang, "memory_save",
                           {"content": "发布前先跑数据库迁移", "kind": "decision"})
            shared = mcp_call(world.transport, world.member, zhang, "memory_share", {"id": own["id"]})
            team_id = shared["teamId"]

            # 李四有自己已批准共享的来源，独立汇总出同一结论。
            mcp_call(world.transport, world.admin, admin, "memory_save", {
                "content": "发布前先跑数据库迁移", "person": "lisi", "kind": "decision",
                "metadata": {"shared": True, "shareStatus": "approved"},
            })
            asked = mcp_call(world.transport, lisi_jwt, lisi, "memory_rollup", {"query": "数据库迁移"})
            labels = labels_for(asked, "发布前先跑数据库迁移")
            self.assertTrue(labels)
            output = json.dumps(
                {"items": [{"content": "发布前先跑数据库迁移", "kind": "decision", "sources": labels[:1]}]},
                ensure_ascii=False,
            )
            committed = mcp_call(world.transport, lisi_jwt, lisi, "memory_rollup_commit",
                                 {"output": output, "rollupId": asked["rollupId"]})
            self.assertEqual(committed["reviewStatus"], "approved")
            self.assertTrue(committed["results"][0].get("promoted"))
            self.assertEqual(committed["results"][0]["id"], team_id)
            hits = recalled(world.transport, world.member, zhang, "迁移", layer="team")
            self.assertEqual(hits[0]["reviewStatus"], "approved")
            self.assertNotIn("unverified", hits[0])

    def test_review_policy_gates_everything_and_off_blocks_member_writes(self):
        with team() as world:
            zhang = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            require_review(world, "review")
            gated = commit_rollup(world, admin, "发布前先跑数据库迁移", people=("zhangsan",))
            self.assertEqual(gated["reviewStatus"], "pending")
            self.assertEqual(recalled(world.transport, world.member, zhang, "迁移", layer="team"), [])
            own = mcp_call(world.transport, world.member, zhang, "memory_save", {"content": "客户回访先发短信"})
            pending = mcp_call(world.transport, world.member, zhang, "memory_share", {"id": own["id"]})
            self.assertEqual(pending["status"], "pending")

            require_review(world, "off")
            denied = raw_call(world.transport, world.member, zhang, "memory_share", {"id": own["id"]})
            self.assertTrue(denied.get("isError"))
            # 管理员仍可写入团队层。
            committed = commit_rollup(world, admin, "周会改到周四", people=("zhangsan",))
            self.assertEqual(committed["reviewStatus"], "approved")

    def test_two_members_flagging_a_memory_archives_it_automatically(self):
        with team() as world:
            zhang = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            lisi_jwt = world.issue("lisi")
            lisi = mcp_init(world.transport, lisi_jwt, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            saved = mcp_call(world.transport, world.admin, admin, "memory_save",
                             {"content": "团队发布在周一进行", "kind": "decision", "layer": "team"})
            item_id = saved["id"]
            first = mcp_call(world.transport, world.member, zhang, "memory_flag",
                             {"id": item_id, "reason": "上周已改成周二"})
            self.assertFalse(first.get("archived"))
            self.assertEqual(recalled(world.transport, world.member, zhang, "发布", layer="team"), [])
            second = mcp_call(world.transport, lisi_jwt, lisi, "memory_flag",
                              {"id": item_id, "reason": "确实不对"})
            self.assertTrue(second.get("archived"))
            self.assertEqual(admin_data.get_memory("alpha", item_id)["recordStatus"], "archived")
            self.assertEqual(recalled(world.transport, world.member, zhang, "发布", layer="team", include_pending=True), [])

    def test_provisional_audience_group_limits_who_sees_it(self):
        with team() as world:
            cs_jwt = world.issue("wangwu", groups=["cs"])
            cs = mcp_init(world.transport, cs_jwt, {"name": "KeeCo", "version": "1.0"})
            zhang = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            require_review(world, "auto")
            admin_json(world.transport, "/admin/settings",
                       {"workspace": "alpha", "settings": {"team.provisional_audience": "group"}})
            own = mcp_call(world.transport, cs_jwt, cs, "memory_save",
                           {"content": "客服组工单先电话回访再关单", "kind": "workflow"})
            shared = mcp_call(world.transport, cs_jwt, cs, "memory_share", {"id": own["id"]})
            self.assertEqual(shared["reviewStatus"], "provisional")
            self.assertEqual([hit["id"] for hit in recalled(world.transport, cs_jwt, cs, "工单", layer="team")],
                             [shared["teamId"]])
            self.assertEqual(recalled(world.transport, world.member, zhang, "工单", layer="team"), [])

    def test_admin_can_approve_a_provisional_or_pending_share(self):
        with team() as world:
            zhang = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            own = mcp_call(world.transport, world.member, zhang, "memory_save",
                           {"content": "客户回访统一先发短信", "kind": "workflow"})
            shared = mcp_call(world.transport, world.member, zhang, "memory_share", {"id": own["id"]})
            approved = admin_json(world.transport, "/admin/team-proposals/approve",
                                  {"workspace": "alpha", "id": shared["teamId"]})
            self.assertEqual(approved["reviewStatus"], "approved")
            hits = recalled(world.transport, world.member, zhang, "回访", layer="team")
            self.assertEqual(hits[0]["reviewStatus"], "approved")
            self.assertNotIn("unverified", hits[0])

            require_review(world, "review")
            own2 = mcp_call(world.transport, world.member, zhang, "memory_save",
                            {"content": "客户回访要记录结果", "kind": "workflow"})
            pending = mcp_call(world.transport, world.member, zhang, "memory_share", {"id": own2["id"]})
            self.assertEqual(pending["status"], "pending")
            decided = admin_json(world.transport, "/admin/shares/approve",
                                 {"workspace": "alpha", "id": pending["proposal"]})
            self.assertEqual(decided["status"], "shared")
            hits = recalled(world.transport, world.member, zhang, "记录结果", layer="team")
            self.assertEqual([item["id"] for item in hits], [decided["teamId"]])


    def test_approval_with_edited_content_uses_the_admin_version(self):
        with team() as world:
            require_review(world)
            member = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            admin = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            committed = commit_rollup(world, admin, "团队发布前先跑数据库迁移", people=("zhangsan",))
            new_id = committed["results"][0]["id"]
            approved = admin_json(world.transport, "/admin/team-proposals/approve",
                                  {"workspace": "alpha", "id": new_id, "content": "团队发布前先完成数据库迁移并复核"})
            self.assertEqual(approved["id"], new_id)
            contents = [item["content"] for item in recalled(world.transport, world.member, member, "数据库迁移", layer="team")]
            self.assertIn("团队发布前先完成数据库迁移并复核", contents)
            self.assertNotIn("团队发布前先跑数据库迁移", contents)
            row = admin_data.get_memory("alpha", new_id)
            self.assertEqual(row["content"], "团队发布前先完成数据库迁移并复核")
            self.assertEqual(admin_data._load("alpha", new_id)["metadata"]["editedBy"], "admin")


if __name__ == "__main__":
    unittest.main()
