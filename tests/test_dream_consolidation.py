"""真正的 dreaming：后台整理已有记忆。

规则整理不依赖模型：过期（validTo 已到）归档、同组精确重复只留最新、个人层近似条目合并；
团队层的近似条目和待审/被标记的团队记忆不动；归档只改状态、保留正文和 consolidatedInto。
"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import isolated_env, make_server  # noqa: E402

from linkeemem.evolution.consolidate import consolidate_profile  # noqa: E402


def database(root: Path, profile: str = "shared") -> Path:
    return root / "memory" / "storage" / profile / "memory.db"


def insert_row(path: Path, item_id: str, content: str, *, kind: str = "fact", layer: str = "member",
               person: str = "agent", created_at: float = 1000.0, metadata: dict | None = None) -> None:
    meta = {"layer": layer, "person": person, "origin": "import", **(metadata or {})}
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO memory_v2 (id, scope, profile, kind, status, content, metadata, created_at, updated_at, "
            "person, layer, occurred_at, origin) VALUES (?, 'profile', 'shared', ?, 'active', ?, ?, ?, ?, ?, ?, ?, 'import')",
            (item_id, kind, content, json.dumps(meta, ensure_ascii=False), created_at, created_at, person, layer, created_at),
        )


def rows(path: Path) -> dict[str, tuple[str, dict]]:
    with sqlite3.connect(path) as connection:
        found = connection.execute("SELECT id, status, metadata FROM memory_v2").fetchall()
    return {row[0]: (row[1], json.loads(row[2] or "{}")) for row in found}


class DreamConsolidationTests(unittest.TestCase):
    def test_expired_memory_is_archived_without_a_model(self):
        with isolated_env() as root:
            server = make_server(root)
            try:
                saved = server.call_tool(
                    "memory_save",
                    {"content": "本周值班由张三负责", "kind": "fact", "validTo": "2020-01-01T00:00:00+00:00"},
                    "Agent",
                )
                outcome = server.evolution.dream_once()
                self.assertTrue(outcome["ran"])
                self.assertEqual(outcome["consolidation"][0]["expired"], 1)
                status, meta = rows(database(root))[saved["id"]]
                self.assertEqual(status, "archived")
                self.assertEqual(meta["archivedReason"], "expired")
            finally:
                server.evolution.close()

    def test_exact_duplicates_keep_newest_and_point_to_it(self):
        with isolated_env() as root:
            server = make_server(root)
            try:
                server.call_tool("memory_save", {"content": "初始化", "kind": "fact"}, "Agent")
                path = database(root)
                insert_row(path, "old-dup", "部署在周五。", created_at=1000.0)
                insert_row(path, "new-dup", "部署在周五", created_at=2000.0)
                outcome = server.evolution.dream_once()
                self.assertEqual(outcome["consolidation"][0]["duplicates"], 1)
                found = rows(path)
                self.assertEqual(found["new-dup"][0], "active")
                self.assertEqual(found["old-dup"][0], "archived")
                self.assertEqual(found["old-dup"][1]["archivedReason"], "duplicate")
                self.assertEqual(found["old-dup"][1]["consolidatedInto"], "new-dup")
            finally:
                server.evolution.close()

    def test_near_duplicate_member_memories_are_merged(self):
        with isolated_env() as root:
            server = make_server(root)
            try:
                first = server.call_tool(
                    "memory_save", {"content": "每周五下午三点开项目同步会", "kind": "fact"}, "Agent"
                )
                second = server.call_tool(
                    "memory_save", {"content": "每周五下午三点开项目同步会议", "kind": "fact"}, "Agent"
                )
                self.assertNotEqual(first["id"], second["id"])
                outcome = server.evolution.dream_once()
                self.assertEqual(outcome["consolidation"][0]["merged"], 1)
                found = rows(database(root))
                self.assertEqual(found[second["id"]][0], "active")
                self.assertEqual(found[first["id"]][0], "archived")
                self.assertEqual(found[first["id"]][1]["consolidatedInto"], second["id"])
                recalled = server.call_tool("memory_recall", {"query": "项目同步会", "top_k": 10}, "Agent")
                self.assertEqual([item["id"] for item in recalled["results"]], [second["id"]])
            finally:
                server.evolution.close()

    def test_unrelated_member_memories_stay_separate(self):
        with isolated_env() as root:
            server = make_server(root)
            try:
                first = server.call_tool("memory_save", {"content": "项目用 Python 开发", "kind": "fact"}, "Agent")
                second = server.call_tool("memory_save", {"content": "项目用 Go 语言开发", "kind": "fact"}, "Agent")
                outcome = server.evolution.dream_once()
                self.assertEqual(outcome["consolidation"][0]["merged"], 0)
                found = rows(database(root))
                self.assertEqual(found[first["id"]][0], "active")
                self.assertEqual(found[second["id"]][0], "active")
            finally:
                server.evolution.close()

    def test_team_memories_are_not_merged_but_exact_duplicates_are_removed(self):
        with isolated_env() as root:
            server = make_server(root)
            try:
                server.call_tool("memory_save", {"content": "初始化", "kind": "fact"}, "Agent")
                path = database(root)
                insert_row(path, "team-a", "发布前先跑数据库迁移脚本，避免锁表", layer="team", created_at=2000.0,
                           metadata={"reviewStatus": "approved"})
                insert_row(path, "team-b", "发布前先跑数据库迁移脚本，避免锁表哦", layer="team", created_at=1000.0,
                           metadata={"reviewStatus": "approved"})
                insert_row(path, "team-pending", "上线前备份数据库", layer="team", created_at=3000.0,
                           metadata={"reviewStatus": "pending"})
                insert_row(path, "team-flagged", "上线前备份数据库", layer="team", created_at=2500.0,
                           metadata={"reviewStatus": "approved", "flags": [{"by": "lisi", "reason": "存疑"}]})
                insert_row(path, "team-dup-old", "上线前备份数据库", layer="team", created_at=500.0,
                           metadata={"reviewStatus": "approved"})
                insert_row(path, "team-dup-new", "上线前备份数据库", layer="team", created_at=1500.0,
                           metadata={"reviewStatus": "approved"})
                outcome = server.evolution.dream_once()
                result = outcome["consolidation"][0]
                self.assertEqual(result["merged"], 0)
                found = rows(path)
                self.assertEqual(found["team-a"][0], "active")
                self.assertEqual(found["team-b"][0], "active")
                self.assertEqual(found["team-pending"][0], "active")
                self.assertEqual(found["team-flagged"][0], "active")
                self.assertEqual(found["team-dup-new"][0], "active")
                self.assertEqual(found["team-dup-old"][0], "archived")
                self.assertEqual(found["team-dup-old"][1]["archivedReason"], "duplicate")
                self.assertEqual(found["team-dup-old"][1]["consolidatedInto"], "team-dup-new")
            finally:
                server.evolution.close()

    def test_consolidation_can_be_switched_off_and_runs_without_a_model(self):
        with isolated_env() as root:
            server = make_server(root)
            try:
                dream = server.evolution.status()["dream"]
                self.assertTrue(dream["consolidateEnabled"])
                self.assertFalse(dream["configured"])
                outcome = server.evolution.dream_once()
                self.assertTrue(outcome["ran"])
                self.assertIn("consolidation", outcome)
                self.assertIsNotNone(server.evolution.status()["dream"]["lastConsolidate"])

                configured = server.evolution.configure_dream({"consolidateEnabled": False})
                self.assertFalse(configured["dream"]["consolidateEnabled"])
                off = server.evolution.dream_once()
                self.assertFalse(off["ran"])
                self.assertEqual(off["reason"], "未配置模型")
            finally:
                server.evolution.close()

    def test_consolidate_profile_handles_missing_database(self):
        with isolated_env() as root:
            outcome = consolidate_profile("no-such-profile")
            self.assertEqual(outcome["scanned"], 0)
            self.assertEqual(outcome["expired"] + outcome["duplicates"] + outcome["merged"], 0)


if __name__ == "__main__":
    unittest.main()
