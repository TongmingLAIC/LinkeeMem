"""事件库的检索，不调用模型：用归并时给每条记录算好的向量。

引擎自带的检索查的是模型写出的标题、摘要和事实，那些要完整构建之后才有。
归并这一步已经给每条记录算过向量，用的是同一个中心，所以这里照原版的口径做：
问题也变成向量、减去中心，和每条记录比相似度，再按事件汇总。完整构建过的库再把
模型写出的标题摘要和事实的向量算进去，它们用的是同一个中心。

两种用法：event_search 在只归并的库上用 search()；memory_recall 自动带上事件时，
服务把一个 profile 里所有能查的库各排一遍，按同一个分数合并，用 describe() 和
format_events() 出结果。

这里读的是引擎的内部表（on_vectors、events、event_observations、sage_events、
sage_embeddings、sage_facts 等），引擎的表结构变了，这个文件要跟着改。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import numpy as np

from linkeemem.events.engine.online.clustering import unit

# 订单号、交易号、运单号、预订号：问题里出现它们时，对应的事件直接排到最前面。
STRONG_ANCHORS = ("order_id", "transaction_id", "tracking_id", "reservation_id")
# 比这么短的标识不算数，免得“1”“20”这样的字样把不相干的事件顶到最前面。
MIN_IDENTIFIER = 4
# 每条记录在返回里最多显示多少字。
MAX_RECORD_CHARS = 500
# 自动带给 memory_recall 的一个事件里最多列几条记录。
MAX_EVENT_RECORDS = 8
# 打分时问题里的字面成分占多大比重，其余是向量相似度。0 表示只按向量。
LEXICAL_WEIGHT = 0.0
NOTE = "这个库只归并了记录，没有标题和摘要；下面是按意思找到的事件和其中的原始记录。"
_WORD = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")


class EventIndex:
    """一个库里的全部记录向量和事件归属，按时间排好。

    完整构建过的库另外带着模型写出的标题摘要，以及标题摘要和事实各自的向量。
    """

    def __init__(self, memory: Any) -> None:
        connection = memory.connection
        rows = connection.execute(
            "SELECT v.observation_id, v.vector_json, v.grounding_json, o.start_time,"
            " json_extract(o.observation_json,'$.source')"
            " FROM on_vectors v JOIN observations o ON o.observation_id = v.observation_id"
            " ORDER BY o.start_time, v.observation_id").fetchall()
        if not rows:
            raise ValueError("这个库还没有记录，先用 event_add 写入")
        grounding = [json.loads(row[2]) for row in rows]
        center = memory.get_metadata("online_center") or {}
        mean = np.asarray(center.get("mean") or [], dtype=float)
        if mean.size == 0:
            raise ValueError("这个库还没有归并，先用 event_build 构建")
        self.mean = mean
        vectors = np.asarray([json.loads(row[1]) for row in rows], dtype=float)
        if vectors.shape[1] != mean.size:
            raise ValueError("记录的向量维度与归并时记下的不一致，这个库建坏了")
        # 归并时每条记录存的是减去中心之前的单位向量，这里统一减去中心再归一；和中心重合的记录不提供任何语义信息。
        residual = vectors - mean
        lengths = np.linalg.norm(residual, axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            self.vectors = np.where(lengths[:, None] > 1e-12, residual / lengths[:, None], 0.0)
        self.blank = lengths < 1e-12
        self.ids = [row[0] for row in rows]
        self.times = [row[3] for row in rows]
        self.sources = [row[4] for row in rows]
        self.texts = [item.get("text") or "" for item in grounding]
        anchors: list[list[tuple[str, str]]] = []
        for item in grounding:
            found = item.get("anchors") or {}
            anchors.append([(kind, value) for kind in STRONG_ANCHORS for value in found.get(kind) or []])
        row_of = {observation_id: number for number, observation_id in enumerate(self.ids)}
        lifecycle = {row[0]: json.loads(row[1]).get("lifecycle")
                     for row in connection.execute("SELECT event_id, runtime_json FROM on_events")}
        members: dict[str, list[int]] = {}
        for event_id, observation_id in connection.execute("SELECT event_id, observation_id FROM event_observations"):
            # 被拆分或合并掉的旧事件不再返回，它的记录已经归到新事件里。
            if lifecycle.get(event_id) != "superseded" and observation_id in row_of:
                members.setdefault(event_id, []).append(row_of[observation_id])
        self.events: dict[str, dict[str, Any]] = {}
        for event_id, start, end, entities, anchors_json in connection.execute(
                "SELECT event_id, start_time, end_time, json_extract(event_json,'$.entities'),"
                " json_extract(event_json,'$.anchors') FROM events"):
            if event_id not in members:
                continue
            self.events[event_id] = {
                "start_time": start, "end_time": end,
                "members": members[event_id],
                "entities": json.loads(entities) if entities else [],
                "anchors": json.loads(anchors_json) if anchors_json else {},
                # 事件自己的标识加上它的记录带出的标识，都用来认问题里的订单号。
                "identifiers": _identifiers(json.loads(anchors_json) if anchors_json else {},
                                            [anchors[number] for number in members[event_id]]),
            }
        self.order = list(self.events)
        # 完整构建过的库里还有模型写出的标题摘要和事实，各有自己的向量，和记录向量是同一个中心。
        self.titles: dict[str, tuple[str, str]] = {}
        self.own = np.zeros((0, mean.size))
        # self.own 里的每个向量属于第几个事件，下标按 self.order。
        self.own_of = np.zeros(0, dtype=int)
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "sage_embeddings" in tables:
            facts: dict[str, str] = {}
            if "sage_facts" in tables:
                facts = {fact_id: event_id for fact_id, event_id in connection.execute(
                    "SELECT json_extract(record_json,'$.fact_id'), json_extract(record_json,'$.event_id') FROM sage_facts")}
            place = {event_id: number for number, event_id in enumerate(self.order)}
            rows: list[np.ndarray] = []
            places: list[int] = []
            for node_id, kind, vector in connection.execute(
                    "SELECT node_id, json_extract(record_json,'$.kind'), json_extract(record_json,'$.embedding')"
                    " FROM sage_embeddings WHERE json_extract(record_json,'$.kind') IN ('event', 'fact')"):
                event_id = node_id if kind == "event" else facts.get(node_id)
                if event_id not in place:
                    continue
                value = np.asarray(json.loads(vector), dtype=float)
                if value.shape != mean.shape:
                    raise ValueError("标题摘要的向量维度与归并时记下的不一致，这个库建坏了")
                rows.append(value)
                places.append(place[event_id])
            if rows:
                self.own = np.asarray(rows)
                self.own_of = np.asarray(places, dtype=int)
        if "sage_events" in tables:
            for event_id, title, summary in connection.execute(
                    "SELECT event_id, json_extract(record_json,'$.title'), json_extract(record_json,'$.summary')"
                    " FROM sage_events"):
                if event_id in self.events:
                    self.titles[event_id] = (title or "", summary or "")

    def terms(self, event_id: str) -> set[str]:
        text = " ".join(self.texts[number] for number in self.events[event_id]["members"])
        return _terms(text)


def _identifiers(event_anchors: dict[str, Any], record_anchors: list[list[tuple[str, str]]]) -> list[str]:
    values = [str(value) for kind in STRONG_ANCHORS for value in event_anchors.get(kind) or []]
    for anchors in record_anchors:
        values.extend(value for _, value in anchors)
    return sorted(set(values))


def _terms(text: str) -> set[str]:
    """中文按相邻两个字切开，英文和数字按词。与 LinKeeMem 关键词召回的切法一致。"""
    folded = text.casefold()
    found: set[str] = set()
    for word in _WORD.findall(folded):
        if len(word) == 1:
            continue
        if re.fullmatch(r"[\u3400-\u9fff]+", word):
            found.update(word[index:index + 2] for index in range(len(word) - 1))
        else:
            found.add(word)
    return found


# 每个库的索引按库文件缓存，库没有变化时不用每次查询都重读全部向量。
# memory_recall 自动带事件时会把一个 profile 里的库都排一遍，所以多留几个。
# 每个索引都带着那个库全部记录的向量，所以也不无限留。
MAX_CACHED_INDEXES = 16
_indexes: dict[str, tuple[tuple, EventIndex]] = {}


def _index_for(memory: Any) -> EventIndex:
    connection = memory.connection
    path = str(getattr(memory, "path", "")) or str(id(memory))
    revision = (
        connection.execute("PRAGMA data_version").fetchone()[0],
        connection.execute("SELECT COUNT(*), MAX(rowid) FROM observations").fetchone(),
        connection.execute("SELECT COUNT(*), MAX(rowid) FROM events").fetchone(),
        connection.execute("SELECT COUNT(*) FROM event_observations").fetchone()[0],
    )
    cached = _indexes.pop(path, None)
    if cached is not None and cached[0] == revision:
        _indexes[path] = cached  # back to the front of the line
        return cached[1]
    index = EventIndex(memory)
    _indexes[path] = (revision, index)
    while len(_indexes) > MAX_CACHED_INDEXES:
        _indexes.pop(next(iter(_indexes)))
    return index


def forget(path: Path | str | None = None) -> None:
    """丢掉缓存的索引。库被构建过之后要调用，构建失败也算：事件的归属可能已经改了，条数却没变。"""
    if path is None:
        _indexes.clear()
    else:
        _indexes.pop(str(path), None)


def embed(encoder: Any, query: str) -> np.ndarray:
    """问题的向量，还没有减中心。"""
    raw = encoder.encode([query])
    if len(raw) != 1:
        raise ValueError("嵌入模型返回的向量数不对")
    return np.asarray(raw[0], dtype=float)


def rank_library(index: EventIndex, encoder: Any, query: str, *, raw: Any = None) -> list[tuple[str, float, bool]]:
    """库里每个事件的 (event_id, score, 单号是否被问题点到)，从高到低。

    事件的得分取三者里最高的：它最相关的那条记录、模型给它写的标题摘要、它里面的事实。
    raw 是已经算好的问题向量，几个库一起查时只算一次。
    """
    vector = np.asarray(raw, dtype=float) if raw is not None else embed(encoder, query)
    if vector.shape != index.mean.shape:
        raise ValueError("嵌入模型返回的向量维度与建库时不同")
    query_vector = unit(vector - index.mean)
    with np.errstate(invalid="ignore", divide="ignore"):
        empty = np.linalg.norm(query_vector) <= 1e-12
        scores = np.zeros(len(index.ids)) if empty else index.vectors @ query_vector
    scores[index.blank] = -1.0
    own = np.full(len(index.order), -1.0)
    if len(index.own) and not empty:
        np.maximum.at(own, index.own_of, index.own @ query_vector)
    folded = query.casefold()
    ranked = []
    for number, event_id in enumerate(index.order):
        event = index.events[event_id]
        score = max(float(scores[event["members"]].max()), float(own[number]))
        named = _names_identifier(folded, event["identifiers"])
        if named:
            score = 1.0
        ranked.append((event_id, score, named))
    # 单号被问题点到的事件排在这些的最前面；分数相同的，时间早的在前。
    return sorted(ranked, key=lambda item: (not item[2], -item[1], index.events[item[0]]["start_time"]))


def rank(index: EventIndex, encoder: Any, query: str, *, lexical: float | None = None) -> list[tuple[str, float]]:
    """库里的每个事件和它的得分，从高到低。事件得分是它最相关的那条记录的相似度。

    lexical 是打分时问题里的字面成分占的比重，其余是向量相似度；不传用 LEXICAL_WEIGHT。
    """
    weight = LEXICAL_WEIGHT if lexical is None else max(0.0, min(1.0, lexical))
    folded = query.casefold()
    terms = _terms(folded) if weight > 0 else set()
    ranked = []
    for event_id, base, named in rank_library(index, encoder, query):
        score = base
        if terms:
            coverage = len(terms & index.terms(event_id)) / len(terms)
            score = (1 - weight) * base + weight * coverage
        ranked.append((event_id, score, named))
    # 掺了字面成分之后顺序可能变，所以这里再排一次。
    return [(event_id, score) for event_id, score, _ in
            sorted(ranked, key=lambda item: (not item[2], -item[1], index.events[item[0]]["start_time"]))]


def _names_identifier(query: str, identifiers: list[str]) -> bool:
    """问题里写出了这个事件的订单号、运单号：要整个对上，“JD7701”不算出现在“JD77010”里。"""
    return any(len(value) >= MIN_IDENTIFIER
               and re.search(rf"(?<![0-9a-z]){re.escape(value.casefold())}(?![0-9a-z])", query)
               for value in identifiers)


def search(memory: Any, encoder: Any, query: str, *, top_k: int, as_text: bool,
           lexical: float | None = None) -> dict[str, Any]:
    """在一个只归并的库里按意思找事件。返回的形状与引擎自带的检索相同，只是没有标题和摘要。"""
    index = _index_for(memory)
    ranked = rank(index, encoder, query, lexical=lexical)[:top_k]
    events = []
    for event_id, score in ranked:
        event = index.events[event_id]
        records = [{"observation_id": index.ids[number], "timestamp": index.times[number],
                    "source": index.sources[number] or "", "text": index.texts[number][:MAX_RECORD_CHARS]}
                   for number in event["members"]]
        events.append({"event_id": event_id, "score": round(score, 4), "title": None, "summary": None,
                      "time_span": [event["start_time"], event["end_time"]], "entities": event["entities"],
                      "anchors": event["anchors"], "records": records})
    result: dict[str, Any] = {"query": query, "mode": "grouped", "note": NOTE, "events": events,
                              "long_memories": [], "scores": {event["event_id"]: event["score"] for event in events}}
    if as_text:
        result["context"] = format_records(result)
    return result


def describe(index: EventIndex, event_id: str, score: float) -> dict[str, Any]:
    """自动带给 memory_recall 的一个事件：时间、标题摘要（有则带）和里面有字的记录。"""
    event = index.events[event_id]
    title, summary = index.titles.get(event_id, ("", ""))
    shown = [number for number in event["members"] if index.texts[number].strip()][:MAX_EVENT_RECORDS]
    return {"event_id": event_id, "score": round(score, 4),
            "time_span": [event["start_time"], event["end_time"]],
            "title": title or None, "summary": summary or None,
            "records": [{"timestamp": index.times[number], "source": index.sources[number] or "",
                         "text": index.texts[number][:MAX_RECORD_CHARS]} for number in shown]}


def format_events(events: list[dict[str, Any]]) -> str:
    """把带给 memory_recall 的事件渲染成可以直接放进上下文的文本。"""
    lines = ["[事件库] 下面是从事件库里找到的事件，按相关程度排列"]
    libraries = {event.get("library") for event in events if event.get("library")}
    for event in events:
        start, end = event["time_span"]
        title = f"  {event['title']}" if event["title"] else ""
        where = f"  库 {event['library']}" if len(libraries) > 1 and event.get("library") else ""
        lines.append(f"[事件] {start} ~ {end}{title}{where}")
        if event["summary"]:
            lines.append(f"    {event['summary']}")
        for record in event["records"]:
            lines.append(f"    {record['source']} {record['timestamp']} {' '.join(record['text'].split())}")
    return "\n".join(lines)


def format_records(result: dict[str, Any]) -> str:
    """把检索结果渲染成可以直接放进上下文的文本。"""
    lines = [f"[说明] {NOTE}"]
    for event in result.get("events") or []:
        start, end = event["time_span"]
        lines.append(f"[事件] {start} ~ {end}（{len(event['records'])} 条记录）")
        for record in event["records"]:
            text = " ".join(record["text"].split())
            lines.append(f"    {record['source']} {record['timestamp']} {text}")
    return "\n".join(lines)
