import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from linkeemem import lifecycle, records
from linkeemem.auth import AccessStore
from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.memory_port import run_on_own_loop


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {"LINKEE_DATA_ROOT": str(root / "memory"), "SKILL_EVOLUTION_DATA_DIR": str(root / "evolution")},
                clear=True,
            )
        )
        self.profile = "demo"
        self.path = root / "memory" / "storage" / self.profile / "memory.db"
        self.store = SQLiteMemoryStore(db_path=self.path)
        self.access = AccessStore.open(root / "policy.json")

    def save(self, text, person="owner", layer="member", origin="agent"):
        return run_on_own_loop(
            self.store.save(text, profile=self.profile, metadata={"person": person, "layer": layer, "origin": origin})
        )

    def record(self, text, person="owner"):
        return records.ingest(
            self.profile, [{"type": "note", "timestamp": 1000, "data": {"text": text}}], person=person
        )["ids"][0]

    def mark(self, mid, source, kind):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """INSERT INTO memory_evidence(memory_id,source_kind,source_ref,method,created_at)
                VALUES (?,?,?,'rule',1)""",
                (mid, kind, source),
            )

    def test_topic_token_self_only_and_bytes_erased(self):
        text = "synthetic-forget-marker-23671"
        m, r = self.save(text), self.record(text)
        other = self.save(text + " other", person="colleague")
        team = self.save("derived team", layer="team")
        self.mark(team, m, "memory")
        first = lifecycle.forget_topic("demo", "owner", text, now=100)
        self.assertEqual({i["id"] for i in first["items"]}, {m, r})
        self.assertEqual([i["id"] for i in first["team_items"]], [team])
        confirm = dict(dry_run=False, confirm_token=first["confirm_token"])
        with self.assertRaises(ValueError):
            lifecycle.forget_topic("demo", "owner", text, ids=[other], now=105, **confirm)
        with self.assertRaises(ValueError):
            lifecycle.forget_topic("demo", "owner", text, ids=[m], now=401, **confirm)
        self.assertEqual(lifecycle.forget_topic("demo", "owner", text, ids=[m, r], now=105, **confirm)["archived"], 2)
        with self.assertRaises(ValueError):
            lifecycle.forget_topic("demo", "owner", text, ids=[m], now=106, **confirm)
        # 单独使用同一库中没有任何其他来源的标记，核实归档 30 天后 DB 与 WAL 字节。
        marker = "lifecycle_erasure_exclusive_0987"
        mid = self.record(marker)
        preview = lifecycle.forget_topic("demo", "owner", marker, now=105)
        lifecycle.forget_topic(
            "demo", "owner", marker, ids=[mid], dry_run=False, confirm_token=preview["confirm_token"], now=106
        )
        self.assertEqual(lifecycle.sweep("demo", now=105 + 29 * 86400)["purged"], 0)
        self.assertEqual(lifecycle.sweep("demo", now=107 + 30 * 86400)["purged"], 3)
        for filename in (self.path, Path(str(self.path) + "-wal")):
            if filename.exists():
                self.assertNotIn(marker.encode(), filename.read_bytes())

    def test_departure_export_transfer_and_due_purge(self):
        m = self.save("owner workflow")
        r = self.record("owner raw")
        team = self.save("shared", layer="team", origin="model")
        self.mark(team, m, "memory")
        receipt = lifecycle.depart("demo", "owner", access=self.access, now=100)
        self.assertEqual(receipt["archived"], 2)
        self.assertEqual(json.loads(self.access.path.read_text(encoding="utf-8"))["departed"]["demo"]["owner"], 100)
        exported = [json.loads(x)["item"]["id"] for x in lifecycle.export_departure("demo", "owner").splitlines()]
        self.assertEqual(set(exported), {m, r})
        self.assertEqual(lifecycle.transfer("demo", "owner", "new-owner")["transferred"], 2)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT status,person FROM records WHERE id=?", (r,)).fetchone(), ("active", "new-owner")
            )
            self.assertEqual(
                json.loads(db.execute("SELECT metadata FROM memory_v2 WHERE id=?", (team,)).fetchone()[0])[
                    "departedSources"
                ],
                ["owner"],
            )
        lifecycle.depart("demo", "new-owner", access=self.access, now=200)
        self.assertEqual(lifecycle.sweep("demo", now=200 + 31 * 86400)["purged"], 0)
        self.assertEqual(lifecycle.sweep("demo", now=201 + 90 * 86400)["purged"], 2)
        self.record("immediate", person="third")
        lifecycle.depart("demo", "third", access=self.access, now=200)
        self.assertEqual(lifecycle.purge_departure("demo", "third")["purged"], 1)

    def test_withdraw_only_last_source_and_review_agent(self):
        model = self.save("derived", origin="model")
        agent = self.save("human")
        for mid in (model, agent):
            self.mark(mid, "one", "material")
        self.mark(model, "two", "material")
        result = lifecycle.withdraw("demo", "material", "one")
        self.assertEqual((result["archived"], result["reviews"]), (0, 1))
        self.assertEqual(lifecycle.withdraw("demo", "material", "two")["archived"], 1)
        self.assertEqual(lifecycle.withdraw("demo", "material", "two")["archived"], 0)

    def test_rejoining_does_not_reuse_a_closed_departure(self) -> None:
        self.save("first assignment")
        lifecycle.depart("demo", "owner", access=self.access, now=100)
        lifecycle.transfer("demo", "owner", "second")
        new = self.save("second assignment")
        lifecycle.depart("demo", "owner", access=self.access, now=200)
        retried = lifecycle.depart("demo", "owner", access=self.access, now=300)
        self.assertEqual(retried["departed_at"], 200)
        exported = json.loads(lifecycle.export_departure("demo", "owner"))
        self.assertEqual(exported["item"]["id"], new)

    def test_purge_removes_preference_quote_from_undo_history(self) -> None:
        from linkeemem import tidy
        from linkeemem.proposals import propose

        marker = "only-in-archived-quote-63391"
        mid = self.save(marker)
        with closing(tidy._db("demo")) as db, db:
            db.execute("UPDATE memory_v2 SET metadata=json_set(metadata,'$.quote',?) WHERE id=?", (marker, mid))
            item, = tidy._memories(db, [mid])
            pid = propose(db, "fold", item, [mid], payload={}, reason="合成测试")
        with patch("linkeemem.tidy.time.time", return_value=1000):
            tidy.decide("demo", pid, "apply", actor="owner", person="owner")
        with closing(tidy._db("demo")) as db:
            self.assertIn(marker, db.execute("SELECT decision FROM tidy_proposals WHERE id=?", (pid,)).fetchone()[0])
        self.assertEqual(lifecycle.sweep("demo", now=1001 + 30 * 86400)["purged"], 1)
        for filename in (self.path, Path(str(self.path) + "-wal")):
            if filename.exists():
                self.assertNotIn(marker.encode(), filename.read_bytes())
        self.assertEqual(tidy.list_proposals("demo", status="applied")["items"][0]["id"], pid)
        self.assertRaises(ValueError, tidy.decide, "demo", pid, "undo", actor="owner")

    def test_console_archive_and_delete_withdraw_shared_evidence(self) -> None:
        from linkeemem.admin_data import delete_memory, set_memory_status

        for hard in (False, True):
            source = self.save(f"private {hard}")
            shared = self.save(f"shared {hard}", layer="team", person="team", origin="model")
            self.mark(shared, source, "memory")
            if hard:
                delete_memory("demo", source)
            else:
                set_memory_status("demo", source, "archived")
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute(
                    "SELECT status,json_extract(metadata,'$.archivedBy') FROM memory_v2 WHERE id=?", (shared,)
                ).fetchone()
                self.assertEqual(row, ("archived", "source_withdrawn"))
