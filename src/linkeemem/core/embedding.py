"""片段向量的编码约定与持久化。调用方在写事务之外完成模型调用。"""
from __future__ import annotations

import math
import sqlite3
import struct
import time
from typing import Protocol

Vector = tuple[str, int, bytes]


class SegmentProvider(Protocol):
    name: str
    model: str

    @property
    def dimension(self) -> int: ...

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


def encode_segments(texts: list[str], provider: SegmentProvider) -> list[Vector]:
    """按原始顺序返回整批小端 float32 向量。拒绝缺行或维度不一致的响应，避免证据错位。"""
    if not texts:
        return []
    vectors = provider.embed_texts(texts)
    if len(vectors) != len(texts):
        raise ValueError("嵌入服务返回的向量条数与片段数不符")
    return _encode(vectors, provider)


def encode_query(query: str, provider: SegmentProvider) -> Vector:
    """模型可以为问题和正文使用不同的嵌入前缀。"""
    embed = getattr(provider, "embed_query", None)
    return _encode([embed(query)], provider)[0] if embed else encode_segments([query], provider)[0]


def _encode(vectors: list[list[float]], provider: SegmentProvider) -> list[Vector]:
    dim = provider.dimension or len(vectors[0])
    model = f"{provider.name}:{provider.model}"
    encoded = []
    for vec in vectors:
        if not dim or len(vec) != dim:
            raise ValueError("片段向量维度不符")
        if any(isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v) for v in vec):
            raise ValueError("片段向量包含无效数值")
        try:
            data = struct.pack(f"<{dim}f", *vec)
        except OverflowError as exc:
            raise ValueError("片段向量超出 float32 数值范围") from exc
        encoded.append((model, dim, data))
    return encoded


def store_vectors(db: sqlite3.Connection, rows: list[tuple[str, Vector]], *, memory: bool = False) -> None:
    """加入调用方的写事务。若编码期间片段已被删除，跳过该行。"""
    if not rows:
        return
    if not db.in_transaction:
        raise ValueError("请在核心写事务内存储片段向量")
    now = time.time()
    table, parent = ("memory_vec", "memories") if memory else ("segment_vec", "segments")
    db.executemany(f"""
        INSERT INTO {table}(id, model, dim, vec, updated_at)
        SELECT id, ?, ?, ?, ? FROM {parent} WHERE id=?
        ON CONFLICT(id) DO UPDATE SET model=excluded.model, dim=excluded.dim,
            vec=excluded.vec, updated_at=excluded.updated_at
    """, ((model, dim, vec, now, item_id) for item_id, (model, dim, vec) in rows))
