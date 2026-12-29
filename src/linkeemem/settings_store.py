"""库设置复用 dream_settings，每个键包含库名，和沉淀队列的时序配置分开。"""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from typing import Any

from linkeemem.auth import _profile_name
from linkeemem.evolution.config import load_settings
from linkeemem.evolution.store import EvolutionStore

QUOTA = "recall.layer_quota"
DEFAULT_QUOTA = 0.5
RETENTION = {"retention.conversation_days": 90, "retention.system_days": 180, "retention.trajectory_days": 30}
DEFAULTS = {
    QUOTA: DEFAULT_QUOTA, "terms.protect": True, "recall.project_default": "current", **RETENTION,
    "share.require_approval": False, "team.publish": "auto", "materials.review": False,
    "team.provisional_days": 30, "team.provisional_audience": "team", "team.flag_archive": 2,
    "conflict.check_on_write": True, "conflict.low": 0.6, "conflict.high": 0.92,
    "recall.include": ["memory"],
    "tidy.interval_hours": 6, "tidy.auto_member": True, "tidy.auto_fold": False,
    "tidy.model_judge": False, "departure.purge_days": 90,
    "graph.extract": False, "graph.extract.minConfidence": 0.6, "graph.extract.maxPerSegment": 5,
    "graph.relations": [],
}


def _key(profile: str, key: str) -> str:
    if not _profile_name(profile):
        raise ValueError("请提供有效的 workspace 库名")
    return f"library:{profile}:{key}"


def library_setting(profile: str, key: str, default: Any) -> Any:
    """只读打开，未启用设置的旧库无需建表或迁移。"""
    scoped = _key(profile, key)
    path = load_settings().data_dir / "evolution.sqlite"
    if not path.is_file():
        return default
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dream_settings'").fetchone():
            return default
        row = db.execute("SELECT value FROM dream_settings WHERE key=?", (scoped,)).fetchone()
    if not row:
        return default
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return default
    if key == QUOTA and (type(value) not in (float, int) or not 0 <= value <= 1):
        return default
    return value


def set_library_settings(profile: str, updates: dict[str, Any]) -> dict[str, Any]:
    """白名单外的键不入库。返回当前生效的值和已忽略的键。"""
    if not isinstance(updates, dict):
        raise ValueError("请用 settings 对象提交库设置")
    answer: dict[str, Any] = {"workspace": profile, "ignored": [k for k in updates if k not in DEFAULTS]}
    accepted = {}
    for key, value in updates.items():
        if key not in DEFAULTS:
            continue
        if key == QUOTA:
            if type(value) not in (int, float) or isinstance(value, float) and not math.isfinite(value):
                value = DEFAULT_QUOTA
                answer["note"] = f"{QUOTA} 需要 0 到 1 之间的数字，已使用默认值 {value}"
            elif not 0 <= value <= 1:
                value = max(0, min(1, value))
                answer["note"] = f"{QUOTA} 超出范围，已调整为 {value}"
            valid = True
        elif key == "recall.include":
            valid = isinstance(value, list) and value and all(
                v in ("memory", "records", "events", "evidence") for v in value)
            if valid:
                value = list(dict.fromkeys(value))
        elif key == "recall.project_default":
            valid = value in ("current", "all")
        elif key == "team.publish":
            valid = value in ("auto", "review", "off")
        elif key == "team.provisional_audience":
            valid = value in ("team", "group", "self")
        elif key == "team.provisional_days":
            valid = type(value) is int and 0 <= value <= 3650
        elif key == "team.flag_archive":
            valid = type(value) is int and 2 <= value <= 100
        elif key == "tidy.interval_hours":
            valid = type(value) is int and 1 <= value <= 168
        elif key in RETENTION or key == "departure.purge_days":
            valid = type(value) is int and value >= 0
        elif key in ("conflict.low", "conflict.high"):
            valid = type(value) in (float, int) and 0 <= value <= 1
        elif key == "graph.extract.minConfidence":
            valid = type(value) in (float, int) and 0 <= value <= 1
            if valid:
                value = float(value)
        elif key == "graph.extract.maxPerSegment":
            valid = type(value) is int and 1 <= value <= 20
        elif key == "graph.relations":
            valid = isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
            if valid:
                value = list(dict.fromkeys(v.strip() for v in value))[:50]
        else:
            valid = isinstance(value, bool)
        if valid:
            accepted[key] = value
        else:
            answer["ignored"].append(key)
    if accepted:
        with closing(EvolutionStore(load_settings().data_dir)) as store, store._locked(), store._db as db:
            # 一次事务读取并更新上下界，并发修改也不能写出空区间。
            db.execute("BEGIN IMMEDIATE")
            pair = {}
            for key in ("conflict.low", "conflict.high"):
                saved = db.execute("SELECT value FROM dream_settings WHERE key=?", (_key(profile, key),)).fetchone()
                pair[key] = accepted.get(key, json.loads(saved[0]) if saved else DEFAULTS[key])
            if pair["conflict.low"] >= pair["conflict.high"]:
                for key in pair:
                    if key in accepted:
                        accepted.pop(key)
                        answer["ignored"].append(key)
            db.executemany("INSERT OR REPLACE INTO dream_settings(key,value) VALUES (?,?)",
                           [(_key(profile, k), json.dumps(v)) for k, v in accepted.items()])
    answer.update(settings={}, configured=[])
    for key, fallback in DEFAULTS.items():
        value = library_setting(profile, key, None)
        answer["settings"][key] = fallback if value is None else value
        if value is not None:
            answer["configured"].append(key)
    return answer
