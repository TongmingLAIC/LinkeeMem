"""SQL 方言：可见范围与协调表里与数据库相关的表达式集中在这里生成。

默认只用 SQLite；企业后端（PostgreSQL、国产库）以后实现各自子类，不改调用方。
"""
from __future__ import annotations


class SqlDialect:
    """方言基类。只声明生成 SQL 片段的方法，不持有连接。"""

    name = ""
    placeholder = "?"

    def json_extract(self, column: str, path: str) -> str:
        raise NotImplementedError

    def time_gt(self, a: str, b: str) -> str:
        """a 晚于 b 的判断，a/b 为列或占位符。"""
        raise NotImplementedError

    def time_lte(self, a: str, b: str) -> str:
        raise NotImplementedError

    def time_after_now(self, column: str) -> str:
        raise NotImplementedError

    def time_between(self, column: str) -> str:
        """落在两个占位符之间的条件。"""
        raise NotImplementedError


class SqliteDialect(SqlDialect):
    name = "sqlite"

    def json_extract(self, column: str, path: str) -> str:
        return f"json_extract({column},'{path}')"

    def time_gt(self, a: str, b: str) -> str:
        return f"julianday({a})>julianday({b})"

    def time_lte(self, a: str, b: str) -> str:
        return f"julianday({a})<=julianday({b})"

    def time_after_now(self, column: str) -> str:
        return f"julianday({column})>julianday('now')"

    def time_between(self, column: str) -> str:
        return f"{column} BETWEEN ? AND ?"


SQLITE = SqliteDialect()


class PostgresDialect(SqlDialect):
    """PostgreSQL 及兼容协议的后端（如人大金仓）。时间列存 ISO 文本，比较时转 timestamptz。"""

    name = "postgres"
    placeholder = "%s"

    def json_extract(self, column: str, path: str) -> str:
        key = path[2:] if path.startswith("$.") else path
        return f"({column}::jsonb ->> '{key}')"

    def time_gt(self, a: str, b: str) -> str:
        return f"(nullif({a},'')::timestamptz > ({b})::timestamptz)"

    def time_lte(self, a: str, b: str) -> str:
        return f"(nullif({a},'')::timestamptz <= ({b})::timestamptz)"

    def time_after_now(self, column: str) -> str:
        return f"(nullif({column},'')::timestamptz > now())"

    def time_between(self, column: str) -> str:
        return f"(nullif({column},'')::timestamptz BETWEEN %s::timestamptz AND %s::timestamptz)"


POSTGRES = PostgresDialect()
