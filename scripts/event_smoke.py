"""事件记忆的 MCP 冒烟：起真实的 stdio 服务，把 写入 → 只归并 → 检索 → 浏览 走一遍。

    python scripts/event_smoke.py

用的是项目 .env 里的嵌入配置。只做归并，不调用模型服务。数据写在一个临时目录里，用完就删，
不碰项目自己的记忆库。最后再起一个关着开关的服务，确认工具列表里没有 event_*。
任何一步不对就报错退出。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import anyio
from mcp import Client, Implementation, StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "scripts" / "event_sample.jsonl"
EVENTS = ("event_add", "event_build", "event_status", "event_search", "event_read")
# 样例数据里带着的两个标识：顺丰那一单的运单号，去上海的车票订单号。
TRACKING = "SF1234567890"
ORDER = "E2026050301"


def server(switch: str) -> tuple[StdioServerParameters, Path]:
    base = Path(tempfile.mkdtemp(prefix="linkeemem-event-smoke-"))
    # 开关由这里给：.env 里设没设都不影响，已有的环境变量优先于 .env。
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "LINKEE_PROFILE": "smoke",
           "LINKEE_DATA_ROOT": str(base / "memory"), "SKILL_EVOLUTION_DATA_DIR": str(base / "evolution"),
           "LINKEE_EVENT_TOOLS": switch}
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "scripts/run_mcp.py")],
                                   cwd=str(ROOT), env=env)
    return params, base


async def call(client: Client, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(name, arguments)
    if result.is_error:
        raise SystemExit(f"冒烟没通过：{name} 返回了错误：{result.content}")
    return result.structured_content


def check(condition: bool, what: str) -> None:
    if not condition:
        raise SystemExit(f"冒烟没通过：{what}")
    print(f"  通过  {what}")


async def with_switch_on() -> None:
    params, base = server("1")
    try:
        with anyio.fail_after(180):
            async with Client(params, client_info=Implementation(name="event-smoke", version="1")) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                check(set(EVENTS) <= names, f"工具列表里有 {len(EVENTS)} 个 event 工具（一共 {len(names)} 个）")
                check("事件记忆" in (client.instructions or ""), "服务的说明里提到了事件记忆")
                status = await call(client, "event_status", {})
                check(status["embedding"]["configured"],
                      f"嵌入模型已配置（{status['embedding'].get('note') or status['embedding']['model']}）")
                records = [json.loads(line) for line in SAMPLE.read_text(encoding="utf-8").splitlines() if line.strip()]
                added = await call(client, "event_add", {"library": "smoke", "records": records})
                check(added["records"] == len(records), f"event_add 写入 {added['records']} 条记录")

                await call(client, "event_build", {"library": "smoke", "mode": "group"})
                deadline, job = time.time() + 120, None
                while time.time() < deadline:
                    job = (await call(client, "event_status", {"library": "smoke"}))["build"]
                    if job and job["state"] != "running":
                        break
                    await asyncio.sleep(0.2)
                check(job is not None and job["state"] == "done", "只归并的构建在后台完成")
                state = (await call(client, "event_status", {"library": "smoke"}))["libraries"][0]
                check(state["stage"] == "grouped" and state["searchable"], "这个库只归并过，可以检索")

                question = "顺丰那个快递的物流是怎么走的？"
                found = await call(client, "event_search", {"library": "smoke", "query": question, "top_k": 3})
                first = found["events"][0]
                check(found["mode"] == "grouped" and any(TRACKING in record["text"] for record in first["records"]),
                      "按意思检索，排在第一的事件里是顺丰的那条短信")
                by_id = await call(client, "event_search", {"library": "smoke", "query": f"{TRACKING} 到哪了", "top_k": 3})
                check(by_id["events"][0]["score"] == 1.0, "问题里写出运单号，对应的事件排第一")
                read = await call(client, "event_read", {"library": "smoke", "anchor": ORDER})
                check(read["total"] == 1 and read["events"][0]["raw_records"],
                      f"按订单号 {ORDER} 读到事件和它的原始记录")
                limited = await call(client, "event_search", {"library": "smoke", "query": "火车票", "top_k": 500})
                check(len(limited["events"]) <= 100 and "超过上限" in limited["note"], "top_k 超出上限时收到范围内并说明")

                # memory_recall decides by itself whether to look in the event library.
                await call(client, "memory_save", {"content": "我不吃香菜，点餐时注意"})
                routed = await call(client, "memory_recall", {"query": "点完外卖之后发生了什么"})
                check(routed["events"] and "另外查了事件库" in routed["note"],
                      "问一段经过的 memory_recall 带上了事件库的结果")
                plain = await call(client, "memory_recall", {"query": "关于吃香菜"})
                check(plain["results"] and "events" not in plain, "只查一个事实的 memory_recall 与原来一样")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def with_switch_off() -> None:
    params, base = server("0")
    try:
        with anyio.fail_after(120):
            async with Client(params, client_info=Implementation(name="event-smoke-off", version="1")) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                check(not names & set(EVENTS), f"开关关闭时没有 event 工具（一共 {len(names)} 个）")
                refused = await client.call_tool("event_status", {})
                check(refused.is_error, "开关关闭时调用 event_status 被拒绝")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    for step in (with_switch_on, with_switch_off):
        print(f"== {step.__name__} ==")
        asyncio.run(step())
    print("冒烟通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
