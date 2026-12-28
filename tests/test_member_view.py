"""成员登录页：用自己的团队令牌看自己可见的记忆，以及按可见范围统计的可视化数据。

成员令牌只能看到团队层已通过且未被标记、在有效期内的记忆，自己的个人记忆，和被授权可读的同事记忆；
待审、被标记、已过期和别人的私有记忆看不到。管理员令牌看全库有效记忆；ingestor 不能看；个人模式没有成员视图。
"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import PERSONAL_TOKEN, isolated_env, make_server, mcp_call, mcp_init  # noqa: E402
from test_materials import team  # noqa: E402
from test_team_memory_review import admin_json, admin_post  # noqa: E402

from linkeemem.http_transport import HttpTransport  # noqa: E402

ROLLUP_TEAM = json.dumps({"items": [{"content": "团队发布前先跑数据库迁移", "kind": "decision"}]}, ensure_ascii=False)
ROLLUP_PENDING = json.dumps({"items": [{"content": "团队发布改为周二进行", "kind": "decision"}]}, ensure_ascii=False)


def database(root: Path, workspace: str = "alpha") -> Path:
    return root / "memory" / "storage" / workspace / "memory.db"


def insert_row(path: Path, item_id: str, content: str, *, kind: str = "fact", layer: str = "member",
               person: str = "zhangsan", created_at: float = 1000.0, metadata: dict | None = None) -> None:
    meta = {"layer": layer, "person": person, "origin": "agent", **(metadata or {})}
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO memory_v2 (id, scope, profile, kind, status, content, metadata, created_at, updated_at, "
            "person, layer, occurred_at, origin) VALUES (?, 'profile', 'alpha', ?, 'active', ?, ?, ?, ?, ?, ?, ?, 'agent')",
            (item_id, kind, content, json.dumps(meta, ensure_ascii=False), created_at, created_at, person, layer, created_at),
        )


def member_get(transport: HttpTransport, token: str, path: str):
    return transport.handle("GET", path, {"Authorization": f"Bearer {token}"}, b"")


def member_json(test: unittest.TestCase, transport: HttpTransport, token: str, path: str) -> dict:
    response = member_get(transport, token, path)
    test.assertEqual(response.status, 200, (path, response.body))
    return json.loads(response.body.decode("utf-8"))


class MemberViewTests(unittest.TestCase):
    def test_personal_mode_has_no_member_api(self):
        with isolated_env() as root:
            server = make_server(root)
            transport = HttpTransport(server, PERSONAL_TOKEN)
            try:
                self.assertEqual(member_get(transport, PERSONAL_TOKEN, "/member/me").status, 404)
                self.assertEqual(transport.handle("GET", "/me", {}, b"").status, 404)
                self.assertEqual(transport.handle("GET", "/console/member.js", {}, b"").status, 404)
            finally:
                server.evolution.close()

    def test_member_sees_only_own_team_and_granted_memories(self):
        with team() as world:
            zhangsan = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            own = mcp_call(world.transport, world.member, zhangsan, "memory_save", {"content": "张三喜欢喝龙井茶"})["id"]
            lisi = world.issue("lisi")
            lisi_session = mcp_init(world.transport, lisi, {"name": "KeeCo", "version": "1.0"})
            other = mcp_call(world.transport, lisi, lisi_session, "memory_save", {"content": "李四喜欢喝咖啡"})["id"]
            boss = mcp_init(world.transport, world.admin, {"name": "KeeCo", "version": "1.0"})
            committed = mcp_call(world.transport, world.admin, boss, "memory_rollup_commit", {"output": ROLLUP_TEAM})
            team_id = committed["results"][0]["id"]
            admin_json(world.transport, "/admin/team-proposals/approve", {"workspace": "alpha", "id": team_id})
            pending = mcp_call(world.transport, world.admin, boss, "memory_rollup_commit", {"output": ROLLUP_PENDING})["results"][0]["id"]
            path = database(world.root)
            insert_row(path, "flagged-team", "被成员标记的团队记忆", layer="team", metadata={"reviewStatus": "approved", "flags": [{"by": "lisi", "reason": "存疑"}]})
            insert_row(path, "expired-team", "已过期的团队记忆", layer="team", metadata={"reviewStatus": "approved", "validTo": "2020-01-01T00:00:00+00:00"})

            # 没有授权时：自己的、已通过的团队记忆可见，别人的私有、待审、被标记、过期都不可见。
            seen = member_json(self, world.transport, world.member, "/member/memories?limit=100")
            ids = {item["id"] for item in seen["items"]}
            self.assertEqual(ids, {own, team_id})
            self.assertEqual(seen["total"], 2)

            # 管理员授权张三可读李四之后，李四的记忆也出现。
            res = admin_post(world.transport, "/admin/grants", {"workspace": "alpha", "reader": "zhangsan", "subject": "lisi"})
            self.assertEqual(res.status, 200, res.body)
            seen = member_json(self, world.transport, world.member, "/member/memories?limit=100")
            self.assertEqual({item["id"] for item in seen["items"]}, {own, team_id, other})
            me = member_json(self, world.transport, world.member, "/member/me")
            self.assertEqual((me["person"], me["workspace"], me["readable"]), ("zhangsan", "alpha", ["lisi"]))
            self.assertEqual(me["visible"], 3)

            # 详情只给可见的；别人的私有和待审都查不到。
            detail = member_json(self, world.transport, world.member, f"/member/memory?id={own}")
            self.assertEqual(detail["item"]["content"], "张三喜欢喝龙井茶")
            self.assertEqual(member_get(world.transport, world.member, f"/member/memory?id={pending}").status, 404)
            self.assertEqual(member_get(world.transport, world.member, f"/member/memory?id=flagged-team").status, 404)
            self.assertEqual(member_get(world.transport, world.member, f"/member/memory?id={other}").status, 200)

            # 管理员令牌看全库有效记忆（含待审），团队机器人只看团队层。
            admin_ids = {item["id"] for item in member_json(self, world.transport, world.admin, "/member/memories?limit=100")["items"]}
            self.assertTrue({own, other, team_id, pending}.issubset(admin_ids))
            self.assertNotIn("expired-team", admin_ids)
            bot = world.issue("bot", "team_bot")
            bot_ids = {item["id"] for item in member_json(self, world.transport, bot, "/member/memories?limit=100")["items"]}
            self.assertEqual(bot_ids, {team_id})
            ingestor = world.issue("pipe", "ingestor")
            self.assertEqual(member_get(world.transport, ingestor, "/member/me").status, 403)
            self.assertEqual(world.transport.handle("GET", "/member/me", {}, b"").status, 401)
            self.assertEqual(world.transport.handle("POST", "/member/me", {"Authorization": f"Bearer {world.member}"}, b"{}").status, 405)

    def test_overview_counts_and_filters_respect_visibility(self):
        with team() as world:
            zhangsan = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            mcp_call(world.transport, world.member, zhangsan, "memory_save", {"content": "张三喜欢喝龙井茶", "kind": "preference"})
            mcp_call(world.transport, world.member, zhangsan, "memory_save", {"content": "发布前先跑数据库迁移", "kind": "decision"})
            lisi = world.issue("lisi")
            lisi_session = mcp_init(world.transport, lisi, {"name": "KeeCo", "version": "1.0"})
            mcp_call(world.transport, lisi, lisi_session, "memory_save", {"content": "李四喜欢喝咖啡", "kind": "preference"})
            path = database(world.root)
            from datetime import datetime, timedelta, timezone

            soon_iso = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(timespec="seconds")
            insert_row(path, "soon", "下周过期的团队决定", kind="decision", layer="team", created_at=2000.0,
                       metadata={"reviewStatus": "approved", "validTo": soon_iso})

            overview = member_json(self, world.transport, world.member, "/member/overview")
            self.assertEqual(overview["total"], 3)
            self.assertEqual(overview["layers"], {"team": 1, "mine": 2, "others": 0})
            self.assertEqual([item["id"] for item in overview["expiring"]], ["soon"])
            self.assertEqual(overview["byKind"], {"preference": 1, "decision": 2})
            self.assertEqual(len(overview["trend"]), 90)
            self.assertNotIn("李四喜欢喝咖啡", json.dumps(overview, ensure_ascii=False))

            # 按类型、正文筛选都只在可见范围内。
            filtered = member_json(self, world.transport, world.member, "/member/memories?kind=preference")
            self.assertEqual([item["excerpt"] for item in filtered["items"]], ["张三喜欢喝龙井茶"])
            searched = member_json(self, world.transport, world.member, "/member/memories?q=咖啡")
            self.assertEqual(searched["total"], 0)
            ranked = member_json(self, world.transport, world.member, "/member/memories?sort=recall&limit=1")
            self.assertEqual(ranked["limit"], 1)
            self.assertEqual(len(ranked["items"]), 1)


if __name__ == "__main__":
    unittest.main()
