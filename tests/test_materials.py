"""What the background keeps about a document it was handed, and how an admin takes back what the model made of it.

A document given to kb_add_text used to wait in the material queue as plain text and stayed there after it was
used, and nothing tied the facts the model drew from it back to it. Now a used material keeps only its name,
length and hash, every memory drawn from it carries its id, and /admin/materials lists them and withdraws them.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import (  # noqa: E402
    ADMIN_TOKEN,
    PERSONAL_TOKEN,
    _ScriptedLLM,
    admin_get,
    isolated_env,
    make_server,
    mcp_call,
    mcp_init,
)
from test_linkeemem import FakePlane, build  # noqa: E402
from test_model_failures import RATE_LIMITED, FlakyLLM  # noqa: E402

from linkeemem.auth import AccessGate, AccessStore, generate_keypair, sign_rs256  # noqa: E402
from linkeemem.evolution.store import MAX_DREAM_ATTEMPTS, STALE_CLAIM_MS, EvolutionStore  # noqa: E402
from linkeemem.http_transport import HttpTransport  # noqa: E402

DOC = "发布规范\n1. 发布前先跑数据库迁移\n2. 迁移通过后再上线\n3. 上线后观察一小时"
FACTS = json.dumps(
    {"items": [{"content": "发布前先跑数据库迁移", "kind": "decision", "quote": DOC},
               {"content": "上线后观察一小时", "kind": "fact", "quote": DOC}]},
    ensure_ascii=False,
)
DRAWN = {"发布前先跑数据库迁移", "上线后观察一小时"}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def stored(store: EvolutionStore) -> list[dict]:
    """Every material row, oldest first, as plain dicts."""
    return [dict(row) for row in store._db.execute("SELECT * FROM dream_materials ORDER BY created_at, id")]


def memories(world, state: str = "active") -> list[str]:
    """What the admin's memory list shows for the team, newest first. These memories are short, so the excerpt is all of it."""
    items = admin_get(world.transport, ADMIN_TOKEN, f"/admin/memories?workspace=alpha&state={state}")["items"]
    return [item["excerpt"] for item in items]


def add_document(world, text: str = DOC, name: str = "发布规范.md") -> dict:
    """A member stores a document in the team knowledge base, the way an agent does."""
    session = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})

    def call(tool: str, arguments: dict) -> dict:
        return mcp_call(world.transport, world.member, session, tool, arguments)

    write = call("operation_begin", {"mode": "write"})["operation_id"]
    try:
        return call("kb_add_text", {"operation_id": write, "text": text, "source": name})
    finally:
        call("operation_close", {"operation_id": write})


def listed(world, workspace: str = "alpha", limit: str = "") -> list[dict]:
    return admin_get(world.transport, ADMIN_TOKEN, f"/admin/materials?workspace={workspace}{limit}")["items"]


def withdraw(world, material_id: str, workspace: str = "alpha", hard: bool | None = None):
    payload = {"workspace": workspace, "id": material_id}
    if hard is not None:
        payload["hard"] = hard
    raw = json.dumps(payload).encode("utf-8")
    return world.transport.handle(
        "POST",
        "/admin/materials/withdraw",
        {"Authorization": f"Bearer {ADMIN_TOKEN}", "Content-Type": "application/json", "Content-Length": str(len(raw))},
        raw,
    )


class IngestPlane(FakePlane):
    """Lists the three write tools whose text goes to the background and answers each with a receipt."""

    receipt = {"surface": "kb", "operation": "kb_add_text", "status": "stored", "items_written": 3, "details": {}}

    def tool_definitions(self):
        return [{"name": "lk_kb_search", "description": "搜索知识库", "inputSchema": {"type": "object"}}] + [
            {"name": f"lk_{tool}", "description": tool, "inputSchema": {"type": "object"}}
            for tool in ("kb_add_text", "db_import_records", "graph_upsert_triples")
        ]

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        return {"receipt_id": "r1", "profile": arguments.get("profile"), "results": [dict(self.receipt)]}


@contextmanager
def team(replies=()):
    """A team-mode server on a real library, with the platform admin token and tokens for one member."""
    with isolated_env() as root:
        private_key, _private_pem, public_pem = generate_keypair()
        os.environ["LINKEE_AUTH_PUBLIC_KEY"] = public_pem
        os.environ["LINKEE_ADMIN_TOKEN"] = ADMIN_TOKEN
        gate = AccessGate(private_key.public_key(), ADMIN_TOKEN, AccessStore.open(root / "policy.json"))
        server = make_server(root, profile="alpha", llm=FlakyLLM(list(replies)))
        transport = HttpTransport(server, "", gate=gate)
        now = int(time.time())

        def token(person: str, role: str = "member", groups: list[str] | None = None) -> str:
            claims = {"sub": person, "ws": "alpha", "role": role, "client": "test", "jti": uuid.uuid4().hex,
                      "iat": now, "exp": now + 3600}
            if groups:
                claims["groups"] = list(groups)
            return sign_rs256(private_key, claims)

        try:
            yield SimpleNamespace(
                server=server,
                transport=transport,
                root=root,
                member=token("zhangsan"),
                admin=token("boss", "admin"),
                issue=token,
            )
        finally:
            server.evolution.close()


class MaterialRetentionTests(unittest.TestCase):
    """The queue itself: what is kept about a material, and for how long."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.llm = FlakyLLM([])
        self.server, self.plane = build(self._tmp.name, self.llm, rounds=1)
        self.store = self.server.evolution.store

    def tearDown(self):
        self.server.evolution.close()
        self._tmp.cleanup()

    def saved(self) -> list[dict]:
        return [arguments for name, arguments in self.plane.calls if name == "lk_memory_save"]

    def test_a_used_material_keeps_its_name_length_and_hash_but_not_its_text(self):
        self.assertTrue(self.store.enqueue_material(source="ws:alpha:kb_add_text", content=DOC, label="发布规范.md"))
        before = stored(self.store)[0]
        self.assertEqual(before["status"], "pending")
        self.assertEqual(before["content"], DOC)  # the background has not read it yet
        self.assertEqual(before["label"], "发布规范.md")
        self.assertEqual((before["content_chars"], before["content_sha256"]), (len(DOC), digest(DOC)))

        self.llm.script = [FACTS]
        self.assertEqual(self.server.evolution.dream_once()["materials"][0]["saved"], 2)

        after = stored(self.store)[0]
        self.assertEqual((after["status"], after["content"]), ("done", ""))
        self.assertEqual((after["label"], after["content_chars"], after["content_sha256"]),
                         ("发布规范.md", len(DOC), digest(DOC)))

        saved = self.saved()
        self.assertEqual([item["kind"] for item in saved], ["decision", "fact"])
        for item in saved:
            self.assertEqual(item["metadata"]["dreamMaterialId"], before["id"])
            self.assertEqual(item["metadata"]["dreamSource"], "kb_add_text")

    def test_a_preference_drawn_from_a_material_is_linked_to_it_as_well(self):
        self.store.enqueue_material(source="kb_add_text", content="工作人员建议周会尽量安排在下午，给早班同事预留准备时间。")
        material_id = stored(self.store)[0]["id"]
        self.llm.script = ['{"items":[{"content":"周会尽量安排在下午","kind":"preference","quote":"工作人员建议周会尽量安排在下午，给早班同事预留准备时间。"}]}']
        self.server.evolution.dream_once()
        saved = self.saved()
        self.assertEqual([item["kind"] for item in saved], ["preference"])
        self.assertEqual(saved[0]["metadata"]["dreamMaterialId"], material_id)

    def test_a_material_the_model_keeps_failing_on_keeps_its_text_until_it_is_given_up(self):
        text = "发布流程：先迁移再上线"
        self.store.enqueue_material(source="kb_add_text", content=text)
        for _attempt in range(MAX_DREAM_ATTEMPTS - 1):
            self.llm.script = [RATE_LIMITED]
            self.server.evolution.dream_once()
            self.assertEqual(stored(self.store)[0]["content"], text)  # the next try needs it
        self.llm.script = [RATE_LIMITED]
        self.server.evolution.dream_once()
        given_up = stored(self.store)[0]
        self.assertEqual((given_up["status"], given_up["content"]), ("failed", ""))
        self.assertEqual(given_up["content_chars"], len(text))

    def test_text_an_older_version_left_behind_is_dropped_when_the_store_opens(self):
        directory = Path(self._tmp.name) / "old"
        directory.mkdir()
        with closing(sqlite3.connect(directory / "evolution.sqlite")) as connection, connection:
            # The table as an earlier version made it: the text stayed after the material was used.
            connection.execute(
                "CREATE TABLE dream_materials (id TEXT PRIMARY KEY, source TEXT NOT NULL, content TEXT NOT NULL, "
                "created_at INTEGER NOT NULL, status TEXT NOT NULL)"
            )
            connection.executemany(
                "INSERT INTO dream_materials VALUES (?, ?, ?, ?, ?)",
                [
                    ("done-1", "kb_add_text", "已经处理过的资料", 1, "done"),
                    ("failed-1", "kb_add_text", "放弃重试的资料", 2, "failed"),
                    ("waiting-1", "kb_add_text", "放着等下一次的资料", 3, "pending"),
                ],
            )
        reopened = EvolutionStore(directory)
        try:
            rows = {row["id"]: row for row in stored(reopened)}
            self.assertEqual((rows["done-1"]["content"], rows["done-1"]["content_chars"], rows["done-1"]["content_sha256"]),
                             ("", 8, digest("已经处理过的资料")))
            self.assertEqual((rows["failed-1"]["content"], rows["failed-1"]["content_chars"]), ("", 7))
            # What has not been read yet is left alone: the background still needs it.
            self.assertEqual((rows["waiting-1"]["status"], rows["waiting-1"]["content"]), ("pending", "放着等下一次的资料"))
        finally:
            reopened.close()


class MaterialLabelTests(unittest.TestCase):
    """What the queue is told a material is, and when a write is not handed over at all."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.plane = IngestPlane()
        self.server, _plane = build(self._tmp.name, FlakyLLM([]), rounds=1, plane=self.plane)

    def tearDown(self):
        self.server.evolution.close()
        self._tmp.cleanup()

    def queued(self) -> list[tuple[str, str]]:
        return [(row["source"], row["label"]) for row in stored(self.server.evolution.store)]

    def test_the_queue_is_told_which_document_table_or_graph_the_text_came_from(self):
        self.server.call_tool("kb_add_text", {"text": "发布规范正文", "source": "发布规范.md"})
        self.server.call_tool("kb_add_text", {"text": "没有名字的资料"})
        self.server.call_tool("db_import_records", {"table": "servers", "records": [{"host": "web-1"}]})
        self.server.call_tool("graph_upsert_triples", {"triples": [["a", "knows", "b"]]})
        self.assertEqual(self.queued(), [
            ("kb_add_text", "发布规范.md"),
            ("kb_add_text", ""),
            ("db_import_records", "servers"),
            ("graph_upsert_triples", "triples"),
        ])

    def test_a_local_path_in_the_label_is_cut_down_to_the_file_name(self):
        self.server.call_tool("kb_add_text", {"text": "资料", "source": str(Path("C:/Users/someone/Documents/发布规范.md"))})
        self.assertEqual(self.queued(), [("kb_add_text", "发布规范.md")])

    def test_a_write_that_stored_nothing_is_not_handed_to_the_background(self):
        self.plane.receipt = {"surface": "kb", "operation": "kb_add_text", "status": "failed", "error": "database or disk is full"}
        self.server.call_tool("kb_add_text", {"text": "没有写进去的资料", "source": "发布规范.md"})
        self.assertEqual(self.queued(), [])

    def test_a_write_that_stored_part_of_the_text_is_still_handed_over(self):
        self.plane.receipt = {
            "surface": "kb", "operation": "kb_add_text", "status": "failed", "items_written": 2,
            "error": "Some sources failed; successful writes may exist. Retry failed sources.",
        }
        self.server.call_tool("kb_add_text", {"text": "写进去一半的资料", "source": "发布规范.md"})
        self.assertEqual(self.queued(), [("kb_add_text", "发布规范.md")])


class MaterialListTests(unittest.TestCase):
    """GET /admin/materials: what an admin sees about one team's materials."""

    def test_an_admin_sees_what_each_material_is_and_not_what_it_says(self):
        with team() as world:
            add_document(world)
            items = listed(world)
            self.assertEqual([(item["tool"], item["label"], item["status"]) for item in items], [("kb_add_text", "发布规范.md", "pending")])
            item = items[0]
            self.assertEqual((item["chars"], item["sha256"]), (len(DOC), digest(DOC)))
            self.assertEqual((item["memories"], item["memoriesTotal"]), (0, 0))
            self.assertTrue(item["createdAt"])

    def test_the_list_tells_how_many_memories_each_material_produced(self):
        with team([FACTS, '{"items":[]}']) as world:
            add_document(world)
            add_document(world, "周会安排在下午三点", "周会制度.md")
            world.server.evolution.dream_once()
            by_name = {item["label"]: item for item in listed(world)}
            self.assertEqual((by_name["发布规范.md"]["status"], by_name["发布规范.md"]["memories"]), ("done", 2))
            # The model found nothing worth keeping in the other one.
            self.assertEqual((by_name["周会制度.md"]["status"], by_name["周会制度.md"]["memories"]), ("done", 0))

    def test_the_list_is_newest_first_and_can_be_cut_short(self):
        with team() as world:
            for index in range(3):
                add_document(world, f"第 {index} 份资料", f"资料{index}.md")
            self.assertEqual([item["label"] for item in listed(world)], ["资料2.md", "资料1.md", "资料0.md"])
            self.assertEqual([item["label"] for item in listed(world, limit="&limit=2")], ["资料2.md", "资料1.md"])
            # A limit that is not a number is ignored, not refused.
            self.assertEqual(len(listed(world, limit="&limit=abc")), 3)

    def test_one_teams_materials_are_not_shown_under_another_team(self):
        with team() as world:
            add_document(world)
            material_id = listed(world)[0]["id"]
            self.assertEqual(listed(world, workspace="beta"), [])
            refused = world.transport.handle(
                "GET", "/admin/materials?workspace=..", {"Authorization": f"Bearer {ADMIN_TOKEN}"}, b""
            )
            self.assertEqual((refused.status, json.loads(refused.body)["error"]), (400, "团队名不正确"))
            # Knowing the id is not enough: it has to be asked for under its own team.
            self.assertEqual(withdraw(world, material_id, workspace="beta").status, 400)
            self.assertEqual(listed(world)[0]["status"], "pending")

    def test_only_the_platform_admin_sees_the_list(self):
        with team() as world:
            for headers in ({}, {"Authorization": f"Bearer {world.member}"}):
                response = world.transport.handle("GET", "/admin/materials?workspace=alpha", headers, b"")
                self.assertEqual(response.status, 401)

    def test_personal_mode_has_no_material_routes(self):
        with isolated_env() as root:
            server = make_server(root)
            transport = HttpTransport(server, PERSONAL_TOKEN)
            try:
                headers = {"Authorization": f"Bearer {PERSONAL_TOKEN}"}
                self.assertEqual(transport.handle("GET", "/admin/materials", headers, b"").status, 404)
                raw = json.dumps({"id": "m-1"}).encode("utf-8")
                response = transport.handle("POST", "/admin/materials/withdraw", {**headers, "Content-Type": "application/json", "Content-Length": str(len(raw))}, raw)
                self.assertEqual(response.status, 404)
            finally:
                server.evolution.close()


class MaterialWithdrawTests(unittest.TestCase):
    """POST /admin/materials/withdraw: taking back what the model made of one document."""

    def test_withdrawing_archives_the_memories_drawn_from_the_document(self):
        with team([FACTS]) as world:
            add_document(world)
            material_id = listed(world)[0]["id"]
            world.server.evolution.dream_once()
            self.assertEqual(sorted(memories(world)), sorted(DRAWN))
            # 团队模式下模型抽出的记忆先是待审核候选，管理员通过后才进入召回。
            from linkeemem.admin_data import approve_team_proposal, list_team_proposals

            for proposal in list_team_proposals("alpha"):
                approve_team_proposal("alpha", proposal["id"])
            session = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})
            found = mcp_call(world.transport, world.member, session, "memory_recall", {"query": "数据库迁移"})
            self.assertEqual([hit["content"] for hit in found["results"]], ["发布前先跑数据库迁移"])

            response = withdraw(world, material_id)
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(json.loads(response.body), {"id": material_id, "status": "withdrawn", "memories": 2, "hard": False})

            item = listed(world)[0]
            self.assertEqual((item["status"], item["memories"], item["memoriesTotal"]), ("withdrawn", 0, 2))
            self.assertEqual(memories(world), [])
            self.assertEqual(sorted(memories(world, "archived")), sorted(DRAWN))
            found = mcp_call(world.transport, world.member, session, "memory_recall", {"query": "数据库迁移"})
            self.assertEqual(found["count"], 0)
            # Asking again changes nothing.
            self.assertEqual(json.loads(withdraw(world, material_id).body)["memories"], 0)

    def test_withdrawing_for_good_deletes_the_memories_including_archived_ones(self):
        with team([FACTS]) as world:
            add_document(world)
            material_id = listed(world)[0]["id"]
            world.server.evolution.dream_once()
            self.assertEqual(
                json.loads(withdraw(world, material_id, hard=True).body),
                {"id": material_id, "status": "withdrawn", "memories": 2, "hard": True},
            )
            self.assertEqual((memories(world), memories(world, "archived"), memories(world, "all")), ([], [], []))
            self.assertEqual(listed(world)[0]["memoriesTotal"], 0)
            # What was only archived by an earlier withdrawal is deleted when asked for good afterwards.
            add_document(world, "项目周会安排在下午三点，所有参会成员需提前提交周报。", "周会制度.md")
            world.server.evolution.llm.script = ['{"items":[{"content":"周会安排在下午三点","kind":"fact","quote":"项目周会安排在下午三点，所有参会成员需提前提交周报。"}]}']
            world.server.evolution.dream_once()
            other = {item["label"]: item for item in listed(world)}["周会制度.md"]["id"]
            withdraw(world, other)
            self.assertEqual(len(memories(world, "archived")), 1)
            self.assertEqual(json.loads(withdraw(world, other, hard=True).body)["memories"], 1)
            self.assertEqual(memories(world, "all"), [])

    def test_a_material_that_has_not_been_read_yet_is_cancelled_without_being_used(self):
        with team([FACTS]) as world:
            add_document(world)
            material_id = listed(world)[0]["id"]
            self.assertEqual(json.loads(withdraw(world, material_id).body)["memories"], 0)
            self.assertEqual(world.server.evolution.dream_once()["materials"], [])
            self.assertEqual(world.server.evolution.llm.prompts, [])
            self.assertEqual(memories(world), [])
            item = listed(world)[0]
            self.assertEqual((item["status"], item["memoriesTotal"], item["chars"]), ("withdrawn", 0, len(DOC)))

    def test_a_material_being_read_by_the_model_waits_until_it_is_done(self):
        with team([FACTS]) as world:
            add_document(world)
            material_id = listed(world)[0]["id"]
            self.assertEqual([item["id"] for item in world.server.evolution.store.claim_materials()], [material_id])
            refused = withdraw(world, material_id)
            self.assertEqual(refused.status, 400)
            self.assertIn("正在处理", json.loads(refused.body)["error"])
            self.assertEqual(listed(world)[0]["status"], "running")

            # The process that claimed it died half-way: after the usual half hour the claim no longer counts.
            store = world.server.evolution.store
            store._db.execute(
                "UPDATE dream_materials SET claimed_at = ? WHERE id = ?",
                (int(time.time() * 1000) - STALE_CLAIM_MS - 1, material_id),
            )
            store._db.commit()
            self.assertEqual(withdraw(world, material_id).status, 200)
            self.assertEqual(listed(world)[0]["status"], "withdrawn")

    def test_a_finished_material_stays_withdrawn_while_the_background_finishes_with_it(self):
        # The withdrawal and the background's last step race: whichever comes second must not undo the other.
        with team([FACTS]) as world:
            add_document(world)
            material_id = listed(world)[0]["id"]
            store = world.server.evolution.store
            store.claim_materials()
            store._db.execute("UPDATE dream_materials SET claimed_at = 1 WHERE id = ?", (material_id,))
            store._db.commit()
            self.assertEqual(withdraw(world, material_id).status, 200)
            store.finish_material(material_id)
            self.assertEqual(listed(world)[0]["status"], "withdrawn")

    def test_bad_requests_are_refused_without_touching_anything(self):
        with team() as world:
            add_document(world)
            material_id = listed(world)[0]["id"]
            for payload in ({"workspace": "alpha"}, {"workspace": "alpha", "id": "no-such-material"}):
                raw = json.dumps(payload).encode("utf-8")
                response = world.transport.handle(
                    "POST",
                    "/admin/materials/withdraw",
                    {"Authorization": f"Bearer {ADMIN_TOKEN}", "Content-Type": "application/json", "Content-Length": str(len(raw))},
                    raw,
                )
                self.assertEqual(response.status, 400, response.body)
            self.assertEqual(listed(world)[0]["status"], "pending")

    def test_only_the_platform_admin_can_withdraw(self):
        with team() as world:
            add_document(world)
            material_id = listed(world)[0]["id"]
            raw = json.dumps({"workspace": "alpha", "id": material_id}).encode("utf-8")
            for token in ("", world.member):
                headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                response = world.transport.handle("POST", "/admin/materials/withdraw", headers, raw)
                self.assertEqual(response.status, 401)
            self.assertEqual(listed(world)[0]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
