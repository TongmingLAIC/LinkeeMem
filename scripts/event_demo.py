"""事件记忆演示：把一份合成样例走完 写入 → 构建 → 检索，并与 LinKeeMem 原来的做法对比。

用的是项目 .env 里的嵌入配置；完整构建还会调用模型服务。默认在一个临时数据目录里
跑，不碰项目自己的记忆库；要写进项目的数据，加 --data-root project。

    python scripts/event_demo.py                    # 写入、完整构建、检索
    python scripts/event_demo.py --direct-baseline  # 另外把原始记录按现在的做法直接写进记忆，同一组问题两条路对比
    python scripts/event_demo.py --group            # 只归并、不调用模型，几秒完成；同样能按意思检索，只是返回原始记录
    python scripts/event_demo.py --resume --data-root <目录>   # 构建被限流或断网打断后，在同一个数据目录里接着构建
    python scripts/event_demo.py --skip-build --data-root <目录>   # 库已经构建过，只做查看
    python scripts/event_demo.py --request-log requests.jsonl   # 记下每次模型请求，排查模型兼容性时用

它直接调用服务，不经过工具，所以 LINKEE_EVENT_TOOLS 开不开都能跑。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "scripts" / "event_sample.jsonl"
sys.path.insert(0, str(ROOT / "src"))

QUESTIONS = (
    "我订了哪些火车票？",
    "我周三有什么安排？",
    "查完去上海的火车票之后，紧接着发生了什么？",
    "我有什么饮食上的忌口？",
    "顺丰那个快递的物流是怎么走的？",
)
# 只归并的库里没有标题和摘要，订单号和某一天这类问题用 event_read 直接查最准。
GROUPED_LOOKUPS = (
    ("订单 E2026050301（去上海的车票）", {"anchor": "E2026050301"}),
    ("订单 MT20260503001（第一单外卖）", {"anchor": "MT20260503001"}),
    ("运单 SF1234567890（顺丰）", {"anchor": "SF1234567890"}),
    ("5 月 3 日这一天开始的事件", {"start": "2026-05-03", "end": "2026-05-03", "limit": 500}),
)
BASELINE_PERSON = "直接写入"
_TEXT_KEYS = ("title", "content", "action_description", "typed_text", "image_description", "ocr")


def flatten(record: dict[str, Any]) -> str:
    """A record the way an agent saves things today: its text fields on one line."""
    data = record.get("data") or {}
    kind = record.get("type")
    if kind == "chat":
        parts = [f"用户：{data.get('query')}"] + ([f"助手：{data['answer']}"] if data.get("answer") else [])
    elif kind == "recording":
        parts = [f"{part['speaker']}：{part['text']}" if part.get("speaker") else part["text"]
                 for part in data.get("transcript") or []]
    elif kind == "position":
        parts = [data.get("location") or (f"连接 WiFi：{data['ssid']}" if data.get("ssid") else "")]
    else:
        parts = [str(data[key]) for key in _TEXT_KEYS if data.get(key)]
        if data.get("start_time"):
            parts.append(f"开始时间：{data['start_time']}")
    return " ".join(part for part in parts if part)[:4000]


def moment(value: str) -> str:
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%m-%d %H:%M")
    except (ValueError, TypeError):
        return str(value)


def vector_recall_on() -> str:
    if os.environ.get("LINKEE__EMBEDDING__API_BASE"):
        return "关键词+向量"
    if os.environ.get("LINKEE__EMBEDDING__PROVIDER") in {"local_onnx", "huggingface"}:
        return "关键词+向量"
    return "仅关键词"


def follow(service: Any, library: str) -> dict[str, Any]:
    """Print the build's progress until it ends; return its final record."""
    started = time.time()
    last = None
    while True:
        job = service.status()["build"]
        if job is None or job["state"] != "running":
            print(f"  {time.time() - started:5.1f}s 结束：{job['state']}")
            return job
        progress = job.get("progress") or {}
        stage = {"dred": "归并事件", "sage_boundary": "整理事件边界", "sage_event_tools": "写标题、摘要和事实"}.get(
            progress.get("stage"), progress.get("stage"))
        line = (stage, progress.get("phase") or progress.get("pass"), progress.get("processed"))
        if line != last:
            print(f"  {time.time() - started:5.1f}s {stage}"
                  + (f"（{line[1]}）" if line[1] is not None else "")
                  + (f" 已处理 {line[2]}" if line[2] is not None else ""))
            last = line
        time.sleep(0.5)


def stage_of(service: Any, library: str) -> dict[str, Any] | None:
    return next((state for state in service.status(library=library)["libraries"] if state["name"] == library), None)


def show_grouped(service: Any, library: str) -> None:
    """A grouped library holds events without summaries: read them by identifier and by day."""
    print("\n== 只归并的库：用 event_read 按订单号和时间段查看 ==")
    for label, arguments in GROUPED_LOOKUPS:
        found = service.read(library=library, **arguments)
        print(f"\n{label}：{found['total']} 个事件")
        for event in found["events"][:8]:
            when = moment(event["time_span"][0]) if event.get("time_span") else ""
            records = event.get("raw_records") or []
            for index, raw in enumerate(records):
                record = raw["record"]["data"]
                text = flatten({"type": raw["record"]["type"], "data": record})
                stamp = when if index == 0 else " " * 11
                print(f"    {stamp}  {record.get('from_app') or ''}  {text[:46].replace(chr(10), ' ')}")
            if not records:
                print(f"    {when}  （这个事件没有附原始记录）")
            if len(records) > 8:
                print(f"    ……共 {len(records)} 条记录")
        if found["total"] > 8:
            print(f"    ……共 {found['total']} 个事件")


def run(app: Any, args: argparse.Namespace) -> int:
    service = app.events
    status = service.status()
    embedding, llm = status["embedding"], status["llm"]
    print("== 配置 ==")
    print(f"事件库：{args.library}（profile：{status['profile']}）")
    if not embedding["configured"]:
        print(f"嵌入模型没有配置，事件记忆的构建和检索用不了：{embedding['note']}")
        return 2
    print(f"嵌入模型：{embedding['model']}（{embedding['provider']}，{embedding['dimension'] or '维度在加载后确定'} 维）")
    grouped = args.group
    if grouped:
        print("构建方式：只归并，不调用模型")
    elif not llm["configured"]:
        print("生成用的模型没有配置，按只归并处理；要写标题和摘要，在 .env 里填 LINKEE_LLM_BASE_URL、"
              "LINKEE_LLM_API_KEY、LINKEE_LLM_MODEL")
        grouped = True
    else:
        print(f"构建方式：完整构建。模型：{llm['model']}，同时最多发 {llm['concurrency']} 条请求")
        if llm.get("extraBody"):
            print(f"每次模型请求补上：{json.dumps(llm['extraBody'], ensure_ascii=False)}"
                  + ("（服务地址在 bigmodel.cn 下，自动关掉思考）" if llm.get("extraBodyAutomatic") else ""))
    if llm.get("note") or embedding.get("note"):
        print(f"说明：{'；'.join(part for part in (llm.get('note'), embedding.get('note')) if part)}")
    print(f"memory_recall 的召回方式：{vector_recall_on()}")

    if not args.skip_build:
        with open(SAMPLE, encoding="utf-8") as handle:
            records = [json.loads(line) for line in handle if line.strip()]
        if args.resume:
            print("\n== 接着构建上一次没完成的库 ==")
        else:
            print(f"\n== 写入：{SAMPLE.name} ==")
            added = service.add(library=args.library, records=records)
            print(f"写入 {added['records']} 条记录，得到 {added['observations']} 条观测")
            if args.direct_baseline:
                app.call_tool("memory_save_batch", {
                    "items": [{"content": flatten(record), "metadata": {"occurredAt": record["timestamp"]}}
                              for record in records],
                    "kind": "summary", "person": BASELINE_PERSON, "sessionKey": f"baseline-{args.library}",
                }, "event-demo")
                print(f"另外按现在的做法把 {len(records)} 条原始记录直接写进了共享记忆（person 为「{BASELINE_PERSON}」）")

        print("\n== 构建 ==")
        launched = service.build(library=args.library, mode="group" if grouped else None)
        if launched["status"] in ("built", "grouped"):
            print(f"这个库已经构建过，状态是 {launched['status']}，跳过")
            grouped = launched["status"] == "grouped"
        else:
            print("后台构建已启动" + ("，从上次的断点继续" if launched.get("resumed") else ""))
            if launched.get("note"):
                print(f"说明：{launched['note']}")
            job = follow(service, args.library)
            if job["state"] == "failed":
                print(f"构建失败：{job['error']}")
                print("修好配置或服务后再运行一次，会从断点续建。" if job.get("canResume") else "按上面的原因处理后，换一个库名重新运行。")
                return 1
            report = job["report"]
            grouped = report.get("status") == "grouped"
            if grouped:
                print(f"归并完成：{report['events']} 个事件，没有调用模型")
            else:
                print(f"事件 {report['events']} 个，SAGE 状态：{report['sage']['status']}")

    state = stage_of(service, args.library)
    if state is None:
        print(f"\n事件库 {args.library} 不存在，先用不带 --skip-build 的方式运行一次")
        return 1
    if state["stage"] == "grouped":
        show_grouped(service, args.library)
        grouped = True

    print(f"\n== 同一组问题，两条路对比 ==\n"
          f"   A  memory_recall：原始记录直接写进共享记忆（{vector_recall_on()}）\n"
          + ("   B  event_search：只归并的事件库，按意思找事件，返回其中的原始记录，不调用模型" if grouped else
             "   B  event_search：整理成事件库后检索"))
    for question in QUESTIONS:
        print(f"\n问：{question}")
        answer = app.call_tool("memory_recall", {"query": question, "top_k": 4, "person": BASELINE_PERSON,
                                                 "layer": "member"}, "event-demo")
        print("  A")
        if not answer["results"]:
            print("    （没有召回）")
        for hit in answer["results"]:
            print(f"    {hit['content'][:56].replace(chr(10), ' ')}  {hit['occurredAt'][:10]}")
        try:
            found = service.search(library=args.library, query=question, top_k=3)
        except ValueError as exc:
            print(f"  B 检索不可用：{exc}")
            continue
        print("  B")
        for memory in found["long_memories"][:1]:
            print(f"    [长期记忆] {memory['text']}")
        for event in found["events"][:2]:
            span = event.get("time_span") or []
            when = f"（{moment(span[0])}）" if span else ""
            if event["title"] is None:
                # 只归并的库：没有标题和摘要，看事件里的记录。
                print(f"    [事件] {len(event['records'])} 条记录{when}")
                for record in event["records"][:3]:
                    print(f"        {record['source']}  {' '.join(record['text'].split())[:56]}")
                continue
            print(f"    [事件] {event['title']}{when}")
            for fact in (event.get("facts") or [])[:2]:
                print(f"        事实：{fact['text']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--library", default="demo", help="事件库的名字，默认 demo。一个库只能构建一次。")
    parser.add_argument("--data-root", default="", help="数据目录。不填用临时目录；填 project 用项目自己的数据。")
    parser.add_argument("--skip-build", action="store_true", help="不写入、不构建，只做查看")
    parser.add_argument("--group", action="store_true", help="只归并记录、不调用模型；不需要配置生成用的模型")
    parser.add_argument("--resume", action="store_true", help="不再写入记录，只把上一次没构建完的库接着构建；配合 --data-root 使用")
    parser.add_argument("--direct-baseline", action="store_true", help="把同一批原始记录按现在的做法直接写进共享记忆，便于对比")
    parser.add_argument("--request-log", default="", help="把每次模型请求追加到这个文件（引擎自带的开关，不记密钥）")
    args = parser.parse_args()
    # 输出重定向到文件时也逐行写出：构建要跑几分钟，进度要能随时看到。
    sys.stdout.reconfigure(line_buffering=True)
    kept = ""
    if args.data_root != "project":
        base = Path(args.data_root).resolve() if args.data_root else Path(tempfile.mkdtemp(prefix="linkeemem-event-demo-"))
        base.mkdir(parents=True, exist_ok=True)
        # 必须在导入服务之前设好：启动时读的就是这两项。
        os.environ["LINKEE_DATA_ROOT"] = str(base / "memory")
        os.environ["SKILL_EVOLUTION_DATA_DIR"] = str(base / "evolution")
        kept = str(base)
    if args.request_log:
        os.environ["LINKEE_EVENT_REQUEST_LOG"] = str(Path(args.request_log).resolve())

    from linkeemem.server import build_app

    app = build_app()
    try:
        code = run(app, args)
    finally:
        app.evolution.close()
        app.events.close()
    if kept:
        print(f"\n数据目录：{kept}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
