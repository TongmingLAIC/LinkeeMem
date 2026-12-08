"""Add vectors to memories that do not have one from the configured embedding model.

Run it after turning on vector recall for an existing library, after changing
the embedding model, or when saves were made while the embedding service was
down. It uses the same environment as the MCP server (LINKEE_DATA_ROOT,
LINKEE_PROFILE, LINKEE__EMBEDDING__*). It stops at the first failed batch;
running it again continues from there.

    python scripts/backfill_memory_vectors.py            # embed everything missing
    python scripts/backfill_memory_vectors.py --status   # only report counts
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine.capabilities.embedding.factory import build_memory_embedding  # noqa: E402
from linkeemem.engine.capabilities.memory import build_memory_service  # noqa: E402
from linkeemem.engine.mcp import load_settings  # noqa: E402
from linkeemem.paths import prepare_environment  # noqa: E402


async def run(args: argparse.Namespace) -> int:
    settings = load_settings(args.profile)
    embedding = build_memory_embedding(settings.embedding)
    if embedding is None:
        print(
            "未配置向量模型：请设置 LINKEE__EMBEDDING__API_BASE 和 LINKEE__EMBEDDING__MODEL（兼容 OpenAI 的向量服务），"
            "或 LINKEE__EMBEDDING__PROVIDER=local_onnx 和 LINKEE__EMBEDDING__MODEL=模型目录（本地模型）。",
            file=sys.stderr,
        )
        return 2
    store = build_memory_service(settings, embedding=embedding, auto_embedding=False).long_term
    try:
        if args.status:
            result = await store.vector_status()
        else:
            result = await store.backfill_vectors(batch_size=args.batch, limit=args.limit)
    finally:
        await store.aclose()
    print(json.dumps({"profile": settings.data.profile, **result}, ensure_ascii=False))
    return 1 if result.get("error") else 0


def main(argv: list[str] | None = None) -> int:
    # 和服务走同一套环境：读项目目录的 .env，没设 LINKEE_DATA_ROOT 时用服务默认的数据目录。
    # 不这么做的话，在项目目录下运行会在当前目录另建一个空库，报告 0 条，实际一条也没补。
    prepare_environment()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", default=None, help="库名，默认用 LINKEE_PROFILE")
    parser.add_argument("--batch", type=int, default=32, help="每次请求的条数")
    parser.add_argument("--limit", type=int, default=None, help="最多处理多少条")
    parser.add_argument("--status", action="store_true", help="只看有多少条缺向量")
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
