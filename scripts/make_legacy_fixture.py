"""用 07e2de2 的存储接口生成合成旧库。只允许替换指定的测试夹具。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "legacy_v0"
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]


def environment(data: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LINKEE", "SKILL_EVOLUTION"))}
    env.update({
        "LINKEE_PROFILE": "shared", "LINKEE_CORE": "legacy", "LINKEE_DATA_ROOT": str(data / "memory"),
        "SKILL_EVOLUTION_DATA_DIR": str(data / "evolution"), "LINKEE_REQUEST_TIMING": "0",
        "PYTHON_DOTENV_DISABLED": "1", "ANONYMIZED_TELEMETRY": "False",
        "LINKEE__DB__DIALECT": "sqlite", "LINKEE__DB__DSN": "",
    })
    return env


async def memories() -> None:
    from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
    from linkeemem.engine.mcp import load_settings

    store = SQLiteMemoryStore(db_path=load_settings("shared").data.storage_dir / "memory.db")
    topics = ("海星发布", "青松仓库", "白鹭交付")
    entries = (
        ("fact", "测试环境设在北区"), ("preference", "周报优先用中文"),
        ("decision", "验收改到周三"), ("workflow", "上线前先备份数据库"),
        ("summary", "复盘结论是保留灰度环节"), ("skill", "巡检时核对版本号"),
    )
    for layer_index, layer in enumerate(("member", "team")):
        for index in range(20):
            serial = layer_index * 20 + index + 1
            meta = {"layer": layer, "person": "tester", "origin": "agent"}
            if index < 18:
                kind, body = entries[index % 6]
                content = f"{topics[index // 6]}{'个人' if not layer_index else '团队'}{body}"
            else:
                name = f"check-release-{serial}"
                meta.update(name=name, description="复核部署清单", origin="dream",
                            status="approved" if layer_index else "pending")
                kind = "experience"
                content = f"# {name}\n\n复核部署清单第 {serial} 项，核对环境再签字。"
            # 固定主键和时间，重新生成后相同分数的排序也要稳定。
            with patch("uuid.uuid4", return_value=UUID(int=serial)), patch("time.time", return_value=1700000000 + serial):
                await store.save(content, profile="shared", kind=kind, metadata=meta)


def populate() -> None:
    from test_mcp_regressions import EmbeddingsHandler
    from linkeemem.server import build_app

    asyncio.run(memories())
    with ThreadingHTTPServer(("127.0.0.1", 0), EmbeddingsHandler) as endpoint:
        thread = threading.Thread(target=endpoint.serve_forever, daemon=True)
        thread.start()
        os.environ.update({
            "LINKEE__EMBEDDING__PROVIDER": "openai_compatible",
            "LINKEE__EMBEDDING__API_BASE": f"http://127.0.0.1:{endpoint.server_port}/v1",
            "LINKEE__EMBEDDING__MODEL": "fixture", "LINKEE__EMBEDDING__DIMENSION": "3",
            "LINKEE__RETRIEVAL__STRATEGY": "simple",
        })
        app = build_app()
        try:
            op = app.call_tool("operation_begin", {"mode": "write", "pin_workspace": False})["operation_id"]

            def write(name: str, **args: object) -> None:
                result = app.call_tool(name, {"operation_id": op, **args})
                if any(r.get("status") == "failed" for r in result["results"]):
                    raise RuntimeError(result)

            try:
                for n, topic in enumerate(("海星发布", "青松仓库", "白鹭交付")):
                    write("kb_add_text", text=f"{topic}的验收清单 fixture{n}", source=f"check-{n}.md")
                write("db_import_records", table="inventory", records=[{"item": "relay", "count": 42}])
                write("graph_upsert_triples", triples=[
                    {"subject": f"设备{i}", "relation": "位于", "object": "北区"} for i in range(10)])
            finally:
                app.call_tool("operation_close", {"operation_id": op})
            store = app.evolution.store
            for description in ("检查库存", "生成周报", "复核清单"):
                store.create_shortcut(agent_id="shared", session_key="demo", description=description)
            store.enqueue_material(source="kb_add_text", content="测试资料下周二归档", label="归档.md")
        finally:
            app.evolution.close()
            endpoint.shutdown()
            thread.join()


def main() -> None:
    # 让子进程退出并释放 Windows 上的 Chroma 文件句柄，再复制到仓库。
    with tempfile.TemporaryDirectory() as directory:
        data = Path(directory) / "data"
        subprocess.run([sys.executable, __file__, "--populate"], env=environment(data), cwd=directory, check=True)
        graph = data / "memory/storage/shared/graph.json"
        text = graph.read_text(encoding="utf-8")
        prefix = json.dumps(str(data) + os.sep, ensure_ascii=False)[1:-1]
        graph.write_text(text.replace(prefix, "").replace("\\\\", "/"), encoding="utf-8")
        target = FIXTURE / "data"
        if target.resolve() != target:
            raise ValueError("请移除测试夹具路径上的符号链接后再生成")
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(data, target, ignore=shutil.ignore_patterns("*.lock", "*.jsonl", "*-shm"))


if __name__ == "__main__":
    if sys.argv[1:] == ["--populate"]:
        if Path(os.environ["LINKEE_DATA_ROOT"]) != Path.cwd() / "data/memory" or Path("data").exists():
            raise RuntimeError("请直接运行生成脚本")
        populate()
    else:
        main()
