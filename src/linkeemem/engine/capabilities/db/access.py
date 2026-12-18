"""Table-level permissions stored in the library, separate from query data."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from linkeemem.engine.core.errors import CapabilityError

from ..material_access import audience


class TableAccess:
    def __init__(self, path: Path | None):
        self.path = path

    def denied(self) -> set[str]:
        caller = audience()
        if caller.unrestricted or self.path is None or not self.path.exists():
            return set()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='table_acl'").fetchone():
                return set()  # Existing libraries predate table ACLs.
            return {
                row["table_name"].casefold()
                for row in conn.execute("SELECT * FROM table_acl")
                if not caller.allows(dict(row))
            }

    def visible(self, tables: list[str]) -> list[str]:
        denied = self.denied()
        return [name for name in tables if name.casefold() not in denied]

    def check(self, table: str) -> None:
        if table.casefold() in self.denied():
            raise CapabilityError("db", f"Table '{table}' is not visible to this caller")

    def check_query(self, sql: str, dialect: str) -> set[str]:
        denied = self.denied()
        if not denied:
            return denied
        from sqlglot import exp, parse
        from sqlglot.errors import SqlglotError
        from sqlglot.optimizer.scope import traverse_scope

        try:
            for statement in parse(sql, read="mysql" if dialect == "dolt" else dialect):
                if not isinstance(statement, exp.Query):
                    raise CapabilityError("db", "Only table-checked queries are allowed")
                for scope in traverse_scope(statement):
                    for _, source in scope.selected_sources.values():
                        if isinstance(source, exp.Table) and source.name.casefold() in denied:
                            raise CapabilityError("db", f"Table '{source.name}' is not visible to this caller")
        except SqlglotError as exc:
            raise CapabilityError("db", "Could not verify table access") from exc
        return denied

    def reserve(self, table: str, labels: dict[str, str] | None, *, existing: bool) -> None:
        # Publish permissions before any rows become readable in the SQL DB.
        # Imports never relabel an existing table or loosen a previous ACL.
        if self.path is None:
            if labels and labels["visibility"] != "team":
                raise CapabilityError("db", "Restricted imports require a library")
            return
        if labels is None:
            self.check(table)
            return
        from ..memory.providers.sqlite_store import SQLiteMemoryStore

        store = SQLiteMemoryStore(db_path=self.path)
        if store.read_only:
            raise CapabilityError("db", store.read_only)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT * FROM table_acl WHERE table_name = ? COLLATE NOCASE", (table,)
            ).fetchone()
            if previous and not audience().allows(dict(previous)):
                raise CapabilityError("db", f"Table '{table}' is not visible to this caller")
            if previous or existing:
                previous = dict(previous) if previous else {"visibility": "team"}
                if previous["visibility"] != labels["visibility"] or (
                    labels["visibility"] == "project" and previous["project"] != labels["project"]
                ):
                    raise CapabilityError("db", f"Table '{table}' already has a different visibility")
                if "table_name" in previous:
                    return
            conn.execute(
                "INSERT INTO table_acl(table_name, visibility, owner, project, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (table, labels["visibility"], labels["owner"], labels["project"], time.time()),
            )

@contextmanager
def guard_sqlite_tables(conn):
    """Check physical reads too, including tables reached through SQLite views."""
    access = conn.get_execution_options().get("linkeemem_table_acl")
    if access is None or audience().unrestricted:
        yield
        return
    raw = conn.connection.driver_connection
    if not raw.in_transaction:
        raw.execute("BEGIN")
    # Pin the data snapshot before refreshing permissions, so a newly created
    # private table cannot appear between validation and the actual SELECT.
    raw.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
    denied = access.denied()
    if not denied:
        yield
        return

    def authorize(action, table, _column, _db, _view):
        if action == sqlite3.SQLITE_READ and table and table.casefold() in denied:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    raw.set_authorizer(authorize)
    try:
        yield
    finally:
        raw.set_authorizer(None)
