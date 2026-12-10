# LongMemEval 评测

第一版为独立 CLI，不是线上 MCP 工具或后台自动任务。不读取产品 `.env`，不向正在运行的服务导入数据，不启动后台经验生成。每题在专用子进程中调用真实的 `memory_import_conversation` 和 `memory_recall`，检索结果由固定答题模型处理，再由独立裁判模型评分。

## 下载与首次运行

```sh
uv sync --locked
uv run --locked python scripts/run_benchmark.py download
```

下载官方 `xiaowu0162/longmemeval-cleaned` 的 `longmemeval_s_cleaned.json`，先解析 Hugging Face 数据仓库的提交，再从固定提交下载。打印的绝对路径供下一条命令使用。缓存位于 `data/benchmark-cache/<revision>/`，`dataset.json` 保存来源、提交、MIT 授权标记和 SHA-256；命中缓存时重新校验文件，不重复下载。也可用 `--revision <40位提交>` 或 `--cache <目录>` 固定版本或位置。数据集不提交进 Git。

```sh
uv run --locked python scripts/run_benchmark.py run \
  --dataset /absolute/path/longmemeval_s_cleaned.json \
  --config benchmarks/keyword.json --limit 20 --seed 17
```

默认按题型和拒答题固定分组抽样 20 题，仅做开发验证。`--limit 500` 用于完整 S 数据集。报告明确记录实际数据规模、题目编号和哈希，小样本不标成完整 Benchmark 分数。可用 `--root <目录>` 改变评测运行根目录，默认 `data/benchmarks`。

`keyword.json` 不调用答题或裁判模型，先验证导入、检索和耗时；QA 成绩显示未运行，不填 0。每题的数据完全独立，历史按时间导入，保留双方角色；无时区时间统一解释为 UTC。消息按最多 3800 字拆分、每批最多 100 条，避免产品导入的长度限制造成静默截断。来源映射保留原会话、原消息位置与分片位置；重复记忆可以映射到多个原始位置。

标准答案、`has_answer`、`answer_session_ids` 不进入导入进程、向量索引或答题提示词，只供协调进程计算指标与裁判评分。当前检索仍使用产品实际查询语义（包括查询长度限制）；它评测原始历史检索，不开启自动经验提炼。

官方文件存在相同会话编号、相同正文但日期不同的重复历史。评测保留每次出现的位置和日期，不用会话编号覆盖时间；检索证据覆盖仍按官方原会话编号去重计算。

## 混合检索与答题评分

复制 `benchmarks/hybrid-qa.example.json` 到自己的配置文件，填写 OpenAI-compatible API 的 base_url 和实际模型名。第一版仅支持这种接口。配置中只能填写 `api_key_env`，不允许直接填写密钥，URL 也不能包含认证信息或查询参数。环境变量显式提供，例如：

```sh
export BENCH_EMBEDDING_API_KEY='your-key'
export BENCH_ANSWER_API_KEY='your-key'
export BENCH_JUDGE_API_KEY='your-key'
```

本机无认证的服务将对应变量设为空字符串。评测不会借用产品 `.env`。答题/裁判的模型、temperature=0、最大输出长度及接口配置写入清单，密钥值不会写入。`embedding` 在 keyword 模式必须省略；hybrid 必须提供。向量构建不完整或请求失败时，该题失败并保留现场，不把退化为关键词的成绩冒充 hybrid。

如果只想给关键词检索增加 QA，将示例改成 `mode=keyword`、删除 embedding 配置，其余 answer/judge 与混合组保持一致。检索上下文采用固定 `context_chars` 字符预算（默认 24000，**不是 token 预算**），保留完整片段，不够容纳的片段跳过；报告记录实际送入答题模型的记忆 ID、字符量和证据覆盖。模型的最大输出长度是 token 数，二者不能混淆。

裁判提示词直接固定自官方提交 `9e0b455f4ef0e2ab8f2e582289761153549043fc`，许可证和来源见 `src/linkeemem/benchmark/_vendor/`。使用官方各题型提示词，严格接受 yes/no；其他输出记作该题评分失败，不接受自由解释。改变裁判模型、提示词或调用设置意味着不同配置，不能直接对照官方排行榜。`hypotheses.jsonl` 保持官方的 question_id/hypothesis 格式，也可交给官方脚本另行评分。

`model_call_budget` 限制答题和裁判的**尝试次数**（失败也计数），默认 100。20 题完整 QA 通常至少需 40 次；500 题通常至少需 1000 次，应明确提高配置预算。该预算不限制 embedding 请求数，也不估算金额。评分过程中途失败，只重试尚未持久化完成的阶段；进程在收到模型响应后、保存检查点前被强制杀掉时，重跑可能重复该次调用，不能承诺模型请求恰好一次。

## 产物与指标

每次运行生成独立 run_id，目录如下：

```text
data/benchmarks/lme-<UTC时间>-<随机编号>/
  manifest.json            代码/依赖与数据指纹、配置、抽样、状态和预算
  summary.json             分类指标及耗时分布
  report.md                可阅读的汇总
  hypotheses.jsonl         已完成的答题输出
  results/<题目哈希>.json  逐题检查点、召回内容/来源、评分、用量、阶段耗时摘要
  work/                    临时记忆、索引、原始请求时间线、导入进度
```

检索的 K 是**记忆分片条数**，报告 evidence_session_coverage 是这些分片覆盖的唯一证据会话比例，不是官方 session-top-k recall。拒答题没有应召回的证据，不进入检索覆盖分母，但保留在 QA 评分中。QA 总准确率将失败/未评分题计为错误，同时报告 judged/completed 数，避免只对成功样本报高分。

分别统计导入/构建、检索、答题、裁判的中位数和 P95。时间是已完成阶段的实测值，裁判耗时单列，不计入 LinkeeMem 响应时间。请求编号与各阶段 inclusive_ms 摘要保存到逐题结果中；嵌套阶段不能求和当作总耗时。API 返回的答题/裁判 token 用量逐题保留；向量 token 数与金额不进行猜测。

```sh
uv run --locked python scripts/run_benchmark.py list
uv run --locked python scripts/run_benchmark.py compare <keyword-run-id> <hybrid-run-id>
```

比较命令检查数据哈希、题目列表、top_k、字符预算及答题/裁判配置；不一致时标记不可直接比较并列出原因。代码版本允许不同，以支持优化前后对比，两个版本的源码/依赖指纹均展示。

## 续跑与清理

- 成功：先持久化并校验报告，再关闭子进程中的数据库/客户端并清理 work。报告、逐题结果和下载缓存保留。
- 失败或中断：不清理 work，保留导入、检索、答题和评分检查点。
- 调试：运行时加 `--keep-workspace`，成功也保留 work，可查看原始请求 SQLite 时间线。
- `list` 显示 active 状态；已退出但状态仍为 running 的运行标为 interrupted。独立 worker 锁可防止协调进程崩溃后误删仍在使用的数据。

```sh
uv run --locked python scripts/run_benchmark.py resume <run-id>
uv run --locked python scripts/run_benchmark.py resume <run-id> --model-call-budget 1200
uv run --locked python scripts/run_benchmark.py clean <run-id>
```

续跑要求相同数据、源码/依赖指纹和评测配置，代码仅提交但内容不变不影响续跑。可以显式调整模型调用预算，不能低于已尝试次数。已完成阶段不会重跑。已清理 work 的成功运行直接查看报告，比较新配置需新建运行。

clean **只删除所选运行的 work**，从不删除报告、数据下载缓存或日常库。它校验运行标记、目录归属和锁，拒绝含符号链接/junction 或正在运行的现场。清理默认现场后只保留时间线摘要，不能再打开原始请求明细；需要完整明细请保留 work。

## 测试

`uv run --locked python -m unittest discover -s tests -p test_benchmark.py -v` 使用小型合成数据及本机假模型/向量服务，不需要下载官方数据或访问真实模型。它验证标签隔离、角色和长消息、实际产品工具调用、默认清理、失败续跑、预算、并发活动锁以及链接保护。测试分数只用于验证流程，不能作为 LinkeeMem 的正式评测成绩。
