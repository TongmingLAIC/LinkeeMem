# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""核心全文索引。词表由调用方按当前库和项目提供，不在核心内读取产品配置。"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from typing import Any

_WORD = re.compile(r"[0-9a-z]+")
_CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
_TRAILING_PUNCTUATION = "。．.！!？?；;，,、 "


def normalize_content(text: str) -> str:
    return " ".join(text.split()).casefold().rstrip(_TRAILING_PUNCTUATION)


def content_key(text: str) -> str:
    """空内容不产生去重键。"""
    normalized = normalize_content(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


def contains(text: str, word: str) -> bool:
    if not word:
        return False
    if word.isascii():
        return bool(re.search(r"(?<![a-zA-Z0-9])" + re.escape(word) + r"(?![a-zA-Z0-9])", text, re.I))
    return word.casefold() in text.casefold()


def matches(text: str, words: tuple | list) -> list[dict[str, Any]]:
    """同名术语保留词表中首个命中项，允许项目术语优先。"""
    found = {}
    for row in words:
        if any(contains(text, word) for word in (row["term"], *row.get("aliases", ()))):
            found.setdefault(row["term"], row)
    return list(found.values())


def _terms(text: str, vocabulary: tuple | list, *, indexing: bool) -> list[str]:
    canonical = [row["term"] for row in matches(text, vocabulary)]
    lowered = " ".join([text, *canonical]).casefold()
    terms = _WORD.findall(lowered)
    for run in _CJK.findall(lowered):
        # 索引同时保留单字和相邻双字。连续汉字查询只用双字，减少常用单字带来的噪声。
        if indexing or len(run) == 1:
            terms.extend(run)
        terms.extend(run[i:i + 2] for i in range(len(run) - 1))
    terms.extend(term.casefold() for term in canonical)
    return terms


def index_terms(text: str, vocabulary: tuple | list = ()) -> str:
    return " ".join(_terms(text, vocabulary, indexing=True))


def query_terms(text: str, vocabulary: tuple | list = ()) -> list[str]:
    return list(dict.fromkeys(_terms(text, vocabulary, indexing=False)))


def fts_match(terms: list[str]) -> str:
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def create_index(db: sqlite3.Connection) -> None:
    """在建表事务中创建外部内容索引。原文不可变，更新术语时只重建该行的倒排索引。"""
    db.execute("""CREATE TABLE segment_vec (
        id TEXT PRIMARY KEY NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
        model TEXT NOT NULL, dim INTEGER NOT NULL CHECK(dim > 0),
        vec BLOB NOT NULL CHECK(typeof(vec)='blob' AND length(vec)=dim*4),
        updated_at REAL NOT NULL
    )""")
    db.execute("CREATE VIRTUAL TABLE segments_fts USING fts5(terms, content='segments', content_rowid='rowid')")
    db.execute("INSERT INTO segments_fts(segments_fts) VALUES('rebuild')")
    db.execute("""CREATE TRIGGER segments_ai AFTER INSERT ON segments BEGIN
        INSERT INTO segments_fts(rowid, terms) VALUES(new.rowid, new.terms);
    END""")
    db.execute("""CREATE TRIGGER segments_ad AFTER DELETE ON segments BEGIN
        INSERT INTO segments_fts(segments_fts, rowid, terms) VALUES('delete', old.rowid, old.terms);
        DELETE FROM segment_vec WHERE id=old.id;
    END""")
    db.execute("""CREATE TRIGGER segments_au AFTER UPDATE OF terms ON segments
        WHEN old.terms IS NOT new.terms BEGIN
        INSERT INTO segments_fts(segments_fts, rowid, terms) VALUES('delete', old.rowid, old.terms);
        INSERT INTO segments_fts(rowid, terms) VALUES(new.rowid, new.terms);
    END""")
