"""只读汇总接口：内置页面和管理平台靠它们看一个库里都有什么。"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.admin_views import by_day
from linkeemem.auth import generate_keypair, load_gate, sign_rs256
from linkeemem.http_transport import HttpTransport
from test_linkeemem import build

TOKEN = "test-token-0123456789"
ADMIN = "admin-token-0123456789"
NOW = time.time()
DAY = 86400
OCCURRED = "2026-11-20T00:00:00+08:00"

SCHEMA = """
CREATE TABLE memory_v2 (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL DEFAULT 'profile', profile TEXT, session_id TEXT,
    kind TEXT NOT NULL DEFAULT 'fact', status TEXT NOT NULL DEFAULT 'active', content TEXT NOT NULL,
    metadata TEXT, embedding BLOB, created_at REAL NOT NULL, updated_at REAL NOT NULL, archived_at REAL,
    person TEXT, layer TEXT, content_key TEXT, terms TEXT, occurred_at REAL,
    recall_count INTEGER DEFAULT 0, last_recalled_at REAL
);
CREATE TABLE memory_vec (id TEXT PRIMARY KEY, model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL, updated_at REAL NOT NULL);
"""


@contextlib.contextmanager
def library(**env_extra: str):
    """一个造好的库 alpha：各种类型、层、成员、时间的记忆，一张数据表，一个图谱，几份文档，几条常用语。"""
    with contextlib.ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        root = Path(directory)
        env = {key: value for key, value in os.environ.items() if not key.startswith(("LINKEE_", "SKILL_EVOLUTION_"))}
        env.update(
            {
                "LINKEE_DATA_ROOT": str(root / "root"),
                "SKILL_EVOLUTION_DATA_DIR": str(root / "evolution"),
                "LINKEE_LOCAL_CONSOLE": "0",
                "LINKEE_CORE": "legacy",
                **env_extra,
            }
        )
        stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
        server, _plane = build(str(root))
        stack.callback(server.evolution.store.close)
        seed(root, server)
        yield root, server


def seed(root: Path, server: Any) -> None:
    storage = root / "root" / "storage" / "alpha"
    data = root / "root" / "data" / "profiles" / "alpha"
    (storage / "keyword").mkdir(parents=True)
    (data / "uploads").mkdir(parents=True)
    (data / "skills" / "deploy").mkdir(parents=True)

    def memory(
        item_id: str, kind: str, layer: str, person: str, age: float, *, status: str = "active", recalls: int = 0, review: str = "", **extra: Any
    ) -> None:
        # status 是记录的状态（active / archived）；经验的评测状态记在 metadata.status 里。
        metadata = {"source": "linkeemem", "agent": "cursor", "person": person, "layer": layer, **extra}
        if review:
            metadata["status"] = review
        connection.execute(
            """
            INSERT INTO memory_v2 (id, scope, profile, kind, status, content, metadata, created_at, updated_at,
                                   archived_at, person, layer, recall_count, last_recalled_at)
            VALUES (?, 'profile', 'alpha', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id, kind, status, f"{kind} 的正文 {item_id}", json.dumps(metadata, ensure_ascii=False),
                NOW - age, NOW - age, NOW - age if status == "archived" else None, person, layer,
                recalls, NOW - 100 if recalls else None,
            ),
        )

    connection = sqlite3.connect(storage / "memory.db")
    with connection:
        connection.executescript(SCHEMA)
        memory("a1", "fact", "member", "zhangsan", 3 * DAY, recalls=2, supersedes="a8")
        memory("a2", "preference", "member", "zhangsan", 2 * DAY)
        memory("a3", "fact", "member", "lisi", DAY, recalls=1, occurredAt=OCCURRED)
        memory("a4", "decision", "team", "admin", 0)
        memory("a5", "workflow", "team", "admin", 40 * DAY, status="archived")
        memory("a6", "experience", "member", "wangwu", 2.5 * DAY, review="pending")
        memory("a7", "experience", "team", "wangwu", 9 * DAY, review="approved")
        memory("a8", "fact", "member", "zhangsan", 100 * DAY, status="archived")
        connection.execute("INSERT INTO memory_vec VALUES ('a3', 'test', 3, x'000102', ?)", (NOW,))
    connection.close()

    tables = sqlite3.connect(storage / "demo.db")
    with tables:
        tables.execute("CREATE TABLE employees (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        tables.executemany("INSERT INTO employees (name) VALUES (?)", [("张三",), ("李四",)])
        tables.execute("CREATE VIEW names AS SELECT name FROM employees")
    tables.close()

    (storage / "graph.json").write_text(
        json.dumps(
            {
                "nodes": [
                    {"id": "zhangsan", "label": "张三", "type": "person", "props": {"team": "alpha"}},
                    {"id": "lisi", "label": "李四", "type": "person", "props": {}},
                    {"id": "acme", "label": "ACME", "type": "company", "props": {"city": "北京"}},
                ],
                "edges": [
                    {"src": "zhangsan", "dst": "acme", "key": "works_at", "rel": "works_at", "w": 1.0, "props": {}},
                    {"src": "lisi", "dst": "zhangsan", "key": "knows", "rel": "knows", "w": 2.0, "props": {}},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    index = sqlite3.connect(storage / "keyword" / "kb_default.sqlite3")
    with index:
        index.execute("CREATE TABLE chunks (id TEXT PRIMARY KEY, document TEXT NOT NULL, metadata TEXT NOT NULL)")
        index.executemany(
            "INSERT INTO chunks VALUES (?, ?, '{}')",
            [("c1", "uploads/handbook.md"), ("c2", "uploads/handbook.md"), ("c3", "notes/todo.md")],
        )
    index.close()
    (storage / "keyword_index_manifest.json").write_text(json.dumps({"embedding_provider": "keyword"}), encoding="utf-8")
    (data / "uploads" / "handbook.md").write_text("# 手册\n", encoding="utf-8")
    (data / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: 部署步骤\nkeywords: [部署, 上线]\n---\n# 部署\n先备份。\n", encoding="utf-8"
    )

    store = server.evolution.store
    for agent_id, text in (("shared", "部署前先备份"), ("alpha", "周报周五交"), ("beta", "别人的常用语")):
        store.create_shortcut(agent_id=agent_id, session_key="", description=text, scene_summary="场景", tags=["运维"])


def get(transport: HttpTransport, path: str, token: str = TOKEN) -> tuple[int, dict[str, Any]]:
    response = transport.handle("GET", path, {"authorization": f"Bearer {token}"} if token else {}, b"")
    return response.status, json.loads(response.body) if response.body else {}


def personal(server: Any) -> HttpTransport:
    # 这些用例不走 /mcp，关掉它就不必起协议桥的线程。
    return HttpTransport(server, TOKEN, set(), allow_mcp=False)


class ViewTests(unittest.TestCase):
    def test_overview_counts_every_dimension(self):
        with library() as (_root, server):
            transport = personal(server)
            status, overview = get(transport, "/admin/overview?workspace=alpha")
            self.assertEqual(status, 200)
            self.assertEqual(overview["workspace"], "alpha")
            memories = overview["memories"]
            self.assertEqual((memories["total"], memories["active"], memories["archived"]), (8, 6, 2))
            self.assertEqual(memories["byKind"], {"fact": 2, "preference": 1, "decision": 1, "workflow": 0, "summary": 0, "experience": 2, "skill": 0})
            self.assertEqual(memories["byLayer"], {"team": 2, "member": 4})
            # 个人层按成员数：zhangsan 两条（a1、a2），lisi、wangwu 各一条；已归档的 a8 不算。
            self.assertEqual(memories["byPerson"], [{"person": "zhangsan", "count": 2}, {"person": "lisi", "count": 1}, {"person": "wangwu", "count": 1}])
            self.assertEqual(len(memories["byDay"]), 30)
            self.assertEqual(sum(day["count"] for day in memories["byDay"]), 6)
            self.assertEqual(memories["recalled"], {"never": 4, "calls": 3})
            self.assertEqual(memories["vectors"], {"built": 1, "total": 6})
            self.assertEqual(overview["experiences"], {"pending": 1, "approved": 1, "rejected": 0})
            self.assertEqual(overview["counts"], {"devices": 0, "shortcuts": 1, "kbDocuments": 2, "kbChunks": 3, "tables": 2, "graphNodes": 3, "graphEdges": 2, "skills": 6})
            # 启动库是 shared，造数据的库叫 alpha；没有数据的库全是 0，也不会凭空建出文件来。
            empty = get(transport, "/admin/overview?workspace=empty")[1]
            self.assertEqual(empty["memories"]["total"], 0)
            self.assertEqual(empty["counts"], {"devices": 0, "shortcuts": 1, "kbDocuments": 0, "kbChunks": 0, "tables": 0, "graphNodes": 0, "graphEdges": 0, "skills": 5})
            self.assertFalse((Path(os.environ["LINKEE_DATA_ROOT"]) / "storage" / "empty").exists())

    def test_views_need_the_token_and_a_valid_library(self):
        with library() as (_root, server):
            transport = personal(server)
            for path in ("/admin/overview", "/admin/shortcuts", "/admin/kb", "/admin/db", "/admin/graph", "/admin/skills", "/admin/evolution"):
                self.assertEqual(get(transport, path, token="")[0], 401, path)
                self.assertEqual(get(transport, path, token="wrong-token-0123456789")[0], 401, path)
                self.assertEqual(get(transport, path)[0], 200, path)
            self.assertEqual(get(transport, "/admin/overview?workspace=..")[0], 400)
            self.assertEqual(get(transport, "/admin/db?workspace=a%20b")[0], 400)
            self.assertEqual(transport.handle("POST", "/admin/overview", {"authorization": f"Bearer {TOKEN}"}, b"{}").status, 405)

    def test_memories_can_be_filtered_by_time_and_sorted(self):
        with library() as (_root, server):
            transport = personal(server)
            base = "/admin/memories?workspace=alpha&limit=100"
            everything = get(transport, base + "&state=all")[1]["items"]
            self.assertEqual([item["id"] for item in everything], ["a4", "a3", "a2", "a6", "a1", "a7", "a5", "a8"])
            self.assertEqual([item["id"] for item in get(transport, base + f"&since={NOW - 2 * DAY}")[1]["items"]], ["a4", "a3", "a2"])
            self.assertEqual([item["id"] for item in get(transport, base + f"&until={NOW - 50 * DAY}&state=all")[1]["items"]], ["a8"])
            self.assertEqual([item["id"] for item in get(transport, base + "&sort=recall")[1]["items"]], ["a1", "a3", "a4", "a2", "a6", "a7"])
            self.assertEqual([item["id"] for item in get(transport, base + "&sort=nonsense")[1]["items"]][:1], ["a4"])
            self.assertEqual(get(transport, base + "&since=yesterday")[0], 400)
            self.assertEqual(get(transport, base + "&since=inf")[0], 400)
            # 只传以前就有的参数，结果和以前一样。
            self.assertEqual(len(get(transport, "/admin/memories?workspace=alpha")[1]["items"]), 6)
            listed = get(transport, base)[1]["items"][1]
            self.assertEqual((listed["id"], listed["occurredAt"], listed["updatedAt"]), ("a3", OCCURRED, NOW - DAY))

            status, detail = get(transport, "/admin/memory?workspace=alpha&id=a3")
            self.assertEqual(status, 200)
            self.assertEqual((detail["scope"], detail["hasVector"], detail["replacedBy"], detail["occurredAt"]), ("profile", True, "", OCCURRED))
            replaced = get(transport, "/admin/memory?workspace=alpha&id=a8")[1]
            self.assertEqual((replaced["recordStatus"], replaced["replacedBy"], replaced["hasVector"]), ("archived", "a1", False))
            self.assertEqual(get(transport, "/admin/memory?workspace=alpha&id=nope")[0], 400)

    def test_shortcuts_kb_db_graph_and_skills(self):
        with library() as (_root, server):
            transport = personal(server)
            shortcuts = get(transport, "/admin/shortcuts?workspace=alpha")[1]
            self.assertEqual((shortcuts["scope"], [item["description"] for item in shortcuts["items"]]), ("shared", ["部署前先备份"]))
            self.assertEqual(shortcuts["items"][0]["tags"], ["运维"])
            # 经验库里存的是毫秒，接口回 Unix 秒。
            self.assertLess(shortcuts["items"][0]["updatedAt"], 1e11)
            self.assertLess(NOW - shortcuts["items"][0]["updatedAt"], 60)

            knowledge = get(transport, "/admin/kb?workspace=alpha")[1]
            # 文档数只数资料本身；分块文件和证据文件在清单里，不计入。
            self.assertEqual((knowledge["available"], knowledge["provider"], knowledge["documentCount"], knowledge["fileCount"], knowledge["chunks"], knowledge["indexedDocuments"]), (True, "keyword", 2, 2, 3, 2))
            self.assertEqual(knowledge["byKind"], {"docs": 2})
            self.assertEqual([item["path"] for item in knowledge["documents"]], ["skills/deploy/SKILL.md", "uploads/handbook.md"])

            tables = get(transport, "/admin/db?workspace=alpha")[1]
            self.assertEqual((tables["available"], tables["tableCount"], tables["reason"]), (True, 2, ""))
            self.assertEqual([table["name"] for table in tables["tables"]], ["employees", "names"])
            self.assertEqual(
                tables["tables"][0],
                {
                    "name": "employees",
                    "rows": 2,
                    "columns": [
                        {"name": "id", "type": "INTEGER", "nullable": False, "primary": True},
                        {"name": "name", "type": "TEXT", "nullable": False, "primary": False},
                    ],
                },
            )
            empty = get(transport, "/admin/db?workspace=empty")[1]
            self.assertEqual((empty["available"], empty["tables"], empty["reason"]), (True, [], "还没有导入过数据表"))
            self.assertFalse((Path(os.environ["LINKEE_DATA_ROOT"]) / "storage" / "empty").exists())

            whole = get(transport, "/admin/graph?workspace=alpha")[1]
            self.assertEqual((whole["nodes"], whole["edges"], whole["nodeTypes"], whole["relations"]), (3, 2, {"person": 2, "company": 1}, {"works_at": 1, "knows": 1}))
            self.assertEqual(whole["around"], None)
            self.assertEqual([entity["label"] for entity in get(transport, "/admin/graph?workspace=alpha&q=LI")[1]["entities"]], ["李四"])
            around = get(transport, "/admin/graph?workspace=alpha&entity=zhangsan")[1]["around"]
            self.assertEqual(around["center"], {"id": "zhangsan", "label": "张三", "type": "person", "props": {"team": "alpha"}})
            self.assertEqual([node["id"] for node in around["nodes"]], ["acme", "lisi"])
            self.assertEqual([(edge["relation"], edge["direction"]) for edge in around["edges"]], [("works_at", "out"), ("knows", "in")])
            self.assertEqual(get(transport, "/admin/graph?workspace=alpha&entity=nobody")[1]["missing"], "nobody")

            skills = get(transport, "/admin/skills?workspace=alpha")[1]["items"]
            deploy = next(item for item in skills if item["name"] == "deploy")
            self.assertEqual((deploy["source"], deploy["description"], deploy["keywords"]), ("profile", "部署步骤", ["部署", "上线"]))
            self.assertEqual(sum(1 for item in skills if item["source"] == "builtin"), 5)

            status = get(transport, "/admin/evolution")[1]
            self.assertEqual(status["shortcuts"], 3)
            self.assertIn("dream", status)
            self.assertNotIn("dataDir", status)

    def test_graph_can_be_taken_whole(self):
        with library() as (root, server):
            transport = personal(server)
            # 不带 full 时和以前完全一样，不多带整张图。
            self.assertNotIn("graph", get(transport, "/admin/graph?workspace=alpha")[1])
            whole = get(transport, "/admin/graph?workspace=alpha&full=1")[1]
            self.assertEqual((whole["nodes"], whole["edges"]), (3, 2))
            # 连接多的排前面；不带属性，只带画图要用的。两条关系都是同一对实体之间的，各自保留。
            self.assertEqual(
                whole["graph"],
                {
                    "nodes": [
                        {"id": "zhangsan", "label": "张三", "type": "person"},
                        {"id": "acme", "label": "ACME", "type": "company"},
                        {"id": "lisi", "label": "李四", "type": "person"},
                    ],
                    "edges": [
                        {"source": "zhangsan", "target": "acme", "relation": "works_at", "weight": 1.0},
                        {"source": "lisi", "target": "zhangsan", "relation": "knows", "weight": 2.0},
                    ],
                    "truncated": False,
                },
            )
            empty = get(transport, "/admin/graph?workspace=empty&full=1")[1]["graph"]
            self.assertEqual(empty, {"nodes": [], "edges": [], "truncated": False})
            # full 和搜索、选中实体可以一起用。
            both = get(transport, "/admin/graph?workspace=alpha&full=1&entity=zhangsan")[1]
            self.assertEqual(both["around"]["center"]["id"], "zhangsan")
            self.assertEqual(len(both["graph"]["nodes"]), 3)

            storage = Path(os.environ["LINKEE_DATA_ROOT"]) / "storage"
            (storage / "beta").mkdir(parents=True)
            (storage / "beta" / "graph.json").write_text(
                json.dumps(
                    {
                        "nodes": [{"id": "a", "label": "", "type": ""}, {"id": "b"}, {"id": "c"}],
                        "edges": [
                            {"src": "a", "dst": "b", "rel": "r1", "w": "heavy"},
                            {"src": "a", "dst": "b", "rel": "r2"},
                            {"src": "a", "dst": "ghost"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            taken = get(transport, "/admin/graph?workspace=beta&full=1")
            # 权重不是数字时按 1 算，不让 NaN 之类进到返回里；名称和类型缺省时用标识和 entity。
            self.assertEqual(
                taken[1],
                {
                    "workspace": "beta", "nodes": 3, "edges": 3, "nodeTypes": {"entity": 3}, "relations": {"r1": 1, "r2": 1, "related": 1},
                    "entities": [], "around": None, "missing": "",
                    "graph": {
                        "nodes": [{"id": "a", "label": "a", "type": "entity"}, {"id": "b", "label": "b", "type": "entity"}, {"id": "c", "label": "c", "type": "entity"}],
                        "edges": [{"source": "a", "target": "b", "relation": "r1", "weight": 1.0}, {"source": "a", "target": "b", "relation": "r2", "weight": 1.0}],
                        "truncated": False,
                    },
                },
            )
            self.assertNotIn(b"NaN", transport.handle("GET", "/admin/graph?workspace=beta&full=1", {"authorization": f"Bearer {TOKEN}"}, b"").body)

    def test_whole_graph_is_capped_and_says_so(self):
        with library():
            import linkeemem.admin_views as views

            nodes = [{"id": f"n{index:03d}", "label": f"n{index}", "type": "entity"} for index in range(6)]
            edges = [{"src": f"n{index:03d}", "dst": f"n{index + 1:03d}", "rel": "next"} for index in range(5)]
            with mock.patch.object(views, "MAX_WHOLE_NODES", 3), mock.patch.object(views, "MAX_WHOLE_EDGES", 1500):
                whole = views.whole_graph(nodes, edges)
            # n001 到 n004 各有两条关系，按标识排序取前三个；只带两端都在图里的关系。
            self.assertEqual([item["id"] for item in whole["nodes"]], ["n001", "n002", "n003"])
            self.assertEqual([(item["source"], item["target"]) for item in whole["edges"]], [("n001", "n002"), ("n002", "n003")])
            self.assertTrue(whole["truncated"])
            with mock.patch.object(views, "MAX_WHOLE_NODES", 300), mock.patch.object(views, "MAX_WHOLE_EDGES", 2):
                whole = views.whole_graph(nodes, edges)
            self.assertEqual(len(whole["nodes"]), 6)
            self.assertEqual(len(whole["edges"]), 2)
            self.assertTrue(whole["truncated"])

    def test_unsupported_providers_say_so_instead_of_failing(self):
        with library(LINKEE__DB__DIALECT="mysql") as (root, server):
            transport = personal(server)
            tables = get(transport, "/admin/db?workspace=alpha")[1]
            self.assertEqual(tables["available"], False)
            self.assertIn("mysql", tables["reason"])
            (root / "root" / "storage" / "alpha" / "keyword_index_manifest.json").write_text(
                json.dumps({"embedding_provider": "chroma"}), encoding="utf-8"
            )
            knowledge = get(transport, "/admin/kb?workspace=alpha")[1]
            self.assertEqual((knowledge["available"], knowledge["chunks"], knowledge["documentCount"]), (False, None, 2))
            self.assertEqual(knowledge["indexStatus"], "unknown")
            self.assertEqual(knowledge["embeddingProvider"], "chroma")
            self.assertIn("暂无法统计", knowledge["reason"])
            # 别的维度照常。
            self.assertEqual(get(transport, "/admin/graph?workspace=alpha")[1]["nodes"], 3)
        with library(LINKEE__DB__DSN="mysql://db.example/x") as (_root, server):
            self.assertEqual(get(personal(server), "/admin/db?workspace=alpha")[1]["available"], False)

    def test_personal_mode_can_see_and_set_dream(self):
        with library() as (_root, server):
            transport = personal(server)
            status, dream = get(transport, "/admin/dream")
            self.assertEqual(status, 200)
            self.assertIn("idleSeconds", dream)
            # 团队专用的接口在个人模式仍然不存在。
            self.assertEqual(get(transport, "/admin/policy")[0], 404)
            changed = transport.handle(
                "POST",
                "/admin/dream",
                {"authorization": f"Bearer {TOKEN}", "content-type": "application/json"},
                json.dumps({"idleSeconds": 120}).encode("utf-8"),
            )
            self.assertEqual(changed.status, 200)
            self.assertEqual(json.loads(changed.body)["dream"]["idleSeconds"], 120)
            self.assertEqual(get(transport, "/admin/dream", token="")[0], 401)


class TeamModeTests(unittest.TestCase):
    def test_team_token_sees_each_teams_shortcuts(self):
        with library() as (root, server):
            private, _private_pem, public_pem = generate_keypair()
            gate = load_gate({"LINKEE_AUTH_PUBLIC_KEY": public_pem, "LINKEE_ADMIN_TOKEN": ADMIN, "LINKEE_AUTH_STORE": str(root / "policy.json")})
            transport = HttpTransport(server, "", set(), gate=gate, allow_mcp=False)
            self.assertEqual(get(transport, "/admin/overview", token=ADMIN)[1]["workspace"], "shared")
            self.assertEqual(get(transport, "/admin/overview?workspace=alpha", token=ADMIN)[1]["counts"]["shortcuts"], 1)
            self.assertEqual([item["description"] for item in get(transport, "/admin/shortcuts?workspace=alpha", token=ADMIN)[1]["items"]], ["周报周五交"])
            self.assertEqual(get(transport, "/admin/shortcuts?workspace=beta", token=ADMIN)[1]["scope"], "team")
            # 团队令牌和共享令牌都进不了这些接口，只认平台管理令牌。
            now = int(time.time())
            member = sign_rs256(private, {"sub": "zhangsan", "ws": "alpha", "role": "member", "jti": "j-1", "iat": now, "exp": now + 600})
            self.assertEqual(get(transport, "/admin/overview?workspace=alpha", token=member)[0], 401)
            self.assertEqual(get(transport, "/admin/overview?workspace=alpha", token=TOKEN)[0], 401)
            self.assertEqual(get(transport, "/admin/dream", token=ADMIN)[0], 200)


class OldTableTests(unittest.TestCase):
    def test_tables_without_the_new_columns_still_list_and_open(self):
        with library() as (root, server):
            database = root / "root" / "storage" / "old" / "memory.db"
            database.parent.mkdir(parents=True)
            connection = sqlite3.connect(database)
            with connection:
                connection.execute(
                    """
                    CREATE TABLE memory_v2 (
                      id TEXT PRIMARY KEY, kind TEXT, status TEXT, content TEXT, metadata TEXT, layer TEXT, person TEXT,
                      created_at REAL, updated_at REAL
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO memory_v2 VALUES ('o-1', 'fact', 'active', '旧表里的记忆', '{}', 'member', 'shared', ?, ?)",
                    (NOW, NOW),
                )
            connection.close()
            transport = personal(server)
            self.assertEqual(len(get(transport, "/admin/memories?workspace=old")[1]["items"]), 1)
            detail = get(transport, "/admin/memory?workspace=old&id=o-1")[1]
            self.assertEqual((detail["scope"], detail["hasVector"], detail["replacedBy"], detail["occurredAt"]), ("", False, "", ""))
            self.assertEqual(get(transport, "/admin/overview?workspace=old")[1]["memories"]["recalled"], {"never": 1, "calls": 0})
            self.assertEqual([item["id"] for item in get(transport, "/admin/memories?workspace=old&sort=recall")[1]["items"]], ["o-1"])


class ByDayTests(unittest.TestCase):
    def test_covers_thirty_days_with_zeros(self):
        now = time.time()
        days = by_day([now, now, now - 5 * DAY])
        self.assertEqual(len(days), 30)
        self.assertEqual(days[-1]["count"], 2)
        self.assertEqual(days[-6]["count"], 1)
        self.assertEqual(sum(day["count"] for day in days), 3)
        self.assertEqual(by_day([])[-1]["count"], 0)


if __name__ == "__main__":
    unittest.main()
