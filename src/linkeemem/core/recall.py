"""同一 SQLite 读快照内按可见范围召回记忆、原文及出处。查询向量在进入本模块前计算。"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from . import anchors, events, visibility
from .embedding import Vector
from .search_text import fts_match, index_terms, matches, query_terms

_SEGMENTS = "segments s JOIN sources src ON src.id=s.source_id"
_SEGMENT_FIELDS = "s.*,src.person,src.layer,src.project,src.agent,src.session_key,src.device_id,src.device_type"
_TIME = re.compile(r"(上周|本周|这周)([一二三四五六日天])?|昨天|今天|前天|上个月|上月|本月|这个月|这一个月|最近一个月|最近一周")
_SCOPE = {"session": 0, "profile": 1, "global": 2}
_TIERS = {"direct": 0, "doc": 1, "rule": 2, "model": 3}


def _period(match: re.Match, now: datetime) -> tuple[str, str]:
    """日历周从周一开始。转成 UTC 闭区间，便于与显式 between 使用同一套 SQL。"""
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = timedelta(days=1)
    word = match[0]
    if match[1]:
        start = today - day * (today.weekday() + (7 if match[1] == "上周" else 0))
        if match[2]:
            start += day * min("一二三四五六日天".index(match[2]), 6)
        end = start + day * (1 if match[2] else 7)
    elif word in ("上个月", "上月"):
        end = today.replace(day=1)
        start = (end - day).replace(day=1)
    elif word in ("本月", "这个月"):
        start = today.replace(day=1)
        end = (start + 32 * day).replace(day=1)
    elif word in ("最近一周", "最近一个月", "这一个月"):
        return (now - day * (7 if word == "最近一周" else 30)).isoformat(), now.isoformat()
    else:
        start = today - day * {"今天": 0, "昨天": 1, "前天": 2}[word]
        end = start + day
    return start.isoformat(), (end - timedelta(microseconds=1)).isoformat()


def _intent(query: str) -> str:
    if re.search(r"如何|怎么做|操作步骤|流程|步骤|方法|\bhow (?:to|do I)\b", query, re.I):
        return "procedure"
    if re.search(r"发生|经历|经过|去过|哪天|什么时候|何时|\bwhen\b", query, re.I):
        return "episode"
    return "fact"


def _when(hit: dict) -> str:
    return hit.get("occurredAt") or hit.get("createdAt") or ""


def _ordered(hits: Iterable[dict]) -> list[dict]:
    # 稳定排序，同分时依次比较发生时间和范围。与旧引擎一致，向量在融合前不舍入。
    result = sorted(hits, key=lambda h: _SCOPE.get(h["scope"], 9))
    result.sort(key=_when, reverse=True)
    result.sort(key=lambda h: h["score"], reverse=True)
    return result


def _fuse(routes: list[list[dict]], *, expanded: bool = False) -> list[dict]:
    """按名次融合，不直接比较余弦和 BM25。补查只有两路，前几名应保留首轮偏好。"""
    if len(routes) == 1:
        return routes[0]
    offset = 2 if expanded else 60
    weights = (1.0, 0.5) if expanded else [1.0] * len(routes)
    scale = sum(weights) / (offset + 1)
    scores: dict[str, float] = {}
    sources: dict[str, set[str]] = {}
    results: dict[str, dict] = {}
    for weight, hits in zip(weights, routes, strict=True):
        for n, hit in enumerate(hits, 1):
            key = hit["id"]
            results.setdefault(key, hit)
            scores[key] = scores.get(key, 0.0) + weight / (offset + n)
            sources.setdefault(key, set()).update(hit["matchSource"].split("+"))
    for key, hit in results.items():
        hit.update(score=round(scores[key] / scale, 4), matchSource="+".join(sorted(sources[key])))
    return _ordered(results.values())


@dataclass
class _Pool:
    """每路检索先应用相同的 SQL 条件，截断后只把入选行转为公开格式。"""

    db: sqlite3.Connection
    tables: set[str]
    filters: dict
    limit: int
    segment: bool

    def __post_init__(self) -> None:
        self.sql, self.args = visibility.where(self.filters, segment=self.segment)
        self.table = _SEGMENTS if self.segment else "memories m"
        self.alias = "s" if self.segment else "m"
        self.fields = _SEGMENT_FIELDS if self.segment else "m.*"
        self.convert = visibility.segment_hit if self.segment else visibility.memory_hit

    def hits(self, scores: dict[str, float], route: str) -> list[dict]:
        if not scores:
            return []
        rows = self.db.execute(
            f"SELECT {self.fields} FROM {self.table} WHERE ({self.sql}) "
            f"AND {self.alias}.id IN (SELECT value FROM json_each(?))",
            [*self.args, json.dumps(list(scores))],
        )
        selected = {r["id"]: self.convert(r) for r in rows}
        return _ordered({**selected[k], "score": score, "matchSource": route}
                        for k, score in scores.items() if k in selected)

    def keywords(self, text: str, words: tuple, route: str = "keyword") -> list[dict]:
        terms = query_terms(text, words)
        if not terms:
            return []
        m = self.alias
        fts = "segments_fts" if self.segment else "memories_fts"
        if fts in self.tables:
            rows = self.db.execute(
                f"SELECT {m}.id,{m}.terms,-bm25({fts}) FROM {self.table} JOIN {fts} "
                f"ON {m}.rowid={fts}.rowid WHERE {fts} MATCH ? AND ({self.sql}) "
                f"ORDER BY bm25({fts}) LIMIT ?", [fts_match(terms), *self.args, self.limit],
            )
        else:
            # v1/v2 的记忆没有倒排索引，只读时不能补写 terms。
            rows = ((row[0], index_terms(row[1], words), None) for row in self.db.execute(
                f"SELECT {m}.id,{m}.text FROM {self.table} WHERE {self.sql}", self.args))
        wanted = set(terms)
        # 覆盖率按查询单元算：空格分出的每个词/连续中文串算一个单元，
        # 长句查询里一个单元命中实词就算命中该单元，不被切出的双字数量稀释。
        units = [u.casefold() for u in text.split() if u] or [text.casefold()]
        values = {}
        for key, indexed, strength in rows:
            words_in = set(indexed.split())
            hit = sum(1 for u in units if any(t in u for t in wanted & words_in))
            # 别名等词表扩展出的词不一定出现在原文里，仍按术语比例兜底。
            coverage = max(hit / len(units), len(wanted & words_in) / len(wanted))
            if coverage >= 0.2:
                values[key] = (coverage, strength if strength is not None else coverage)
        best = max((strength for _, strength in values.values()), default=0) or 1.0
        scores = {k: round(0.5 * cov + 0.5 * strength / best, 4) for k, (cov, strength) in values.items()}
        if len(scores) > self.limit:
            scores = dict(sorted(scores.items(), key=lambda x: -x[1])[:self.limit])
        return self.hits(scores, route)

    def vectors(self, vector: Vector | None) -> list[dict]:
        table = "segment_vec" if self.segment else "memory_vec"
        if vector is None or table not in self.tables:
            return []
        import numpy as np

        model, dim, data = vector
        if dim <= 0 or len(data) != dim * 4:
            return []
        query = np.frombuffer(data, dtype="<f4")
        norm = float(np.linalg.norm(query))
        if not norm or not np.isfinite(norm):
            return []
        # 仅拉取可见 id 和向量。限制单次矩阵大小，避免大库将全部 BLOB 载入 Python。
        rows = self.db.execute(
            f"SELECT v.id,v.vec FROM {self.table} JOIN {table} v ON v.id={self.alias}.id "
            f"WHERE ({self.sql}) AND v.model=? AND v.dim=? AND length(v.vec)=?",
            [*self.args, model, dim, len(data)],
        )
        ids, blocks = [], []
        while batch := rows.fetchmany(4096):
            ids.extend(r[0] for r in batch)
            matrix = np.frombuffer(b"".join(r[1] for r in batch), dtype="<f4").reshape(-1, dim)
            with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
                blocks.append((matrix @ query) / (np.linalg.norm(matrix, axis=1) * norm))
        if not ids:
            return []
        similarity = np.concatenate(blocks)
        order = np.argsort(-similarity)
        indices = order[(similarity[order] >= 0.4) & np.isfinite(similarity[order])][:self.limit]
        return self.hits({ids[i]: float(similarity[i]) for i in indices}, "vector")

    def named(self, text: str, words: tuple) -> list[dict]:
        names = [r["term"] for r in matches(text, words)]
        if self.segment:
            keys = {(a["kind"], a["value"]) for a in anchors.extract(text)}
            keys.update(("term", name) for name in names)
            keys.update((kind, m[0].upper()) for m in events.IDENTIFIER.finditer(text) for kind in anchors.STRONG)
            if not keys:
                return []
            if "segment_anchors" in self.tables:
                condition = """s.id IN (
                    SELECT a.segment_id FROM json_each(?) k JOIN segment_anchors a
                      ON a.kind=json_extract(k.value,'$[0]') AND a.value=json_extract(k.value,'$[1]'))"""
            else:
                # v2 片段的锚点只存在 meta 中，读取时不提前迁移。
                condition = """EXISTS (
                    SELECT 1 FROM json_each(s.meta,'$.anchors') a JOIN json_each(?) k
                      ON json_extract(a.value,'$.kind')=json_extract(k.value,'$[0]')
                     AND json_extract(a.value,'$.value')=json_extract(k.value,'$[1]'))"""
            params = [json.dumps(sorted(keys))]
            route = "anchor"
        else:
            # subject 本身未必出现在正文中。显式名字和别名对应的标准词均可带出关系。
            condition = "m.subject<>'' AND instr(?,lower(m.subject))>0"
            params = ["\n".join([text, *names]).lower()]
            route = "subject"
        return self.recent(condition, params, route)

    def recent(self, condition: str, params: list, route: str) -> list[dict]:
        created = "s.created_at" if self.segment else "m.recorded_at"
        rows = self.db.execute(
            f"SELECT {self.alias}.id FROM {self.table} WHERE ({self.sql}) AND ({condition}) "
            f"ORDER BY coalesce(nullif({self.alias}.occurred_at,''),{created}) DESC LIMIT ?",
            [*self.args, *params, self.limit],
        )
        return self.hits({row[0]: 1.0 for row in rows}, route)

    def search(self, text: str, words: tuple, vector: Vector | None) -> list[dict]:
        if not text:
            return self.recent("1", [], "time")
        named = self.named(text, words)
        keywords = self.keywords(text, words)
        vectors = self.vectors(vector)
        routes = [keywords]
        if vectors:
            routes.append(vectors)
        if named:
            routes.insert(0, named)
        return _fuse(routes)


# 两端都复核可见性与证据所有权，避免可见的引用关系带出越权原文或记忆。
_LINKS = f"""FROM evidence e JOIN memories m ON m.id=e.memory_id
             JOIN segments s ON s.id=e.segment_id JOIN sources src ON src.id=s.source_id
             WHERE e.withdrawn_at='' AND m.person=src.person AND m.layer=src.layer AND m.project=src.project"""


def _related(mem: _Pool, seg: _Pool, segments: list[dict]) -> list[dict]:
    if not segments:
        return []
    by_id = {hit["id"]: hit["score"] for hit in segments}
    links = mem.db.execute(
        f"SELECT e.memory_id,e.segment_id {_LINKS} AND ({mem.sql}) AND ({seg.sql}) "
        "AND e.segment_id IN (SELECT value FROM json_each(?))",
        [*mem.args, *seg.args, json.dumps(list(by_id))],
    )
    scores = {}
    for key, sid in links:
        scores[key] = max(scores.get(key, 0.0), by_id[sid])
    return mem.hits(scores, "evidence")[:mem.limit]


def _quotes(mem: _Pool, seg: _Pool, memories: list[dict], segments: list[dict]) -> None:
    if not memories:
        return
    by_id = {hit["id"]: hit for hit in memories}
    scores = {hit["id"]: hit["score"] for hit in segments}
    linked = mem.db.execute(
        f"SELECT {_SEGMENT_FIELDS}, e.memory_id {_LINKS} AND ({mem.sql}) AND ({seg.sql}) "
        "AND e.memory_id IN (SELECT value FROM json_each(?)) ORDER BY e.rowid",
        [*mem.args, *seg.args, json.dumps(list(by_id))],
    )
    for row in linked:
        quote = visibility.segment_hit(row)
        quote.update(score=scores.get(quote["id"], 0.0), matchSource="evidence")
        by_id[row["memory_id"]]["_quotes"].append(quote)
    for memory in memories:
        memory["_quotes"].sort(key=lambda q: q["score"], reverse=True)


# 第二轮只使用首轮可见命中中出现的新名称。
_WORD = r"[A-ZÀ-ÖØ-Þ][a-zA-ZÀ-ÖØ-öø-ɏ0-9_’'-]*"
_NAME = re.compile(r"(?<![a-zA-Z0-9])" + _WORD +
                   r"(?:(?:\s+(?:of|the|and|von|de|van|da)){0,2}\s+" + _WORD + r"){0,5}")
_QUOTED = re.compile(r"""[「『“《"]([\w .'-]{2,40})[」』”》"]""")
_CJK = re.compile(
    r"(?:(?:负责人|对接人|导师|经理|联系人|创始人|代号|客户|供应商)(?:是|为|叫|[:：])?|由|交给|联系|名叫|位于|名为)"
    r"([一-鿿]{2,12}?)(?=负责|处理|跟进|对接|担任|[的在于，。；、\s]|$)"
)
_SUBJECT = re.compile(r"^(?:[0-9]+[.、]\s*)?([一-鿿]{2,4})(?=负责|创办|创立|担任|主管|是.{1,20}的(?:负责人|导师|经理))")
_NOUN = re.compile(r"\b(?:is|was|of|named|called) (?:an? |the )?([a-z][a-z-]*(?: [a-z][a-z-]*){0,2})[.!?]?$")
_SKIP = frozenset("a an the what which where when how who why from in on is did do does are was were "
                  "this that these those he she they it i we you its there here his her their to of by "
                  "and at as for with".split())


def _names(text: str) -> Iterable[str]:
    for pattern in (_QUOTED, _CJK, _SUBJECT, _NAME, _NOUN):
        for m in pattern.finditer(text):
            value = (m.group(1) if m.lastindex else m.group()).strip()
            value = value.removeprefix("The ").removeprefix("A ")
            if 2 <= len(value) <= 64 and value.casefold() not in _SKIP:
                yield value


def _expansion_query(query: str, passages: Iterable[str]) -> str:
    """从相关句子中选择最多三个新名称。"""
    original = query.casefold()
    wanted = set(query_terms(query)) - _SKIP
    subjects = {name.casefold() for name in _names(query)}
    best = 0
    chosen: dict[str, str] = {}
    for passage in passages:
        for line in re.split(r"[\r\n。！？；]+|(?<=[a-z])\. +", passage[:4000]):
            if not line.strip():
                continue
            folded = line.casefold()
            overlap = len(wanted.intersection(query_terms(line)))
            anchors = sum(name in folded for name in subjects)
            relevance = anchors * (len(wanted) + 1) + overlap
            if relevance < best or (relevance == best and len(chosen) == 3):
                continue
            for name in _names(line):
                if name.casefold() in original:
                    continue
                if relevance > best:
                    best = relevance
                    chosen.clear()
                chosen.setdefault(name.casefold(), name)
                if len(chosen) == 3:
                    break
    return " ".join(chosen.values())


def _rerank(hits: list[dict], filters: dict, intent: str, now: str) -> list[dict]:
    """同主体的值型记忆和同一证据的结论在原有名次之间重排，其他命中保留相关性次序。"""
    def priority(hit: dict) -> tuple:
        current = (hit["validFrom"] <= now and (not hit["validTo"] or hit["validTo"] > now))
        # 同一主题跨层冲突时，本人的说法优先于团队默认；团队机器人只有团队层，不受影响。
        return (not current, hit["layer"] != "member" and not filters.get("layer"), hit["conflict"],
                _TIERS.get(hit["sourceTier"], 4),
                -hit["confidence"], bool(filters.get("layer") and filters["layer"] != hit["layer"]),
                bool(filters.get("project") and filters["project"] != hit["project"]),
                not hit["_quotes"], intent == "procedure" and hit["kind"] not in {"skill", "experience", "workflow"})

    groups = {}
    for index, hit in enumerate(hits):
        if hit["_quotes"]:
            group = ("evidence", hit["_quotes"][0]["id"])
        elif hit["subject"]:
            group = ("subject", hit["subject"], hit["kind"])
        else:
            group = ("score", hit["score"])
        groups.setdefault(group, []).append(index)
    for indices in groups.values():
        ordered = sorted((hits[i] for i in indices), key=priority)
        for i, hit in zip(indices, ordered):
            hits[i] = hit
    return hits


def rank(db: sqlite3.Connection, query: str, filters: dict, *, top_k: int,
         vector: Vector | None = None, expand: int = 0, rerank: bool = True,
         words: tuple = (), collect: Callable[[list[dict]], None] | None = None) -> tuple[list[dict], list[dict]]:
    """返回可供预算和层级配额选择的两组候选。全程共用调用方的只读快照。

    要事件块时，调用方通过 collect 拿到全部片段候选，包括没有要求返回片段的情况。
    """
    query = query[:500].strip()
    if not query_terms(query):
        return [], []
    now = datetime.now(timezone.utc)
    text = query
    if period := _TIME.search(query):
        if filters.get("between") is None:
            filters = {**filters, "between": _period(period, now)}
        text = (query[:period.start()] + " " + query[period.end():]).strip(" ，。！？?的")
        if text in {"做了什么", "发生了什么", "有什么", "记录", "有哪些记录", "的记录"}:
            text = ""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    include = filters.get("include", ["memory", "segments"])
    use_mem = "memory" in include
    use_seg = "segments" in tables and ("segments" in include or "evidence" in include or "events" in include)
    limit = max(50, (top_k + 1) * 5)
    mem = _Pool(db, tables, filters, limit, False)
    seg = _Pool(db, tables, filters, limit, True)
    memories = mem.search(text, words, vector) if use_mem else []
    segments = seg.search(text, words, vector) if use_seg else []
    if expand == 1:
        seeds = _ordered([*memories, *segments])[:min(3, top_k)]
        extra = _expansion_query(query, (h["content"] for h in seeds))
        if extra:
            # 不将命中的新实体送给向量服务，第二轮仍然使用首轮的可见范围。
            for pool, first, enabled in ((mem, memories, use_mem), (seg, segments, use_seg)):
                if enabled and (second := pool.search(extra, words, None)):
                    first[:] = _fuse([first, second], expanded=True)
    if use_mem and segments and "evidence" in tables:
        related = _related(mem, seg, segments)
        if related:
            memories = _fuse([memories, related])
    for memory in memories:
        memory["_quotes"] = []
    if "evidence" in tables:
        _quotes(mem, seg, memories, segments)
    if rerank:
        _rerank(memories, filters, _intent(query), now.isoformat())
        # 旧接口在选定前 k 条之后按三位小数同分、发生时间较新者优先展示。
        # 只处理单层的独立结论，保留同主体、证据或冲突组的裁决顺序。
        head = memories[:top_k]
        if len({m["layer"] for m in head}) == 1 and not any(
            m["subject"] or m["_quotes"] or m["conflict"] for m in head
        ):
            head.sort(key=_when, reverse=True)
            head.sort(key=lambda h: round(h["score"], 3), reverse=True)
            memories[:top_k] = head
    if collect is not None:
        collect(segments)
    return memories, segments if "segments" in include else []
