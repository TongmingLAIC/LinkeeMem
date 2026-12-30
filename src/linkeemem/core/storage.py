"""存储后端接口约定。

阶段 0 只定义语义边界，不改变运行时行为：默认继续用 SQLite，由现有模块直接执行 SQL。
以后接入企业后端（PostgreSQL、国产库等）时，各后端实现这里的协议，并通过契约测试验收。
用户可见的行为（可见范围、时效、召回字段）以现有实现为准。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator, Protocol

from .scope import Scope


@dataclass(frozen=True)
class Capabilities:
    """后端能力声明，启动自检和降级提示据此选择性启用。"""

    name: str = "sqlite"
    full_text: bool = True          # 原生全文索引；没有时用倒排表 memory_terms 兜底
    json_query: bool = True         # 库内 JSON 查询；没有时热字段用独立列
    vector: str = "none"            # none | brute | pgvector | external
    skip_locked: bool = True        # 支持 SELECT ... FOR UPDATE SKIP LOCKED；没有时走 CAS 认领
    empty_string_is_null: bool = False  # 达梦 Oracle 模式等为 True，空串条件改走 not_empty()


class MemoryStore(Protocol):
    """单 profile 的记忆库：记忆、来源、片段、证据、提案、审计与任务。"""

    def candidates(self, scope: Scope, terms: list[str], limit: int) -> list[dict]:
        """关键词/向量候选（标识与得分），由召回层再排序。"""
        ...

    def page(self, scope: Scope, limit: int, cursor: str = "") -> list[dict]:
        """按 scope 过滤后的分页结果。"""
        ...

    def get(self, memory_id: str) -> dict | None: ...

    def transaction(self) -> Iterator[Any]:
        """写事务：同一事务内写业务行与 outbox 行。"""
        ...


class TextIndex(Protocol):
    def search(self, scope: Scope, terms: list[str], limit: int) -> list[tuple[str, float]]: ...
    def update(self, memory_id: str, terms: str) -> None: ...
    def delete(self, memory_id: str) -> None: ...


class VectorIndex(Protocol):
    def search(self, scope: Scope, vector: list[float], k: int) -> list[tuple[str, float]]: ...
    def upsert(self, memory_id: str, vector: list[float]) -> None: ...
    def delete(self, memory_ids: list[str]) -> None: ...


class TaskQueue(Protocol):
    """跨实例任务队列（dream、graph_extract 等）。租约到期后可被任意实例回收。"""

    def enqueue(self, kind: str, ref: str, payload: dict | None = None) -> str: ...
    def claim(self, worker: str, kinds: list[str], lease_seconds: int, limit: int = 1) -> list[dict]: ...
    def complete(self, task_id: str, worker: str) -> None: ...
    def fail(self, task_id: str, worker: str, retry_after_seconds: int = 0) -> None: ...
    def reclaim_expired(self) -> int: ...


class Outbox(Protocol):
    """跨存储一致性的投递箱：业务写入同事务追加，后台投递器按批消费。"""

    def add(self, conn: Any, kind: str, key: str, payload: dict) -> str: ...
    def claim(self, worker: str, limit: int, lease_seconds: int) -> list[dict]: ...
    def done(self, outbox_id: str) -> None: ...
    def retry(self, outbox_id: str, delay_seconds: int, error: str = "") -> None: ...


class LeaseStore(Protocol):
    """定时任务（tidy、evolution 轮转）的跨实例互斥。"""

    def acquire(self, name: str, holder: str, ttl_seconds: int) -> bool: ...
    def renew(self, name: str, holder: str, ttl_seconds: int) -> bool: ...
    def release(self, name: str, holder: str) -> None: ...


class BlobStore(Protocol):
    """大文件、文档与索引快照。默认本地目录，企业可换 S3 协议对象存储。"""

    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...
