"""整理前核对事实。相似度负责找候选，字段、时点和动作决定能否合并。核心内置的规则，旧模块从这里再导出。"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

_DATE = re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?")
_NUMBER = re.compile(r"(?<![a-z0-9_-])(?:\d{4}-\d{2}-\d{2}|[-+]?\d+(?:\.\d+)?)", re.I)
_NEGATIVE = re.compile(r"不允许|不可以|不能|不得|禁止|不再|无需|不用|没有|并非|停止|取消|不|没|别|无|\b(?:not|never|no)\b", re.I)
_POSITIVE = re.compile(r"允许|可以|应当|必须|需要|能够|应该|要|能")
_IGNORE = re.compile(r"(?<![a-z0-9])\s+|\s+(?![a-z0-9])|(?<!\d)[,。!、;]+(?!\d)")
_FIELD = re.compile(r"([\u3400-\u9fff]{2,}|[A-Za-z_]+)[为是:=]*[$¥￥]?$")
_UNITS = re.compile(r"万元|美元|人民币|分钟|小时|千克|公斤|千米|公里|元|万|箱|人|件|个|次|天|日|月|年|秒|米|%|kg|mb|gb|ms", re.I)


def same_time(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """只有显式的事件时间才参与比较，写入时间不能据此区分事件。"""
    return (a.get("occurredAt") or None) == (b.get("occurredAt") or None)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return _DATE.sub(lambda m: "%04d-%02d-%02d" % tuple(map(int, m.groups())), text)


def _wording(text: str) -> str:
    """只消除有限的措辞差异，保留语序、方向、单位、标识符和数字。"""
    text = re.sub(r"(?<=[\u3400-\u9fff])的(?=[\u3400-\u9fff])", "", text)
    text = re.sub(r"(?<=[\u3400-\u9fff])时(?=,)|[哦啊呀]$", "", text.rstrip("。!"))
    text = re.sub(r"共(?=分[一二三四五六七八九十\d])", "", text)
    text = re.sub(r"(?<=[一二两三四五六七八九十\d])回(?=$|[。,])", "次", text)
    text = text.replace("这次", "本次").replace("实际收到", "实收")
    text = re.sub(r"(?<=继续)办理(?=$|[。,])", "处理", text)
    text = re.sub(r"(?<=拍照)存档", "留档", text)
    return _IGNORE.sub("", text)


def equivalent(a: str, b: str) -> bool:
    """近重复可能自动归档。宁可保留缺乏等价证据的记忆。"""
    a, b = _wording(_normalize(a)), _wording(_normalize(b))
    return bool(a and a == b)


def _polarity(a: str, b: str) -> bool:
    """否定必须针对同一行为，不能因另一段话里有一个“不”字就开单。"""
    left, right = _NEGATIVE.search(a), _NEGATIVE.search(b)
    if bool(left) == bool(right):
        return False
    negative, positive = (a, b) if left else (b, a)
    neg = _NEGATIVE.search(negative)
    assert neg
    stem = _wording(negative[:neg.start()] + negative[neg.end():])
    if stem and stem == _wording(positive):
        return True
    for pos in _POSITIVE.finditer(positive):
        if stem and stem == _wording(positive[:pos.start()] + positive[pos.end():]):
            return True
        # 同一个主体明确允许和禁止同一操作时，补充的限制条件留待复核。
        subject = _wording(positive[:pos.start()])
        action = positive[pos.end():pos.end() + 2]
        if (len(subject) >= 3 and subject == _wording(negative[:neg.start()])
                and pos[0] in {"允许", "可以"} and neg[0] in {"禁止", "不允许", "不得"}
                and len(action) == 2 and negative[neg.end():].startswith(action)
                and action not in {"向内", "向外", "使用", "通过"}):
            return True
    return False


def trigger(a: str, b: str) -> tuple[str, dict] | None:
    """比较同主体同字段的值，不能把订单、时间戳等标识差异当成金额变更。"""
    a, b = _normalize(a), _normalize(b)
    if _polarity(a, b):
        return "negation", {}
    aa, bb = list(_NUMBER.finditer(a)), list(_NUMBER.finditer(b))
    if len(aa) != len(bb):
        return None
    changes = [(x, y) for x, y in zip(aa, bb) if x[0] != y[0]]
    if len(changes) != 1:
        return None
    x, y = changes[0]
    first, second = a[:x.start()], b[:y.start()]
    if _wording(first) != _wording(second):
        return None
    field = _FIELD.search(first.rstrip()[-80:])
    if not field:
        return None
    name = field[1].rstrip("为是")
    if len(name) < 2 or name.endswith(("于", "编号", "订单", "单号", "工单", "条码", "车次", "查询了", "第")):
        return None
    end1, end2 = a[x.end():].strip(), b[y.end():].strip()
    unit1, unit2 = _UNITS.match(end1), _UNITS.match(end2)
    if (unit1[0] if unit1 else "") != (unit2[0] if unit2 else ""):
        return None
    if _wording(end1) != _wording(end2) and not (unit1 and unit2 and (unit1[0] == end1 or unit2[0] == end2)):
        return None
    if end1.startswith(("时", "日", "月", "年", "号", ":")):
        return None
    if "-" in x[0][1:] and not name.endswith(("日期", "时间", "期限", "截止", "开始", "结束", "日")):
        return None
    return "value", {name: [x[0], y[0]]}
