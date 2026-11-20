# LinKeeMem 记忆引擎评测（benchmark/）

对 LinKeeMem 0.1.0（MCP stdio 服务）做的检索式记忆评测：10 个最新、最具代表性的
LLM 记忆评测集，全部走 ZCode 实际使用的同一条 MCP 通道（`scripts/run_mcp.py`）。

## 目录

```
benchmark/
  data/       下载的评测集原始数据（见下表）
  harness/    评测框架
    mcp_client.py         stdio JSON-RPC 客户端（与 ZCode 启动方式一致）
    adapters.py           10 个数据集 -> 统一 Task/Query 的适配器
    eval_core.py          评测协议：写入→召回→评分
    run_eval.py           运行入口（--dry 只装载数据集）
    download_datasets.py  hf-mirror / jsDelivr 下载器（国内网络）
    mcp_smoke_test.py     MCP 通道冒烟测试
  results/    每个基准的 summary/details JSON + index.json
```

## 评测协议

每个任务（Task）= 一组记忆单元 + 若干查询：

1. **隔离**：每个任务启动独立的服务进程，`LINKEE_PROFILE=eval_<benchmark>_<task>`。
   必须如此：产品级 MCP 工具（`memory_save`/`memory_recall`）不接收 per-call 的
   profile/session 覆盖，所有调用都落在服务自己的 profile 上（一个 profile = 一份部署）。
2. **写入**：每条记忆单元经 `memory_save` 写入（content 截断为 4000 字符，与引擎行为一致）。
3. **召回**：`memory_recall`（top_k=8；profile 作用域预算硬上限 4 条，故 k≤4）。
4. **评分**（无外部 LLM，确定性）：
   - `answer_hit@k`：归一化后的金标答案子串出现在 top-k 召回内容中（“可答出”）
   - `evidence_hit@k`：召回内容按内容映射回写入单元，命中金标证据单元
   - `MRR`：首个命中的倒数排名（证据优先，答案兜底）

检索内核（2026-11-17 优化后）：本地 ONNX 嵌入（bge-base-en-v1.5 量化，`models/` 目录，经 hf-mirror 下载）+ IDF/BM25 词法（CJK 双字组）混合打分 + 多窗口长文档嵌入，完全离线。由 `LINKEE__EMBEDDING__PROVIDER=local_onnx` + `LINKEE__EMBEDDING__MODEL=<目录>` 启用。

## 10 个评测集（2026-11 最新排行选取）

| # | 基准 | 来源 | 选取依据 | 协议 |
|---|------|------|---------|------|
| 1 | LoCoMo | snap-research/locomo (GitHub, 官方 locomo10.json) | 最经典的超长对话记忆 QA，被 Mem0/Letta 等广泛引用 | 逐轮写入，按证据 dia_id 评分 |
| 2 | LongMemEval-S (cleaned) | xiaowu0162/longmemeval-cleaned (HF, 3.1 万下载) | ICLR'25，公认新金标准，6 类记忆能力 | 每题 haystack 会话写入 |
| 3 | MemoryAgentBench | ai-hyz/MemoryAgentBench (HF) | 2025.07，引用 350+，四类增量记忆能力 | 干草堆文档写入 |
| 4 | MemBench | mteb/MemBench (HF) | ACL'25 Findings，对话记忆检索（MTEB 版含 corpus/queries/qrels） | 纯检索协议，金标优先采样 |
| 5 | PrefEval | siyanzhao/prefeval_explicit (HF) | ICLR'25，偏好记忆与遵循 | 30 条偏好干扰下的金标偏好召回 |
| 6 | MEME | meme-benchmark/MEME (HF) | 2025，实体域 × 时间动态记忆 | 会话写入 + after 问题 |
| 7 | PerLTQA | Elvin-Yiming-Du/PerLTQA (GitHub) | ACL'24，语义+情景记忆 | 角色记忆池写入 + 分段 QA |
| 8 | GroupMemBench | kimperyang/GroupMemBench (HF) | NeurIPS'26 D&B，多方对话记忆 | 决策点召回（无官方 QA，协议适配） |
| 9 | REALTALK | scottgeng00/realtalk (HF) | 2025，真实 21 天对话数据 | 线索补全式情景召回（协议适配） |
| 10 | MemoryBench (THUIR) | THUIR/MemoryBench (HF, DialSim 子集) | 2025，多会话语料系统化评测框架 | 剧集会话写入 + golden_answer QA |

采样规模：每基准 2–8 个任务、共 63 任务 / 7697 条记忆 / 261 查询（固定随机种子，可复现）。

## 运行

```bash
cd benchmark/harness
../../.venv/Scripts/python run_eval.py --dry     # 只验证装载
../../.venv/Scripts/python run_eval.py           # 全量评测
../../.venv/Scripts/python mcp_smoke_test.py     # MCP 通道冒烟
```

## 环境说明（本机踩坑记录）

- HuggingFace 直连被墙：走 hf-mirror.com（API 匿名配额 ~10 请求/5 分钟），
  GitHub 大文件走 jsDelivr CDN。
- 本机 Windows 应用控制策略（WDAC）拦截 SQLAlchemy≥2.1 / pyarrow.compute 的
  Cython 扩展 DLL（`ImportError: DLL load failed...应用程序控制策略已阻止`），
  需钉住 `sqlalchemy==2.0.41`；pyarrow.parquet 可用但 pandas 不可用。
- 首次 `pip install -e .` 建议用国内镜像（清华源）。
