"""memory_recall 要不要另外查事件库：只看问题本身和记忆条目查到多少条，不调用模型。

线索词是照 47 道评测题挑的（docs/事件记忆.md 4.10），取得偏宽。多查一次事件库只是多带一段
上下文，漏查会丢答案，所以宁可多查。真实使用里漏掉的，智能体仍然可以自己调 event_search。
"""
from __future__ import annotations

import re

from linkeemem.events.config import ALWAYS, AUTO, OFF

# 自动带上事件时最多带几个。评测里记忆条目取 10 条、事件取 5 条，答题不比两种各自多取时差。
MAX_EVENTS = 5

# 每组线索一个名字，会出现在返回的 note 里。
CUES = (
    ("先后经过", r"之后|之前|以前|以后|后来|接着|紧接着|然后|随后|最后|第一次|首次|上次|那次|那天|发生了什么"
                 r"|经过|过程|怎么走|来龙去脉|历程|进展|跟进|从.{0,12}到"),
    ("次数和汇总", r"几次|几趟|几家|几张|几件|几个|几款|哪些|哪几|分别|各是|一共|总共|有几"),
    ("习惯和流程", r"习惯|一般|通常|常常|总是|偏好|流程|怎么做|怎么个"),
    ("日程单据和进展", r"订单|快递|运单|物流|那一单|那单|到哪了|签收|派送|外卖|车票|火车票|航班|提醒|通知|安排|日程"),
)
_CUES = tuple((label, re.compile(pattern)) for label, pattern in CUES)
# 单号的样子：最多八个字母开头加至少四位数字，或者八位以上的纯数字。四位的年份不算。
_IDENTIFIER = re.compile(r"[A-Za-z]{1,8}-?\d{4,}[-0-9A-Za-z]*|(?<![0-9A-Za-z-])\d{8,}(?![0-9])")


def identifiers_in(query: str) -> list[str]:
    """问题里像单号的词：订单号、运单号、预订号。"""
    return sorted({match.group(0) for match in _IDENTIFIER.finditer(query)})


def decide(query: str, hits: int, mode: str = AUTO) -> tuple[bool, str, bool]:
    """要不要另外查事件库，原因是什么，以及是不是只在单号对上时才带事件。

    hits 是记忆条目查到几条。一条都没查到时也去事件库看看。
    """
    if mode == ALWAYS:
        return True, f"每次都查（LINKEE_EVENT_ROUTE={ALWAYS}）", False
    if mode == OFF:
        return False, "", False
    labels = [label for label, pattern in _CUES if pattern.search(query)]
    if labels:
        return True, f"问题像是在问{'、'.join(labels)}", False
    if identifiers_in(query):
        return True, "问题里带着单号", True
    if hits == 0:
        return True, "记忆条目里一条都没查到", False
    return False, "", False
