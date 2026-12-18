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
    answer: dict[str, Any] = {"workspace": profile, "ignored": [k for k in updates if k not in {QUOTA, "terms.protect", "recall.project_default"}]}
    if QUOTA in updates:
        value = updates[QUOTA]
        if type(value) not in (float, int) or isinstance(value, float) and not math.isfinite(value):
            value = DEFAULT_QUOTA
            answer["note"] = f"{QUOTA} 需要 0 到 1 之间的数字，已使用默认值 {DEFAULT_QUOTA}"
        elif not 0 <= value <= 1:
            value = max(0, min(1, value))
            answer["note"] = f"{QUOTA} 超出范围，已调整为 {value}"
        scoped = _key(profile, QUOTA)
        with closing(EvolutionStore(load_settings().data_dir)) as store:
            store.update_dream_timing({scoped: json.dumps(value)})
    for key, choices in (("terms.protect", (True, False)), ("recall.project_default", ("current", "all"))):
        if key in updates:
            value = updates[key]
            if type(value) is not type(choices[0]) or value not in choices:
                answer["ignored"].append(key)
                continue
            with closing(EvolutionStore(load_settings().data_dir)) as store:
                store.update_dream_timing({_key(profile, key): json.dumps(value)})
    saved = library_setting(profile, QUOTA, None)
    answer["settings"] = {QUOTA: DEFAULT_QUOTA if saved is None else saved}
    answer["configured"] = [QUOTA] if saved is not None else []
    for key, fallback in (("terms.protect", True), ("recall.project_default", "current")):
        value = library_setting(profile, key, None)
        answer["settings"][key] = fallback if value is None else value
        if value is not None:
            answer["configured"].append(key)
    return answer
