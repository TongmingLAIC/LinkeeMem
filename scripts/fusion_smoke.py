"""在两个隔离目录中通过 MCP stdio 冒烟，分别验证纯关键词与本地假向量。"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import anyio
from mcp import Client, Implementation, StdioServerParameters

from make_legacy_fixture import ROOT, environment


@contextmanager
def local_embeddings() -> Iterator[str]:
    requested = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.path != "/v1/embeddings":
                self.send_error(404)
                return
            requested.set()
            inputs = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
            # 两种预算说法的余弦约为 0.816，处于冲突区间。其余文本沿用相同的假向量。
            data = [{"index": i, "embedding": [1., 1., 0. if "仓储预算700" in text else 1.]}
                    for i, text in enumerate(inputs)]
            encoded = json.dumps({"data": data}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()
        check(requested.is_set(), "假向量服务没有收到请求")


def check(condition: bool, detail: str) -> None:
    if not condition:
        raise AssertionError(detail)


class Smoke:
    def __init__(self, client: Client, root: Path) -> None:
        self.client = client
        self.root = root
        self.used: set[str] = set()

    async def call(self, tool: str, **args: Any) -> dict[str, Any]:
        result = await self.client.call_tool(tool, args)
        if result.is_error or not isinstance(result.structured_content, dict):
            raise AssertionError(f"{tool}: {result.content}")
        body = result.structured_content
        for receipt in body.get("results", []):
            if isinstance(receipt, dict) and receipt.get("status") == "failed":
                raise AssertionError(f"{tool}: {receipt}")
        self.used.add(tool)
        return body

    async def product(self) -> None:
        call = self.call
        saved = await call("memory_save", content="海星发布定在周三", kind="decision", person="tester", layer="team")
        await call("memory_save_batch", items=[{"content": "青松仓库已签收"}])
        messages = [{"role": "user", "content": "请统计三份报告的页数"}]
        await call("memory_import_conversation", messages=messages, sessionKey="demo")
        check((await call("memory_get", id=saved["id"]))["found"], "写入后无法读取")
        page = await call("memory_recall", query="海星发布")
        check(saved["id"] in {r["id"] for r in page["results"]}, "召回缺少刚写入的决定")
        await call("memory_brief")
        await call("device_list")
        await call("term_lookup", text="盘点")
        await call("grants_list")
        await call("session_checkpoint", session_key="smoke", note="下次核对合成资料")
        own = await call("memory_save", content="可供团队核对的合成说明")
        await call("memory_share", id=own["id"])
        await call("records_ingest", records=[{"type": "conversation", "timestamp": 1780000000000,
                                               "data": {"role": "user", "content": "合成记录汇总"}}])
        await call("records_search", query="合成记录汇总")
        await call("records_ingest", records=[{"type": "note", "timestamp": 1780000000000,
            "data": {"text": "合成订单号 WX70001"}}])
        result = await call("event_read", key="WX70001")
        check(len(result["events"]) == 1, "事件未按单号归并")
        summary = await call("memory_rollup", query="海星发布")
        check(summary.get("needsModel") and summary.get("prompt"), "团队汇总未交回宿主")
        committed = await call("memory_rollup_commit", rollupId=summary["rollupId"], output={"items": [
            {"content": "海星周三发布", "kind": "decision", "sources": ["c1"]},
        ]})
        check(committed["count"] == 1 and not committed["dropped"], "汇总提交未接受有效来源")
        await call("memory_forget", id=saved["id"])
        check(not (await call("evolution_status"))["llmConfigured"], "冒烟环境误启用了模型")
        await call("dream_status")
        await call("dream_configure", accumulateRounds=1)
        for tool in ("evolution_ingest", "evolution_run"):
            outcome = await call(tool, messages=messages, sessionKey=tool)
            check(outcome.get("needsModel") and outcome.get("step") == "summary" and outcome.get("prompt"),
                  f"{tool} 未交回摘要提示词")
        skipped = await call("evolution_continue", sessionKey="evolution_run", output={"summary": ""})
        check(skipped.get("outcome") == "skip", "空摘要应跳过生成")
        shortcut = await call("shortcut_create", description="核对周报")
        await call("shortcut_update", id=shortcut["id"], description="复核周报")
        check((await call("shortcut_list"))["total"] == 1, "常用语条数出错")
        check((await call("shortcut_invoke", id=shortcut["id"]))["content"] == "复核周报", "常用语正文不匹配")
        await call("shortcut_delete", id=shortcut["id"])

    async def governance(self) -> None:
        call = self.call
        first = await call("memory_save", content="仓储预算500元")
        second = await call("memory_save", content="仓储预算700元用于新增耗材和运输")
        pair = {first["id"], second["id"]}
        matches = [item for item in (await call("conflict_list"))["items"] if set(item["targets"]) == pair]
        check(len(matches) == 1, "未找到唯一的预算冲突单")
        proposal = matches[0]["id"]
        result = await call("conflict_resolve", id=proposal, action="pick", winner=second["id"])
        check(result["status"] == "applied", "本人裁决未生效")
        check(proposal not in {p["id"] for p in (await call("conflict_list"))["items"]}, "冲突单仍待处理")
        notices = (await call("memory_brief")).get("notices", [])
        check([n["memory"] for n in notices] == [first["id"]], "裁决通知缺失")
        check(not (await call("memory_brief")).get("notices"), "裁决通知重复")

        query = "仓储预算"
        preview = await call("memory_forget_topic", query=query)
        check({i["id"] for i in preview["items"]} & pair == {second["id"]}, "预演范围错误")
        result = await call("memory_forget_topic", query=query, dry_run=False,
                            confirm_token=preview["confirm_token"], ids=[second["id"]])
        check(result["archived"] == 1, "确认后未归档选定的记忆")
        page = await call("memory_recall", query=query)
        check(not pair.intersection(i["id"] for i in page["results"]), "仍能召回已归档的记忆")

    async def data(self) -> None:
        folder = self.root / "memory/data/profiles/shared/uploads"
        docs = folder / "docs"
        docs.mkdir(parents=True, exist_ok=True)
        note = docs / "launch.md"
        note.write_text("launch checklist", encoding="utf-8")
        csv = folder / "inventory.csv"
        csv.write_text("name,count\nrelay,42\n", encoding="utf-8")
        operation = await self.call("operation_begin", mode="write", pin_workspace=False)
        op = operation["operation_id"]

        async def call(tool: str, **args: Any) -> dict[str, Any]:
            return await self.call(tool, operation_id=op, **args)

        try:
            await call("kb_add_text", text="release sentinel", source="policy.md")
            await call("kb_add_file", path=str(note), copy_to_profile=False)
            await call("kb_add_path", path=str(docs), copy_to_profile=False)
            await call("kb_list_documents")
            check((await call("kb_count"))["chunks"] >= 2, "知识库文档不足")
            hits = await call("kb_search", query="sentinel")
            check(any("sentinel" in r["text"] for r in hits["results"]), "文档检索漏掉关键词")
            await call("raw_file_read", path=str(note))
            await call("kb_delete_file", path=str(folder.parent / "notes/policy.md"))
            await call("db_import_records", table="tickets", records=[{"code": "WX001"}])
            await call("db_list_tables")
            await call("db_describe_table", table="tickets")
            rows = await call("db_query_sql", sql="SELECT code FROM tickets")
            check("WX001" in str(rows), "表格查询缺少已导入的单号")
            await call("db_import_path", path=str(csv))
            csv.write_text("name,count\nrelay,43\n", encoding="utf-8")
            await call("db_update_path", path=str(csv))
            await call("db_delete_path", path=str(csv))

            triples = [{"subject": "Alice", "relation": "owns", "object": "Launch"}]
            await call("graph_upsert_triples", triples=triples)
            await call("graph_schema")
            await call("graph_search_entities", query="Alice")
            await call("graph_traverse", start="Alice")
            check("Launch" in str(await call("graph_neighbors", entity="Alice")), "图谱缺少相邻节点")
            await call("graph_build_lineage", path=str(docs))
            version = "sha256:" + hashlib.sha256(note.read_bytes()).hexdigest()
            await call("graph_replace_source", path=str(note), expected_version=version, triples=triples)
            await call("graph_forget_source", path=str(note))
            await call("skill_upsert", name="verify-launch", description="复核发布", body="先核对清单。")
            await call("skill_list")
            await call("skill_search", query="verify-launch")
            await call("skill_get", name="verify-launch")

            await call("workspace_inspect", path=str(docs))
            build_id = (await call("build_start", path=str(docs)))["build_id"]
            await call("build_status", build_id=build_id)
            await call("build_freeze", build_id=build_id)
            check((await call("build_verify", build_id=build_id))["ok"], "冻结后校验失败")
            exported = await call("build_export", build_id=build_id, output_path=str(self.root / "export"))
            check(exported["artifacts_exported"] > 0, "构建导出为空")
            await call("workspace_retention", mode="all")
            prepared = await call("workspace_prepare", path=str(docs))
            # 仅发布图谱快照，显式提交抽取结果。默认的 SQLite、Chroma 不要求外置数据库。
            source = prepared["sources"][0]
            graph_sources = [{"uri": source["uri"], "version": source["version"], "triples": triples}]
            await call("workspace_publish", path=str(docs), surfaces=["graph"], graph_sources=graph_sources)
            revision = (await call("workspace_prepare", path=str(docs)))["current_revision"]
            await call("workspace_protect", revision=revision)
            await call("workspace_migrate")
            migrated = await call("workspace_prepare", path=str(docs))
            check(migrated["current_revision"] != revision, "迁移未生成新版本")
            await call("workspace_history")
            await call("workspace_rollback", revision=revision)
            restored = await call("workspace_prepare", path=str(docs))
            check(restored["current_revision"] == revision, "回滚未恢复原版本")
            await call("workspace_gc", dry_run=True)
        finally:
            await self.call("operation_close", operation_id=op)


async def run(url: str = "") -> None:
    with tempfile.TemporaryDirectory() as directory, anyio.fail_after(150):
        root = Path(directory)
        env = environment(root)
        env.update(LINKEE_RECORDS="1", LINKEE_LOCAL_CONSOLE="0", NO_PROXY="127.0.0.1,localhost")
        if url:
            env.update(LINKEE__EMBEDDING__PROVIDER="openai_compatible", LINKEE__EMBEDDING__API_BASE=url,
                       LINKEE__EMBEDDING__MODEL="smoke", LINKEE__EMBEDDING__DIMENSION="3",
                       LINKEE__RETRIEVAL__STRATEGY="simple")
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "scripts/run_mcp.py")],
                                       cwd=root, env=env)
        async with Client(params, client_info=Implementation(name="Smoke", version="1")) as client:
            smoke = Smoke(client, root)
            tools = {t.name for t in (await client.list_tools()).tools}
            await smoke.product()
            await smoke.governance()
            await smoke.data()
            check(smoke.used == tools, f"漏测或未列出 {sorted(tools ^ smoke.used)}")
            mode = "本地假向量" if url else "无向量"
            print(f"无模型，{mode}，通过 {len(tools)} 个工具")


async def gateway_smoke() -> None:
    # 只给临时令牌设置权限，上游使用回环地址。列表探测失败时仍可返回配置的域。
    sys.path.insert(0, str(ROOT / "tests"))
    from test_gateway import protect

    with tempfile.TemporaryDirectory() as directory, anyio.fail_after(60):
        root = Path(directory)
        token = root / "demo.token"
        token.write_text("fixture-gateway-token-only", encoding="ascii")
        protect(token)
        config = root / "gateway.json"
        config.write_text(json.dumps({"upstreams": [{
            "name": "Demo", "url": "http://127.0.0.1:0/mcp", "token_file": token.name,
            "timeout_seconds": 0.2, "keywords": ["工单"],
        }]}), encoding="utf-8")
        env = {**environment(root), "LINKEE_GATEWAY": str(config), "LINKEE_LOCAL_CONSOLE": "0"}
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "scripts/run_mcp.py")],
                                       cwd=root, env=env)
        async with Client(params, client_info=Implementation(name="Smoke", version="1")) as client:
            smoke = Smoke(client, root)
            definitions = {tool.name for tool in (await client.list_tools()).tools}
            check({"domains_list", "domain_bind"} <= definitions, "网关工具缺失")
            domains = (await smoke.call("domains_list"))["domains"]
            check([item["name"] for item in domains] == ["personal", "Demo"], "域名清单错误")
            check((await smoke.call("domain_bind", domain="Demo"))["binding"]["domain"] == "Demo", "绑定失败")
            check((await smoke.call("domain_bind", domain="personal"))["binding"]["domain"] == "personal", "解绑失败")
            result = await smoke.call("memory_recall", query="含工单关键词的本地查询")
            check(result["domain"] == "personal", "默认查询未留在本机")
        print("网关 stdio 通过域列表、绑定、解绑和本地查询")


if __name__ == "__main__":
    anyio.run(run)
    with local_embeddings() as url:
        anyio.run(run, url)
    anyio.run(gateway_smoke)
