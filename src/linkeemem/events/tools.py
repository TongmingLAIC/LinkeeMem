"""事件记忆的工具定义。与 server.py 的 TOOLS 同一格式；默认不出现在工具列表里。"""
from __future__ import annotations

from typing import Any

_OBJECT = {"type": "object", "additionalProperties": False}
_PROFILE = {
    "type": "string",
    "description": "同其他工具的 profile：不传用服务启动时的库。启用 JWT 后由令牌里的团队决定。",
}
_LIBRARY = {
    "type": "string",
    "description": "事件库的名字，只能含字母、数字、点、下划线和减号，不传用 default。一个库只能构建一次，新数据请换一个库名。",
}
# event_read 一次最多返回的事件数；server.py 把超出范围的值收到这个数。
MAX_READ = 500

EVENT_TOOLS: dict[str, dict[str, Any]] = {
    "event_add": {
        "name": "event_add",
        "description": (
            "把一批带时间的记录写进事件库，之后用 event_build 整理成事件、事实和长期记忆。records 和 jsonl_path 二选一。"
            "每条记录是 {type, timestamp, data}：type 为 screen、gallery、sms、push、calendar、clipboard、position、chat、"
            "recording、note 之一；timestamp 是事情发生的时间，Unix 毫秒或 ISO 8601；from_app、anchors（订单号等）、"
            "entities 都放在 data 里。chat 记录一轮一条，data 里是 query、answer、session_id、from_app。"
            "一批里有一条不合法，整批都不写入，返回里会指出是哪一条。一个库开始构建后不能再写入。"
        ),
        "inputSchema": {
            **_OBJECT,
            "properties": {
                "library": _LIBRARY,
                "records": {"type": "array", "items": {"type": "object"}},
                "jsonl_path": {
                    "type": "string",
                    "description": "服务器上的绝对路径，UTF-8 的 JSONL 文件，每行一条记录。文件要放在事件库目录下，"
                                   "或在 LINKEE_EVENT_PATH_EXTRA 列出的目录里。",
                },
                "user": {"type": "string", "description": "可选。这些记录属于谁。一个库里只能有一个人，混着写要到构建时才报错。"},
            },
        },
    },
    "event_build": {
        "name": "event_build",
        "description": (
            "构建事件库，调用后立即返回，用 event_status 查看进度。有两种方式，之后都能用 event_search 按意思检索。"
            "group：只把记录按订单号、运单号和时间归并成事件，不调用模型，几秒完成；检索返回事件里的原始记录，"
            "用 event_read 可以按订单号或时间段查看经过。"
            "full：归并之后再调用模型写出标题、摘要、事实和长期记忆，需要配置模型，每条记录约 3 次模型请求；检索结果带这些内容。"
            "mode 不传时，配置了模型用 full，没配用 group。只归并过的库以后可以再用 full 接着构建，已经归并的部分不会重来。"
            "构建期间这个事件库的其他操作要等它结束；模型服务出故障时构建会暂停，修好后再调用一次会从断点续建。"
        ),
        "inputSchema": {
            **_OBJECT,
            "properties": {
                "library": _LIBRARY,
                "mode": {
                    "type": "string",
                    "enum": ["group", "full"],
                    "description": "group 只归并、不调用模型；full 归并后用模型写出标题和摘要。两种都能按意思检索，full 多出标题、摘要和长期记忆。不传时配置了模型用 full，没配用 group。",
                },
            },
        },
    },
    "event_status": {
        "name": "event_status",
        "description": (
            "查看事件记忆的配置和状态：嵌入模型、模型是否配置、同时向模型发几条请求、各个事件库的记录数和构建状态、"
            "最近一次构建的进度或失败原因。构建进行中也能调用，这时只列库名，不带详情。"
        ),
        "inputSchema": {**_OBJECT, "properties": {"library": _LIBRARY}},
    },
    "event_search": {
        "name": "event_search",
        "description": (
            "在事件库里按意思检索，返回事件、事件里的事实和长期记忆，并附一段可以直接放进上下文的 context。"
            "归并之后就能用，不调用模型；完整构建过的库带标题、摘要和事实，只归并过的库返回事件里的原始记录。"
            "适合问一段经历的先后经过、一件事的来龙去脉、"
            "某个订单或行程的进展，例如“查完票之后我做了什么”“那个快递是怎么走的”。单个事实仍然用 memory_recall。"
            "问题里带订单号、运单号时，对应的事件会排在最前面。"
        ),
        "inputSchema": {
            **_OBJECT,
            "properties": {
                "library": _LIBRARY,
                "query": {"type": "string"},
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "最多返回几个事件，1 到 100 之间的整数，默认 20。超出范围的会收到范围内，不是数字时用默认值。",
                },
                "as_text": {"type": "boolean", "description": "是否附带 context 文本，默认 true。"},
            },
            "required": ["query"],
        },
    },
    "event_read": {
        "name": "event_read",
        "description": (
            "按条件浏览事件库，不调用模型：按事件 id、时间段、实体或订单号（anchor 要完全相同），"
            "适合顺着订单号或某一天查看经过。只归并、还没写摘要的库会自动附上原始记录。"
            "多个条件同时给时取交集。"
        ),
        "inputSchema": {
            **_OBJECT,
            "properties": {
                "library": _LIBRARY,
                "event_id": {"type": "string"},
                "start": {"type": "string", "description": "只看这个时间及之后开始的事件，ISO 8601。"},
                "end": {"type": "string", "description": "只看这个时间及之前开始的事件，ISO 8601；只写日期时包含全天。"},
                "entity": {"type": "string"},
                "anchor": {"type": "string", "description": "订单号、运单号等，要完全相同。"},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_READ,
                    "description": "最多返回几个事件，1 到 500 之间的整数，默认 20。超出范围的会收到范围内，不是数字时用默认值。",
                },
                "include_observations": {"type": "boolean"},
                "include_raw": {"type": "boolean", "description": "是否附上当初写入的原始记录。"},
                "include_long_memories": {"type": "boolean"},
            },
        },
    },
}

for _tool in EVENT_TOOLS.values():
    _tool["inputSchema"]["properties"]["profile"] = _PROFILE


def event_tools() -> list[dict[str, Any]]:
    return list(EVENT_TOOLS.values())


__all__ = ["MAX_READ", "EVENT_TOOLS", "event_tools"]
