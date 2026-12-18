"""Per-request ACLs on real imports, reads, listings and cached indices."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from make_legacy_fixture import environment
from linkeemem.auth import AccessStore, AuthContext, ROLE_SCOPES, current_access, current_auth
from linkeemem.engine.config import DataSettings
from linkeemem.server import build_app


class MaterialVisibilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, environment(self.data), clear=True))
        self.enterContext(patch.dict(DataSettings.model_config, env_file=None))
        self.app = build_app()
        self.addCleanup(self.app.evolution.close)
        self.policy = AccessStore.open(self.data / "policy.json")
        self.policy.set_projects("shared", {"release": {"members": ["alice", "bob"]}})
        self.addCleanup(current_access.reset, current_access.set(self.policy))
        self.addCleanup(current_auth.reset, current_auth.set(None))
        self.login("alice")

    def login(self, name, role="member"):
        current_auth.set(AuthContext("shared", name, role, "test", ROLE_SCOPES[role], name))

    def read(self, tool, args):
        op = self.app.call_tool("operation_begin", {"mode": "read", "pin_workspace": False})["operation_id"]
        try:
            return self.app.call_tool(tool, {"operation_id": op, **args})
        finally:
            self.app.call_tool("operation_close", {"operation_id": op})

    def write(self, tool, **args):
        op = self.app.call_tool("operation_begin", {"mode": "write", "pin_workspace": False})["operation_id"]
        try:
            result = self.app.call_tool(tool, {"operation_id": op, **args})
            self.assertFalse(any(row["status"] == "failed" for row in result["results"]), result)
        finally:
            self.app.call_tool("operation_close", {"operation_id": op})

    def test_keyword_search_and_document_listing(self):
        self.write("kb_add_text", source="private.md", text="violet private", visibility="private")
        self.write("kb_add_text", source="shared.md", text="violet shared")
        self.write("kb_add_text", source="project.md", text="violet project",
                   visibility="project", project="release")
        for person, names in (("alice", {"private", "project", "shared"}),
                              ("bob", {"project", "shared"}), ("carol", {"shared"})):
            self.login(person)
            listing = self.read("kb_list_documents", {})
            self.assertEqual({Path(x["path"]).stem for x in listing["items"]}, names)
            results = self.read("kb_search", {"query": "violet"})["results"]
            self.assertEqual({x["text"].split()[-1] for x in results}, names)
            self.assertEqual(self.read("kb_count", {})["chunks"], len(names))

    def test_table_access(self):
        for table, options in (("public_data", {}), ("secret", {"visibility": "private"}),
                               ("project_data", {"visibility": "project", "project": "release"})):
            self.write("db_import_records", table=table, records=[{"id": 1}], **options)
        query = "SELECT * FROM public_data AS a JOIN secret AS b ON a.id=b.id"
        self.assertEqual(self.read("db_query_sql", {"sql": query})["returned_count"], 1)
        self.login("bob")
        self.assertEqual(set(self.read("db_list_tables", {})["tables"]), {"public_data", "project_data"})
        for sql in (query, "SELECT * FROM (SELECT * FROM SECRET) AS t",
                    "WITH tmp AS (SELECT id FROM secret) SELECT * FROM tmp"):
            with self.assertRaisesRegex(Exception, "(?i)secret"):
                self.read("db_query_sql", {"sql": sql})
        with self.assertRaisesRegex(Exception, "secret"):
            self.read("db_describe_table", {"table": "secret"})
        self.login("carol")
        self.assertEqual(self.read("db_list_tables", {})["tables"], ["public_data"])

    def test_sqlite_view_and_legacy_tables(self):
        self.write("db_import_records", table="secret", records=[{"n": 1}], visibility="private")
        folder = self.data / "memory/storage/shared"
        with closing(sqlite3.connect(folder / "demo.db")) as db, db:
            db.execute("CREATE VIEW projected AS SELECT n FROM secret")
            db.execute("CREATE TABLE old(n TEXT)")
        self.login("bob")
        with self.assertRaisesRegex(Exception, "secret"):
            self.read("db_query_sql", {"sql": "SELECT * FROM projected"})
        self.assertIn("old", self.read("db_list_tables", {})["tables"])
        self.assertEqual(self.read("db_query_sql", {"sql": "SELECT * FROM old"})["rows"], [])

    def test_chroma_filters_rank_only_visible_results(self):
        from linkeemem.engine.capabilities.kb.providers.chroma_store import ChromaVectorStore

        async def check():
            store = ChromaVectorStore(persist_dir=self.data / "vectors", collection_name="demo", dimension=2)
            try:
                await store.add(
                    ids=["old", "secret", "project"], texts=["legacy", "hidden", "shared"],
                    embeddings=[[0.0, 1.0], [1.0, 0.0], [0.9, 0.1]],
                    metadatas=[{"source": "old.md"}, {"visibility": "private", "owner": "alice"},
                               {"visibility": "project", "project": "release"}],
                )
                self.assertEqual([x.id for x in await store.query([1, 0], top_k=1)], ["secret"])
                self.login("bob")
                self.assertEqual([x.id for x in await store.query([1, 0], top_k=1)], ["project"])
                self.assertEqual(await store.query([1, 0], where={"owner": "alice"}), [])
                self.login("carol")
                self.assertEqual([row[0] for row in await store.get_all_texts()], ["old"])
            finally:
                await store.aclose()

        asyncio.run(check())

    def test_file_path_and_reindex_permissions(self):
        from linkeemem.engine.capabilities.kb.indexer import _iter_raw_documents

        profile = self.data / "memory/data/profiles/shared"
        source = profile / "uploads"
        source.mkdir(parents=True)
        (source / "confidential.md").write_text("private instructions", encoding="utf-8")
        self.write("kb_add_path", path=str(source), visibility="private")
        chunks = list(_iter_raw_documents(profile, chunk_size=800, chunk_overlap=50))
        self.assertEqual([c.metadata["visibility"] for c in chunks], ["private"])
        self.login("bob")
        self.assertEqual(self.read("kb_list_documents", {})["items"], [])
        self.assertEqual(self.read("kb_search", {"query": "instructions"})["count"], 0)

    def test_private_csv_import(self):
        source = self.data / "memory/data/profiles/shared/uploads/budget.csv"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("budget\n100\n", encoding="utf-8")
        self.write("db_import_path", path=str(source), visibility="private")
        self.assertIn("budget", self.read("db_list_tables", {})["tables"])
        self.login("bob")
        self.assertEqual(self.read("kb_list_documents", {})["items"], [])
        self.assertEqual(self.read("db_list_tables", {})["tables"], [])
        with self.assertRaisesRegex(Exception, "budget"):
            self.read("db_query_sql", {"sql": "SELECT * FROM budget"})

    def test_lancedb_pushes_acl_into_both_searches(self):
        from linkeemem.engine.capabilities.kb.providers.lancedb_store import LanceDBVectorStore

        store = object.__new__(LanceDBVectorStore)
        store._collection_name = "test"
        store._client = Mock()
        query = store._client.open_table.return_value.search.return_value
        query.where.return_value = query
        query.distance_type.return_value.limit.return_value.to_list.return_value = []
        query.select.return_value.to_list.return_value = []
        asyncio.run(store.query([1, 0], where={"source": "doc"}))
        predicate = query.where.call_args.args[0]
        self.assertIn("visibility", predicate)
        self.assertIn("release", predicate)
        self.assertIn("alice", predicate)
        self.assertIn("source", predicate)
        self.assertEqual(query.where.call_args.kwargs, {"prefilter": True})
        self.login("carol")
        asyncio.run(store.get_all_texts())
        predicate = query.where.call_args.args[0]
        self.assertNotIn("release", predicate)
        self.assertNotIn("alice", predicate)
        self.assertIn("carol", predicate)
