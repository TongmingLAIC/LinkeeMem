# LinKeeMem

一份共享记忆。WorkBuddy、OpenClaw、DSH、Codex 以及其他能拉起本地 MCP 的智能体，接的是同一个服务、同一份数据。

这份记忆包括记忆条目、文档、表格、图谱，以及从任务里收出来的经验。经验正文仍是 SKILL.md，评测通过前以待评测状态存在。换一个智能体不用把背景再讲一遍。

## 共享方式

默认 `LINKEE_PROFILE=shared`。智能体的名字只写在每条记忆的 `agent` 字段上，召回时不过滤。

同一台机器上的多个智能体要共享，就必须启动同一个 LinKeeMem 目录。各装一份、各写各的 `data/`，彼此看不到。

## 安装

推荐用 uv 管理 Python 和依赖。项目通过 `.python-version` 使用 Python 3.12，虚拟环境位于项目内的 `.venv/`，`scripts/` 下的启动脚本会自动使用它。Windows、macOS、Linux 使用同一套代码。

### 安装 uv

首次使用时，按 [uv 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/) 安装。已安装 uv 时可以跳过此步骤。

WSL、Linux 或 macOS：

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

Windows PowerShell：

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
uv --version
```

安装后重新打开终端，让安装器配置的 PATH 生效。

### 安装依赖

进入自己克隆的项目目录，按锁文件安装（Bash 和 PowerShell 写法相同）：

```bash
cd /path/to/LinkeeMem
uv sync --locked
uv pip check
```

请将示例路径替换为实际项目路径。uv 会自动准备 Python 3.12 和 `.venv/`，无需手动激活环境或另行执行 `pip install`。

不用 uv 时，也可以用 Python 3.11 或更高版本自己建虚拟环境。Windows：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
```

macOS 和 Linux：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

下文的 `uv run --locked python ...` 在这种情况下换成 `.venv` 里的 `python`。

### 配置

将项目根目录的 `.env.example` 复制为 `.env`，填写部署配置。HTTP 和 stdio 入口启动时都会自动加载这个文件，不依赖启动工作目录。真实 `.env` 已被 Git 忽略，不要提交密钥。

已有进程环境变量优先于 `.env`，包括空字符串。如果 MCP 配置的 `env` 中已有同名的默认值或空值，请移除这些项，让 `.env` 生效。修改配置后需要重启服务。

经验生成模型的配置项：

- `LINKEE_LLM_BASE_URL`
- `LINKEE_LLM_API_KEY`
- `LINKEE_LLM_MODEL`

这三项留空时，记忆的读写仍然可用。经验生成把提示词交回当前智能体，由它自己的模型完成。三项都填上之后，服务在进程里自己请求模型，并在空闲后后台沉淀。

在当前机器上生成 MCP 配置：

```bash
uv run --locked python scripts/render_mcp_config.py
```

生成的 `integrations/mcp.json` 含有本机绝对路径。Windows 用 `powershell.exe` 启动 `scripts/run_mcp.ps1`。macOS 和 Linux 用 `bash` 启动 `scripts/run_mcp.sh`。`integrations/mcp.windows.json`、`mcp.macos.json`、`mcp.linux.json` 保留 `__PROJECT_ROOT__`，用来看各系统的命令形状。把 `mcp.json` 里的 `linkeemem` 段合并进智能体的 MCP 配置。模型三项可以留空。数据范围只用 `LINKEE_PROFILE`，默认 `shared`。

### 启动

本地 stdio MCP 由 MCP 客户端按上面的配置启动，通过标准输入输出通信，不需要手动运行。在终端里手动执行时，进程会等待协议消息，不会打开网页：

```bash
uv run --locked python scripts/run_mcp.py
```

HTTP 服务在项目目录直接启动：

```bash
uv run --locked python scripts/run_http.py
```

默认 MCP 地址为 `http://127.0.0.1:8765/mcp`，这是 MCP 接口，不是网页管理界面。首次启动会自动生成令牌，具体认证配置见下方「云端」。按 `Ctrl+C` 停止服务。

## 接入

WorkBuddy：打开「连接器 → 自定义连接器 → 配置 MCP」，把 `linkeemem` 这段加进 `%USERPROFILE%\.workbuddy\mcp.json` 的 `mcpServers`。保存后完全退出并重启，在列表里点「信任」。编辑的是 `mcp.json`，不是 `.mcp.json`。

OpenClaw、DSH、Codex 使用各自的 MCP 配置，粘贴同一段。同一台机器上的智能体指向同一个启动脚本：Windows 是 `scripts/run_mcp.ps1`，macOS 和 Linux 是 `scripts/run_mcp.sh`。

再把 `skills/linkeemem/SKILL.md` 放进智能体的技能目录。智能体才会在回答前检索、遇到可保留内容时写入，并在多步骤任务结束后把过程收成待评测的经验。

## 云端

云端是同一个进程上的 HTTP 入口，工具和数据与本地 stdio 相同。服务器只跑一个进程，连上来的智能体共用这一份 `data/`，也共用内存里的经验生成轮次。

在服务器上安装依赖后直接启动。未设置令牌时，首次启动会自动生成随机令牌，保存到项目的 `data/http/mcp_token`，后续启动复用。默认只监听本机，由反向代理提供 HTTPS：

```bash
export LINKEE_HTTP_HOST=127.0.0.1
export LINKEE_HTTP_PORT=8765
export LINKEE_LLM_BASE_URL=https://example.com/v1
export LINKEE_LLM_API_KEY=
export LINKEE_LLM_MODEL=
bash scripts/run_http.sh
```

启动日志会显示令牌文件路径，不打印令牌正文。读取文件内容后，将其填入客户端的 `Authorization: Bearer <令牌>`。可用 `LINKEE_MCP_TOKEN_FILE` 指定保存路径；显式设置 `LINKEE_MCP_TOKEN` 时优先使用环境变量（至少 16 个字符），不修改令牌文件。默认文件位于已被 Git 忽略的 `data/` 下。令牌文件损坏时启动会报错，不会自动更换已有令牌。

Windows 上对应的入口是 `scripts/run_http.ps1`。监听地址打印在标准错误上，形式是 `http://127.0.0.1:8765/mcp`。

Caddy 示例：

```text
mem.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

如果浏览器会从别的站点调用，把该站点的 Origin 放进 `LINKEE_HTTP_ALLOWED_ORIGINS`，多个值用逗号分开。`localhost`、`127.0.0.1` 和 `::1` 默认允许。没有 Origin 的本地客户端不受这项限制。请求必须带 `Authorization: Bearer <令牌>`。

支持远程 MCP 的智能体使用 `integrations/mcp.remote.example.json` 这一段，把地址换成服务器的 HTTPS 地址，把令牌换成服务器实际使用的令牌。令牌使用服务端环境变量或令牌文件中的值，放在每个开发者自己的 MCP 配置里，不要写进仓库。

上面这一把令牌就是正常的 MCP 接入。本地 stdio 和云端 HTTP 都这样用，接入方读写同一份库，不经过管理平台。团队管理是企业增强：需要按人、按团队隔离时，再设置 `LINKEE_AUTH_PUBLIC_KEY_FILE` 和 `LINKEE_ADMIN_TOKEN`。设置之后，云端 `/mcp` 只接受管理平台签发的令牌，`/admin` 只给管理平台调用，不要挂到公网主机名上。本地 stdio 不读取这两项。

管理平台是单独的 LinkeeMemAdmin 仓库。它启动后在自己的 `data/keys/public.pem` 生成公钥，把这个路径填进 `LINKEE_AUTH_PUBLIC_KEY_FILE`，再在它控制台的「记忆服务连接」页填这里的地址和 `LINKEE_ADMIN_TOKEN`。团队、成员、令牌签发和待评测经验都在管理平台上操作，详见它的 README。

只接受本地启动命令的智能体，在本机运行一个转发程序，把 stdio 转到这个 HTTPS 地址。记忆仍然只在服务器上。云端同样要把 `skills/linkeemem/SKILL.md` 放进智能体的技能目录。

## 记忆里有什么

五块都在同一份 `data/memory` 里，默认 profile 是 `shared`：

| 内容 | 写入 | 检索 | 位置 |
| --- | --- | --- | --- |
| 记忆条目：事实、偏好、决定、流程、摘要 | `memory_save` | `memory_recall` | `storage/shared/memory.db` |
| 经验：技能形式的 SKILL.md，`status=pending` | `evolution_ingest` 或 `evolution_run` 生成后写入 | `memory_recall`，`kind` 为 `experience` | 同上 |
| 文档 | `kb_add_text`、`kb_add_file`、`kb_add_path` | `kb_search` | `storage/shared/chroma` |
| 表格 | `db_import_csv`、`db_import_records`、`db_import_path` | `db_list_tables`、`db_query_sql`、`db_query_nl` | `storage/shared/demo.db` |
| 图谱 | `graph_upsert_triples`、`graph_add_triples_from_text` | `graph_search_entities`，再 `graph_neighbors` 或 `graph_traverse` | `storage/shared/graph.json` |

没配模型时，服务不会在后台监听对话，智能体加载 `skills/linkeemem/SKILL.md` 后自己调用工具。配了模型后，同一个进程会在空闲后沉淀：对话凑满轮次就生成经验，新写入的文档、表格和图谱会抽出事实放进记忆条目。一次检索仍要按问题分别调用，`memory_recall` 只查记忆条目和已经生成的经验。

`memory_save` 的 `kind` 可以是 `fact`、`preference`、`decision`、`workflow`、`summary`、`experience`、`skill`。多人记录收成团队记忆时，先 `memory_rollup`，再 `memory_rollup_commit`，结果写入 `layer=team`。

经验默认在同一 `sessionKey` 满 3 轮或 16000 字，并且空闲满 60 秒后生成。`dream_configure` 可以改 `idleSeconds`、`accumulateRounds`、`accumulateMaxChars`、`intervalSeconds` 和 `enabled`，改动写在 `data/evolution/evolution.sqlite`，重启后仍有效。首次启动时，空闲秒数和检查间隔也可以用 `LINKEE_DREAM_IDLE_SECONDS`、`LINKEE_DREAM_INTERVAL_SECONDS` 指定。服务没配模型时，`evolution_ingest` 返回 `needsModel` 和 `prompt`，智能体用自己的模型只输出 JSON，再调用 `evolution_continue`。要立刻生成就调用 `evolution_run`。评测通过前，经验留在记忆里，还不能当作可直接使用的技能。

常用语用 `shortcut_list`、`shortcut_create`、`shortcut_update`、`shortcut_delete`，写在 `data/evolution/evolution.sqlite`。`evolution_status` 查看 profile、经验是否写入同一份记忆、常用语数，以及模型是否已配置。

模型出错时，记忆的读写不受影响，只是经验和事实暂时生成不了：

- 单次模型请求最多等 `LINKEE_LLM_TIMEOUT` 秒（默认 60）。超时、断线和非 JSON 的响应都算模型出错，`evolution_run` 返回 `outcome: skip` 和原因，不会报错中断。
- 后台沉淀遇到限流（429）、超时或服务端错误时，这段对话或材料放回队列，下一轮检查再试，最多 3 次，之后放弃。请求本身有误（如 400、401）不重试。
- 进程在生成途中退出时，已领走的对话不会丢：30 分钟后自动放回队列，也不会再挡住这段对话的 `evolution_run`。
- `evolution_status` 的 `lastModelError` 是最近一次失败的时间和原因，下一次成功后清空。

### 新旧与去重

- 时间：召回结果带两个时间，都是 UTC。`createdAt` 是写入时间；`occurredAt` 是事件发生的时间，`memory_save` 传 `occurredAt`（ISO 8601，不带时区按 UTC）时以它为准，不传时等于写入时间。内容矛盾时以 `occurredAt` 较新的为准。旧库启动时自动补上这一列，旧记录取写入时间。
- 替换：`memory_save` 带 `supersedes` 填旧记录 id 时，新记录写入，旧记录转为已替换，不再被召回，`memory_get` 仍能查到。只能替换同一个 `person`、同一 `layer` 的有效记录，否则拒绝且不写入。
- 去重：同一个 `person`、`kind`、`scope`、`layer` 下，内容在忽略大小写、空白和末尾标点后完全相同时，不再写入，返回已有记录的 `id` 并带 `deduplicated: true`。不同的人说同一句话各自保留。显式传了 `occurredAt` 时，发生时间也要相同才算重复，同一句话在不同时间说过就各存一条。设 `LINKEE_MEMORY_DEDUP=0` 关闭。
- 导入历史对话：`memory_import_conversation` 把一段已有的对话按轮写入，每轮一条，内容前加说话人，带 `sessionKey` 和 `occurredAt`（整段给一个，或每轮各给一个）。一次最多 100 轮，约 10 秒；先检查全部轮次再写，有一轮格式不对就一条都不写。不触发经验生成。重复导入同一段不会多存。

### 召回

`memory_recall` 有两路，配了向量服务时两路合并：

- 关键词：SQLite FTS5。中文不按空格切，按相邻两个字配对，“王五什么时候去健身”能找到“王五每周三下午去健身房”。查询里至少 20% 的词出现在一条记忆中才算命中（`LINKEE_RECALL_MIN_COVERAGE`，0 到 1，默认 0.2）。
- 向量：配了向量服务后启用，能找到换了说法的内容，“李四爱喝什么茶”能找到“李四喜欢喝绿茶”。余弦相似度达到 0.4 才算命中（`LINKEE_RECALL_MIN_SIMILARITY`，默认 0.4；不同模型的分数分布不同，换模型后可按实际情况调）。
- 合并：两路各自排序，再按排名做倒数排名融合（RRF），两路都排第一的记忆 `score` 为 1，只被一路找到的也能排上来。没配向量服务，或这一次向量请求失败、超时，就只用关键词，结果和不配一样。

两路都没命中时返回空列表，不凑数。

- 排序：先按相关度，相同时 `occurredAt` 较新的在前。`score` 在 0 到 1 之间，只用于同一次结果内比较。
- 条数：最多返回 `top_k` 条（默认 8，范围 1 到 100），各 scope 一起排。还有更多匹配的记忆时返回 `hasMore: true`，可以换查询词或加过滤条件再查。`top_k` 不会让调用失败：超过 100 按 100 条，小于 1 按 1 条，数字字符串和小数读成整数，不是数字时用默认值。返回里的 `topK` 是实际使用的条数，调整过时另带 `note` 说明。
- 过滤：`person`、`layer` 在库里先过滤，两路都只在过滤后的记忆里找，再取前 `top_k` 条。
- 按人授权：打开团队令牌后，每个人能看的范围（团队记忆、本人的、被授权看的）同样在库里先过滤。别人新写的记忆不会把本人的挤出结果，`top_k` 数的也都是这个人能看到的。
- 经验转正：评测通过的经验进入团队记忆后，所有人都能召回，按 `layer=team` 也能查到。

#### 配置向量模型

向量这一路默认关闭。三种选法，在 `.env` 里填（`.env.example` 里已有这几项，去掉注释即可；MCP 配置的 `env` 里有同名项时以它为准），改完重启服务：

| 想要 | 怎么配 | 特点 |
|---|---|---|
| 不用向量（默认） | 什么都不填 | 只按关键词召回，没有额外开销 |
| 用向量服务 | `LINKEE__EMBEDDING__API_BASE`、`API_KEY`、`MODEL` | 模型选择多，不占本机 CPU；要能访问服务，多数要密钥 |
| 用本地模型 | `LINKEE__EMBEDDING__PROVIDER=local_onnx` 和 `LINKEE__EMBEDDING__MODEL=模型目录` | 不联网、不用密钥；首次调用要等 1 到 3 秒加载模型，之后常驻内存 |

**向量服务**：任何兼容 OpenAI `/v1/embeddings` 接口的服务都可以，例如 OpenAI、硅基流动、智谱，或本地部署的 TEI、Ollama。

- `LINKEE__EMBEDDING__API_BASE`：服务地址，例如 `https://api.siliconflow.cn/v1`。
- `LINKEE__EMBEDDING__API_KEY`：密钥。本地服务不需要可以不填。
- `LINKEE__EMBEDDING__MODEL`：模型名。中文建议 `BAAI/bge-m3` 或 `BAAI/bge-large-zh-v1.5`。

**本地模型**：`LINKEE__EMBEDDING__MODEL` 填一个目录，里面放 `model.onnx`（或 `model_quantized.onnx`）和 `tokenizer.json`，例如从 Hugging Face 下载的 BGE、MiniLM 的 ONNX 版本。模型要支持中文，换了说法的中文句子才分得出来。用到的 onnxruntime 和 tokenizers 随 chromadb 一起安装，不用另外装。模型在服务进程里用 CPU 计算，知识库检索也用它。模型目录放在仓库之外，不要提交。

记忆的向量只认这几项，不会借用 `LINKEE_LLM_*` 的地址和密钥。

- 配错了不影响使用：目录不存在、缺文件或名字拼错时，日志里记一条原因（`memory_embedding_unavailable` 或 `memory_embedding_unknown_provider`），记忆照常按关键词召回，改好配置重启即可。
- 确认有没有开：`uv run --locked python scripts/backfill_memory_vectors.py --status`，开了会显示模型名和已有向量的条数，没开会提示怎么配置。
- 写入不被拖住：记忆先存下，再算向量。失败或超过 `LINKEE_MEMORY_EMBED_TIMEOUT` 秒（默认 5）时，这条记忆照样保存、照样能按关键词找到，只是暂时没有向量。召回时同样受这个时限约束。
- 补向量：给已有的库启用向量、换了模型，或向量服务曾经中断过，运行 `uv run --locked python scripts/backfill_memory_vectors.py` 补上（同样读取 `.env`）。`--status` 只看还缺多少条。中途失败会停下并报错，再运行一次从断点继续。换模型后旧模型的向量不再参与比较，补完即被替换。
- 规模：向量在库里逐条比对，1 万条记忆约 0.2 秒，适合几万条以内。

旧库首次启动时自动补列、建索引、建向量表，不需要手动迁移。所用 SQLite 不带 FTS5 时，关键词一路退回逐条比对，结果相同，只是记忆多了会慢。

### 事件记忆

事件记忆把成段的带时间的记录整理成事件库，可以按事件检索，也可以按订单号、时间段查看一件事情的经过。实现在 `src/linkeemem/events/`，其中引擎部分以 Apache-2.0 授权，来源声明见该目录下的 `LICENSE` 和 `NOTICE`。

这部分默认关闭：智能体看不到对应的工具，其他功能不受影响。在 `.env` 里设 `LINKEE_EVENT_TOOLS=1` 后，多出 5 个工具：

| 工具 | 作用 |
| --- | --- |
| `event_add` | 把带时间的记录写进事件库 |
| `event_build` / `event_status` | 构建事件库，查看进度。只归并不调用模型，几秒完成；完整构建再用模型写出标题、摘要和长期记忆 |
| `event_search` | 按意思检索事件，适合问一段经历的先后经过、一件事的来龙去脉。不调用模型；只归并的库返回事件里的原始记录 |
| `event_read` | 按订单号、时间段、实体浏览 |

事件记忆默认用与向量召回同一个嵌入模型（`LINKEE__EMBEDDING__*`），所以要先配好向量召回；`LINKEE_EVENT_EMBED_*` 可以只给事件记忆换一个。完整构建沿用 `LINKEE_LLM_*`，需要模型支持函数调用和 JSON Schema 结构化输出；不配置生成用的模型时只做归并，写入、归并、检索全程不调用模型。

开关打开后，智能体不必为了事件去挑工具：`memory_recall` 自己判断，问一段经过、带着单号，或者记忆条目里一条都没查到时，才另外查事件库，结果放在返回的 `events` 里；其余问题只查记忆条目，与原来一样。`LINKEE_EVENT_ROUTE` 可以改成每次都带（`always`）或者不带（`off`）。带着令牌的调用不会自动带事件。

单个事实、偏好和对话仍然用 `memory_save`、`memory_import_conversation` 和 `memory_recall`。实测中，配好向量召回后它们与事件记忆答对的题数不相上下；事件记忆的长处在时序和事件经过类的问题上，以及按订单号查看经过。数据见 [docs/事件记忆.md](docs/事件记忆.md)。

不打开工具也能用：`scripts/event_demo.py --direct-baseline` 用一份合成样例，把“原始记录直接写进记忆再召回”和“整理成事件库再检索”两条路并排演示。

## 备份与重置

`scripts/data_admin.py` 处理记忆库（`LINKEE_DATA_ROOT`）和经验库（`SKILL_EVOLUTION_DATA_DIR`），不碰 `data/http` 下的令牌：

```bash
python scripts/data_admin.py backup --label before-demo   # 备份到 data/backups/<时间>-before-demo
python scripts/data_admin.py list
python scripts/data_admin.py restore data/backups/<目录> --yes
python scripts/data_admin.py reset --yes                   # 清空
python scripts/data_admin.py reset --seed scripts/seed_example.json --yes   # 清空后灌入初始数据
```

- `restore` 和 `reset` 先自动备份当前数据，可以用 `restore` 撤回；不加 `--yes` 不会执行。
- `restore` 和 `reset` 前先停掉智能体或 HTTP 服务。`backup` 可以在服务运行时做，数据库用 SQLite 在线备份，不会拷到写了一半的状态。
- 初始数据的格式见 `scripts/seed_example.json`：`memories` 逐条走 `memory_save`，`conversations` 走 `memory_import_conversation`，和智能体写入的数据一样建索引。
- 备份目录默认是 `data/backups`，可用 `LINKEE_BACKUP_DIR` 改。

## 交给别人

把整个 `LinKeeMem` 目录打包。不要带 `.venv/`、`data/` 和 `.env`：`.env` 里有模型密钥和令牌，`data/` 里有记忆和 `data/http/mcp_token`。对方按上面的安装步骤在自己的机器上安装依赖，从 `.env.example` 复制出自己的 `.env`，再运行 `scripts/render_mcp_config.py`，把生成的配置接进自己的智能体。

## 验证

```bash
python -m unittest discover -s tests -v
```

这组测试不访问模型。其中 `tests/test_recall_regression.py` 是一组固定的中文召回用例，改了召回逻辑后它失败，说明用户看到的结果变了。

### 压测

`scripts/stress_memory.py` 在临时目录里跑，不碰 `data/`：

```bash
python scripts/stress_memory.py long --ops 6000      # 单进程连续写、查、删，按每 500 次报告耗时，看会不会越用越慢
python scripts/stress_memory.py procs --procs 8 --writes 100   # 多个进程同时写同一个库，报告出错、丢失和最慢一次
```

### 排查变慢

每次存储调用都会计时，分成 `setup`（读取配置和工具列表）、`operation`（打开或关闭操作）、`assemble`（装配存储）、`call`（执行）、`close`（关闭存储）几个阶段。超过 `LINKEE_SLOW_MS`（默认 1000 毫秒）的调用会在标准错误打印一行 `[linkeemem slow]`。设置 `LINKEE_TIMING_FILE` 后，每次调用都追加一行 JSON 到这个文件，可以事后统计哪个阶段随数据量增长。记录里只有工具名、返回条数和耗时，不含记忆内容。

### 升级 MCP SDK

本地 stdio 和远程 `/mcp` 使用同一套 MCP SDK 适配逻辑，支持 `2026-07-28` 和旧版握手客户端。远程客户端的 `Accept` 应同时包含 `application/json` 和 `text/event-stream`，普通工具调用返回 JSON。

升级时，先在 `pyproject.toml` 更新 `mcp` 的固定版本，再重新安装项目并运行验证命令。发布前，用新版和旧版客户端验证工具列表、记忆写入与召回，并检查远程 Bearer 鉴权和调用者归属。若 SDK 的 Python 接口发生变化，在 `src/linkeemem/mcp_adapter.py` 调整接口映射。若需回滚，恢复上一个已验证的 SDK 版本并重新安装。若升级同时修改了适配代码，部署上一个已验证的项目版本。

仓库内部分组件采用 Apache-2.0，许可证文件随目录提供。
