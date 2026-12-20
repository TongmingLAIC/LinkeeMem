"""Local-only query expansion for short lists of memory hits."""
from __future__ import annotations

import re
from collections.abc import Iterable

from linkeemem.engine.capabilities.memory.search_text import query_terms
from linkeemem.engine.core.protocols import MemoryItem

# Keep the second query short. In a long entry the line mentioning the
# question's subject is more useful than the first name in the entry.
_WORD = r"[A-ZÀ-ÖØ-Þ][a-zA-ZÀ-ÖØ-öø-ɏ0-9_’'-]*"
_NAME = re.compile(r"(?<![a-zA-Z0-9])" + _WORD +
                   r"(?:(?:\s+(?:of|the|and|von|de|van|da)){0,2}\s+" + _WORD + r"){0,5}")
_QUOTED = re.compile(r"""[「『“《"]([\w .'-]{2,40})[」』”》"]""")
_CJK = re.compile(
    r"(?:(?:负责人|对接人|导师|经理|联系人|创始人|代号|客户|供应商)(?:是|为|叫|[:：])?|由|交给|联系|名叫|位于|名为)"
    r"([一-鿿]{2,12}?)(?=负责|处理|跟进|对接|担任|[的在于，。；、\s]|$)"
)
_SUBJECT = re.compile(r"^(?:[0-9]+[.、]\s*)?([一-鿿]{2,4})(?=负责|创办|创立|担任|主管|是.{1,20}的(?:负责人|导师|经理))")
# Common names such as occupations and sports are often lower case.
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


def expansion_query(query: str, passages: Iterable[str]) -> str:
    """Choose up to three new mentions from the best matching sentences."""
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


def fuse_expanded(
    first: list[tuple[float, MemoryItem]], second: list[tuple[float, MemoryItem]],
) -> list[tuple[float, MemoryItem]]:
    """Weighted reciprocal rank fusion, normalized to the original 0..1 scale."""
    # k=60 would put even the best second-only result below 62 first-round
    # hits. These are short lists (default eight); use a small rank offset.
    offset = 2
    scores: dict[str, float] = {}
    items: dict[str, MemoryItem] = {}
    for weight, hits in ((1.0, first), (0.5, second)):
        for rank, (_, item) in enumerate(hits, 1):
            scores[item.id] = scores.get(item.id, 0.0) + weight / (offset + rank)
            items.setdefault(item.id, item)
    best = 1.5 / (offset + 1)
    result = []
    for key in sorted(scores, key=scores.__getitem__, reverse=True):
        score = round(scores[key] / best, 4)
        result.append((score, items[key].model_copy(update={"score": score})))
    return result
