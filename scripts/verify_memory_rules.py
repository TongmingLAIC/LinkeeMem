"""Check the shared-memory rules end to end against the real storage engine.

Runs in a throwaway data directory, so the project's data/ is never touched:

    python scripts/verify_memory_rules.py

Each line prints PASS or FAIL; the exit code is non-zero if any check fails.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failures
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))


def refused(call, *args) -> str:
    try:
        call(*args)
    except ValueError as exc:
        return str(exc)
    return ""


def main() -> int:
    # The storage engine may still hold SQLite handles on Windows; leftover temp files are harmless.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        os.environ["LINKEE_DATA_ROOT"] = str(Path(tmp) / "memory")
        os.environ["SKILL_EVOLUTION_DATA_DIR"] = str(Path(tmp) / "evolution")
        os.environ.pop("LINKEE_MEMORY_DEDUP", None)
        from linkeemem.server import build_app

        app = build_app()
        call = lambda name, args: app.call_tool(name, args, "verify")  # noqa: E731
        try:
            print("第一步：返回 id，召回带时间、新的在前")
            old = call("memory_save", {"content": "张三喜欢用 A 方案", "kind": "preference", "person": "张三"})
            check("memory_save 返回非空 id", bool(old["id"]), repr(old["id"]))
            time.sleep(1.1)
            newer = call("memory_save", {"content": "张三也在评估 C 方案", "kind": "preference", "person": "张三"})
            hits = call("memory_recall", {"query": "张三"})["results"]
            check("召回结果带 createdAt", all(hit.get("createdAt") for hit in hits))
            check("相关度相同时新的在前", [hit["id"] for hit in hits[:2]] == [newer["id"], old["id"]],
                  str([hit["content"] for hit in hits]))
            check("返回的 id 能直接删除", call("memory_forget", {"id": newer["id"]}).get("results") is not None)

            print("第二步：supersedes 替换与校验")
            replaced = call("memory_save", {"content": "张三改用 B 方案", "kind": "preference", "person": "张三",
                                            "supersedes": old["id"]})
            check("返回 superseded", replaced.get("superseded") == old["id"])
            contents = [hit["content"] for hit in call("memory_recall", {"query": "张三"})["results"]]
            check("旧记录不再被召回", "张三喜欢用 A 方案" not in contents and "张三改用 B 方案" in contents, str(contents))
            archived = call("memory_get", {"id": old["id"]})["item"]
            check("memory_get 能查到已替换的旧记录", archived["status"] == "archived")
            check("新记录记下替换关系", call("memory_get", {"id": replaced["id"]})["item"]["supersedes"] == old["id"])
            check("拒绝替换别人的记录", "同一个人" in refused(call, "memory_save",
                  {"content": "x", "kind": "preference", "person": "李四", "supersedes": replaced["id"]}))
            check("拒绝跨个人/团队替换", "跨个人记忆和团队记忆" in refused(call, "memory_save",
                  {"content": "x", "kind": "preference", "person": "张三", "layer": "team", "supersedes": replaced["id"]}))
            check("拒绝已替换的记录", "已被替换或删除" in refused(call, "memory_save",
                  {"content": "x", "kind": "preference", "person": "张三", "supersedes": old["id"]}))
            check("拒绝不存在的 id", "不存在" in refused(call, "memory_save",
                  {"content": "x", "person": "张三", "supersedes": "no-such-id"}))

            print("第三步：完全相同去重")
            first = call("memory_save", {"content": "发布前必须先跑数据库迁移", "kind": "decision", "person": "张三"})
            again = call("memory_save", {"content": "  发布前必须先跑数据库迁移。", "kind": "decision", "person": "张三"})
            check("忽略空格和末尾标点后去重", again.get("deduplicated") is True and again["id"] == first["id"])
            other = call("memory_save", {"content": "发布前必须先跑数据库迁移", "kind": "decision", "person": "李四"})
            check("不同的人各自保留", not other.get("deduplicated"))
            similar = call("memory_save", {"content": "发布前必须先跑数据库迁移和备份", "kind": "decision", "person": "张三"})
            check("相似但不同的内容不合并", not similar.get("deduplicated"))
            os.environ["LINKEE_MEMORY_DEDUP"] = "0"
            off = call("memory_save", {"content": "发布前必须先跑数据库迁移", "kind": "decision", "person": "张三"})
            os.environ.pop("LINKEE_MEMORY_DEDUP")
            check("LINKEE_MEMORY_DEDUP=0 时不去重", not off.get("deduplicated") and bool(off["id"])
                  and off["id"] != first["id"], repr(off.get("id")))

            print("删除后重写")
            gone = call("memory_save", {"content": "王五每周三下午健身", "person": "王五"})
            call("memory_forget", {"id": gone["id"], "hard": True})
            back = call("memory_save", {"content": "王五每周三下午健身", "person": "王五"})
            check("硬删除后同内容能再写入", bool(back["id"]) and call("memory_get", {"id": back["id"]})["found"],
                  repr(back.get("id")))
            call("memory_forget", {"id": back["id"]})
            again = call("memory_save", {"content": "王五每周三下午健身", "person": "王五"})
            check("软删除后同内容能再写入", bool(again["id"]) and again["id"] != back["id"], repr(again.get("id")))

            print("第四步：工具描述与列表")
            tools = {tool["name"]: tool for tool in app.tool_definitions()}
            check("memory_get 只出现一次", sum(1 for name in tools if name == "memory_get") == 1)
            check("memory_save 有 supersedes 参数", "supersedes" in tools["memory_save"]["inputSchema"]["properties"])
            check("memory_save 描述要求先召回", "memory_recall" in tools["memory_save"]["description"])
        finally:
            app.evolution.store.close()
    print(f"\n{'全部通过' if not failures else f'{failures} 项未通过'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
