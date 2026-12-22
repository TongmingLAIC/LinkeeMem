"""记录的写前校验和片段落库。调用方提供已核定的归属、词表及保留期。"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from . import anchors
from .redact import clean_data, redact
from .search_text import index_terms, matches

# 必填、至少包含一个、拼接顺序。
_FIELDS = {
    "screen": (("app",), ("title", "text", "ocr"), ("app", "title", "text", "ocr")),
    "gallery": ((), ("caption", "ocr", "location"), ("caption", "ocr", "location")),
    "sms": (("sender", "text"), (), ("sender", "text")),
    "push": (("app",), ("title", "text"), ("app", "title", "text")),
    "calendar": (("title", "start"), (), ("title", "start", "end", "location", "participants")),
    "clipboard": (("text",), (), ("text",)),
    "position": ((), ("place", "address"), ("place", "address")),
    "chat": (("app", "text"), (), ("app", "peer", "text")),
    "recording": (("transcript",), (), ("transcript",)),
    "note": ((), ("title", "text"), ("title", "text")),
    "conversation": (("role", "content"), (), ("content",)),
    "trajectory": (("role", "content"), (), ("content",)),
    "doc": (("text",), (), ("text",)),
    "db_row": (("text",), (), ("text",)),
}
_DEFAULT_DAYS = {"conversation": 90, "trajectory": 30, "system": 180}


def seconds(raw: Any) -> float:
    if isinstance(raw, str):
        try:
            value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    if not isinstance(raw, bool):
        try:
            value = float(raw)
            if math.isfinite(value):
                seconds = value / 1000
                datetime.fromtimestamp(seconds, timezone.utc)
                return seconds
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    raise ValueError("请提供 ISO 时间或毫秒时间戳")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _field(data: dict, key: str) -> str:
    value = data.get(key)
    if key in {"participants", "items"} and isinstance(value, list):
        return " ".join(x.strip() for x in value if isinstance(x, str))
    if key in {"start", "end"} and type(value) in {float, int}:
        return str(value)
    return value.strip() if isinstance(value, str) else ""


def parse_record(raw: Any, checkpoint: bool, words: tuple, *, segment: bool = False) -> tuple[dict, list[str]]:
    """共享旧记录的校验和正文拼接。旧接口继续沿用 rec_ 编号及原有脱敏规则。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("data"), dict):
        raise ValueError("请提供记录对象及 data 对象")
    kind = raw.get("type")
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("请提供 type")
    notes = []
    if kind not in _FIELDS and kind != "custom":
        kind = "custom"
        notes.append("未知 type 已按 custom 写入")
    at = seconds(raw.get("timestamp"))
    data, count = clean_data(raw["data"], position=kind == "position", structured=segment)
    data.pop("_redacted", None)
    if kind == "custom":
        required, one, order = (), (), tuple(k for k, v in data.items() if isinstance(v, str))
    elif checkpoint and kind == "conversation" and data.get("checkpoint") is True:
        required, one, order = ("note",), (), ("note", "items")
    else:
        if data.get("checkpoint") is True:
            raise ValueError("交接点请使用 session_checkpoint")
        required, one, order = _FIELDS[kind]
    for key in required:
        if not _field(data, key):
            raise ValueError(f"请补充 data.{key}")
    if one and not any(_field(data, key) for key in one):
        raise ValueError("请至少提供一项：" + "、".join(one))
    text = " ".join(v for key in order if (v := _field(data, key)))
    if kind == "sms":
        text = _field(data, "sender") + "：" + _field(data, "text")
    elif kind == "chat" and _field(data, "peer"):
        text = _field(data, "app") + " " + _field(data, "peer") + "：" + _field(data, "text")
    if not text:
        raise ValueError("请提供非空字符串字段")
    text, extra = redact(text)
    given, n = clean_data(raw.get("anchors"), structured=segment)
    count += extra + n
    if count:
        data["_redacted"] = count
    if len(text) > 6000:
        text = text[:6000]
        notes.append("检索正文已截至 6000 字")
    external = raw.get("id")
    if external is not None and not isinstance(external, str):
        raise ValueError("id 需要字符串")
    extracted = [a for a in anchors.extract(text, given) if "<" not in a["value"]]
    return {
        "id": ("seg_" if segment else "rec_") + uuid.uuid4().hex, "external_id": (external or "").strip() or None,
        "source_type": kind, "occurred_at": at, "text": text, "data": data,
        "anchors": extracted, "content_key": hashlib.sha256((kind + text).encode()).hexdigest(),
        "terms": index_terms(text, words),
    }, notes


def _segment(raw: Any, index: int, now: datetime, retention: dict, words: tuple) -> tuple[dict, list[str]]:
    record, notes = parse_record(raw, False, words, segment=True)
    kind, data = record["source_type"], record["data"]
    at = datetime.fromtimestamp(record["occurred_at"], timezone.utc).isoformat()
    policy = kind if kind in {"conversation", "trajectory"} else "system"
    days = None if kind in {"doc", "db_row"} else retention.get(f"retention.{policy}_days")
    if kind not in {"doc", "db_row"} and (type(days) is not int or days < 0):
        days = _DEFAULT_DAYS[policy]

    external = record["external_id"] or ""
    if external and (n := redact(external)[1]):
        # 不能把不同的敏感编号都改成同一个占位符，否则重试会命中无关的片段。
        external = "masked:" + hashlib.sha256(external.encode()).hexdigest()
        data["_redacted"] = data.get("_redacted", 0) + n

    locator = {"index": index}
    if kind == "doc":
        locator["source"] = _field(data, "source") or _field(data, "title")
        if type(data.get("ordinal")) is int:
            locator["chunk"] = data["ordinal"]
    elif kind == "db_row":
        locator["table"] = _field(data, "table")
        if data.get("row") is not None:
            locator["row"] = data["row"]
    if kind in {"conversation", "trajectory"}:
        locator["role"] = _field(data, "role")
        if speaker := _field(data, "speaker"):
            locator["speaker"] = speaker
        if type(data.get("turn")) is int:
            locator["turn"] = data["turn"]
    identifiers = record["anchors"]
    identifiers.append({"kind": "time", "value": at, "method": "timestamp", "quality": 1.0})
    found = matches(record["text"], words)
    for match in found:
        identifiers.append({"kind": "term", "value": match["term"], "method": "vocabulary", "quality": 1.0})
    return {
        "id": record["id"], "kind": kind, "text": record["text"], "external_id": external,
        "seq": index, "locator": _json(locator), "occurred_at": at, "created_at": now.isoformat(),
        "content_key": record["content_key"], "terms": record["terms"],
        "expires_at": (now + timedelta(days=days)).isoformat() if days else "",
        "meta": _json({"data": data, "anchors": identifiers}),
        # 本库词表里的实体编号。调用方自备词表时没有编号，只留锚点。
        "entities": list(dict.fromkeys(row["id"] for row in found if row.get("id"))),
    }, notes


def prepare(rows: list, *, person: str, layer: str = "member", project: str = "", agent: str = "",
            device: dict | None = None, session_key: str = "", raw_turn: bool = False,
            retention: dict | None = None, words: tuple = ()) -> tuple[list[dict], list[dict], list[str]]:
    """预分配片段编号，按原下标报告拒绝原因。原话的幂等判断留在写事务内。"""
    if not isinstance(rows, list):
        raise ValueError("请用 records 数组提交记录")
    if not isinstance(person, str) or not person.strip() or layer not in ("member", "team"):
        raise ValueError("请提供记录所有者及有效的 layer")
    if device is not None and not isinstance(device, dict):
        raise ValueError("device 需要对象")
    device = device or {}
    owner = dict(person=person, layer=layer, project=project, session_key=session_key, agent=agent,
                 device_id=device.get("id") or "", device_type=device.get("type") or "")
    if not all(isinstance(value, str) for value in owner.values()):
        raise ValueError("请使用字符串填写记录归属、会话和设备信息")
    prepared, rejected = [], []
    # 不允许术语别名把已脱敏的内容重新带入关键词索引。
    words = tuple(word for word in words if not redact(word["term"])[1])
    notes = ["超过上限，只处理前 500 条"] if len(rows) > 500 else []
    now = datetime.now(timezone.utc)
    for index, raw in enumerate(rows[:500]):
        try:
            row, warnings = _segment(raw, index, now, retention or {}, words)
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            rejected.append({"index": index, "reason": str(exc)})
        else:
            prepared.append({**owner, **row})
            notes.extend(warnings)
    return prepared, rejected, list(dict.fromkeys(notes))


def _existing(db: sqlite3.Connection, row: dict, raw_turn: bool) -> str | None:
    # 同文同时间的两种对话角色也需要保留。会话原话重放不依赖本次分配的时间和外部编号。
    if raw_turn and row["kind"] == "conversation":
        identity = "g.content_key=:content_key"
    elif row["external_id"]:
        identity = "g.external_id<>'' AND g.external_id=:external_id"
    else:
        identity = "g.external_id='' AND g.content_key=:content_key AND g.occurred_at=:occurred_at"
    if row["kind"] in {"conversation", "trajectory"}:
        identity += " AND json_extract(nullif(g.locator,''),'$.role')=json_extract(:locator,'$.role')"
    found = db.execute("""
        SELECT g.id FROM segments g JOIN sources s ON s.id=g.source_id
        WHERE g.kind=:kind AND s.person=:person AND s.layer=:layer AND s.project=:project
          AND s.session_key=:session_key AND """ + identity
        + " ORDER BY g.rowid LIMIT 1", row).fetchone()
    return found[0] if found else None


def insert(db: sqlite3.Connection, prepared: list[dict], *, raw_turn: bool = False) -> list[str]:
    """只使用调用方事务。每批按类型分来源，整组重复时不建空来源。"""
    if not prepared:
        return []
    if not db.in_transaction:
        raise ValueError("请在核心写事务内写入片段")
    ids = []
    sources = {}
    hashes = {}
    for row in prepared:
        existing = _existing(db, row, raw_turn)
        if existing:
            ids.append(existing)
            continue
        group = tuple(row[k] for k in ("kind", "person", "layer", "project", "session_key",
                                      "agent", "device_id", "device_type"))
        if group not in sources:
            source = sources[group] = "src_" + uuid.uuid4().hex
            hashes[source] = hashlib.sha256()
            db.execute("""
                INSERT INTO sources(id,kind,person,layer,project,session_key,agent,device_id,device_type,
                                    occurred_at,created_at)
                VALUES (:source_id,:kind,:person,:layer,:project,:session_key,:agent,:device_id,:device_type,
                        :occurred_at,:created_at)""", {**row, "source_id": source})
        source = sources[group]
        db.execute("""
            INSERT INTO segments(id,source_id,seq,kind,text,locator,occurred_at,created_at,content_key,
                                 terms,expires_at,meta,external_id)
            VALUES (:id,:source_id,:seq,:kind,:text,:locator,:occurred_at,:created_at,:content_key,
                    :terms,:expires_at,:meta,:external_id)""", {**row, "source_id": source})
        hashes[source].update(row["content_key"].encode())
        if row.get("entities"):
            db.executemany(
                "INSERT OR IGNORE INTO mentions(entity_id,segment_id,method) VALUES (?,?,'vocabulary')",
                [(entity, row["id"]) for entity in row["entities"]],
            )
        ids.append(row["id"])
    db.executemany("UPDATE sources SET content_hash=? WHERE id=?",
                   [(digest.hexdigest(), source) for source, digest in hashes.items()])
    return ids
