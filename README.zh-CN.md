<p align="center">
  <img src="docs/assets/logo.png" alt="众忆 LinkeeMem" width="150">
</p>

<h1 align="center">众忆 LinkeeMem</h1>

<p align="center">灵玑（Linkee OS）的记忆能力组件 · 面向多智能体的共享记忆引擎</p>

<p align="center">
  配套管理平台：<a href="https://github.com/TongmingLAIC/LinkeeMemAdmin">LinkeeMemAdmin</a> · 团队、成员、访问令牌与记忆治理（企业团队使用时配置）
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <a href="#overview">是什么</a> · <a href="#architecture">架构</a> · <a href="#memory">记忆里有什么</a> · <a href="#quick-start">快速开始</a> · <a href="#connect">接入智能体</a> · <a href="#recall">召回</a> · <a href="#cloud">云端与团队</a> · <a href="#operations">运维</a> · <a href="#contributing">参与项目</a> · <a href="#contributors">贡献者</a> · <a href="#licensing">开源与商业授权</a> · <a href="#acknowledgements">致谢</a> · <a href="#about">关于我们</a>
</p>

<a id="overview"></a>

## LinkeeMem 是什么

**LinkeeMem（中文名「众忆」）是[灵玑（Linkee OS）](https://linkee.tlaic.ac.cn/)的核心记忆能力组件：一份供多个智能体共同读写的共享记忆，以 MCP 服务的形式提供。** WorkBuddy、OpenClaw、DSH、Codex 以及其他能接入 MCP 的智能体，连接的是同一个服务、同一份数据。操作系统和灵玑原生的应用（例如 [KeeCo](https://github.com/TongmingLAIC/KeeCo)）同样作为 MCP 客户端接入。

这份记忆包括记忆条目、文档、表格、图谱，以及从任务里收出来的经验。经验正文仍是 SKILL.md，评测通过前以待评测状态存在。换一个智能体，不用把背景再讲一遍。

- **一份记忆，多处接入。** 本地 stdio 和云端 HTTP 两种入口使用同一份数据和同一套记忆工具，读取服务器路径的少数工具只在本地 stdio 提供（见[云端与团队](#cloud)）。同一台机器上的智能体共用一个项目目录，同一个团队的智能体共用一台服务器。
- **不配模型也能用。** 记忆条目、文档、表格、图谱的写入和检索都不需要模型。配上模型后，服务在空闲时把对话收成经验、从新写入的资料里抽出事实。进这一步的是用正文和记录写入的资料；从本机文件上传的只留上传记录，见[云端与团队](#cloud)。
- **记忆转化成经验。** 一段多步骤任务的对话可以沉淀为可复用的经验，评测通过后成为技能。这部分能力由中兴提供，见[致谢](#acknowledgements)。
- **团队管理有配套的管理平台。** 个人自用只需要 LinkeeMem；企业团队使用时，另起 [LinkeeMemAdmin](https://github.com/TongmingLAIC/LinkeeMemAdmin) 管理平台，负责登记团队、成员和接入端，签发和吊销访问令牌，划分按人、按团队的记忆隔离，审核团队提案、经验与成员登录查看自己的记忆。管理平台是独立的仓库，通过 LinkeeMem 的 `/admin` 接口工作，见[云端与团队](#cloud)。

<a id="architecture"></a>

## 架构

```text
 agents  (WorkBuddy, OpenClaw, DSH, Codex, operating systems, Linkee-native apps)
    |  MCP
    +-- local stdio   scripts/run_mcp.ps1 (Windows) or scripts/run_mcp.sh (macOS, Linux)
    +-- cloud HTTP    POST /mcp over HTTPS, bearer token, optional team tokens
                            |
                            v
 tools             server.py - auth.py - memory_port.py
                   memory, documents, tables, graph, experience and shortcut tools;
                   roles, per-person visibility, one store shared by every agent
                            |
          +-----------------+---------------------+
          v                 v                     v
 experience          storage engine        background jobs
 evolution/          engine/              evolution/pipeline.py
 summary, decision,  memory - kb - db -   experiences from conversations,
 experience,         graph - skills -     facts from new materials
 shortcuts           ingest - hooks
                            |
                            v
 data/               SQLite, Chroma and JSON files; one tree per profile
```

| 层 | 位置 | 职责 |
| --- | --- | --- |
| 入口 | `scripts/run_mcp.*`、`scripts/run_http.*`、`http_transport.py`、`mcp_adapter.py` | 本地 stdio 和云端 HTTP 入口，令牌、Origin 和会话，MCP 协议适配 |
| 工具 | `server.py`、`auth.py`、`memory_port.py`、`paths.py` | 对智能体暴露的工具，团队令牌、角色范围和按人的可见范围，进程内读写同一份存储 |
| 经验沉淀 | `evolution/` | 摘要、决策、经验和常用语的生成，后台空闲沉淀 |
| 存储引擎 | `engine/` | 记忆条目、文档、表格、图谱和技能的存储与检索，工作区的版本治理。部分实现来自 DataMind |
| 智能体约定 | `skills/linkeemem/SKILL.md` | 智能体加载后按约定检索、写入和沉淀经验 |

开发资料：[开发者同步说明](docs/开发者同步说明.md) · [操作系统对接说明](docs/操作系统对接说明.md) · [开发与排查](docs/开发与排查.md) · [文档索引](docs/README.md)

<a id="memory"></a>

## 记忆里有什么

五块内容都在同一份 `data/memory` 里，默认 profile 是 `shared`。开启团队令牌后，每个团队各用一份，下表里的 `storage/shared/` 换成 `storage/<团队标识>/`。

| 内容 | 写入 | 检索 | 位置 |
| --- | --- | --- | --- |
| 记忆条目：事实、偏好、决定、流程、摘要 | `memory_save`、`memory_save_batch` | `memory_recall`；最近的偏好和决定用 `memory_brief` | `storage/shared/memory.db` |
| 经验：技能形式的 SKILL.md，`status=pending` | `evolution_ingest` 或 `evolution_run` 生成后写入 | `memory_recall`，`kind` 为 `experience` | 同上 |
| 文档 | `kb_add_text`；`kb_add_file`、`kb_add_path`（仅本地 stdio） | `kb_search` | `storage/shared/chroma` |
| 表格 | `db_import_records`、`db_import_path` | `db_list_tables`、`db_describe_table`、`db_query_sql` | `storage/shared/demo.db` |
| 图谱 | `graph_upsert_triples`、`graph_replace_source` | `graph_search_entities`，再 `graph_neighbors` 或 `graph_traverse` | `storage/shared/graph.json` |

工具按前缀分组：

| 前缀 | 作用 |
| --- | --- |
| `memory_*` | 记忆条目和经验：写入、批量写入、导入对话、读取、召回、取最近的偏好和决定、替换、遗忘，以及把多人的记忆收成团队记忆 |
| `evolution_*`、`dream_*`、`shortcut_*` | 经验沉淀：提交对话、立即生成、把提示词交回智能体的模型作答、查看状态；沉淀时机；常用语 |
| `kb_*` | 文档的写入、检索和管理 |
| `db_*` | 表格的导入、查询和删除 |
| `graph_*` | 图谱的写入、检索和溯源 |
| `skill_*` | 知识型技能的检索和读写 |
| `operation_*`、`workspace_*`、`build_*`、`raw_file_read` | 操作上下文，工作区版本的发布、回滚、保留和清理，构建；其中 `raw_file_read`、`workspace_inspect`、`workspace_prepare`、`workspace_publish`、`build_start`、`build_export` 仅本地 stdio |

几个约定：

- `memory_save` 的 `kind` 可以是 `fact`、`preference`、`decision`、`workflow`、`summary`、`experience`、`skill`。团队汇总只接收团队层或已审批的来源。先用 `memory_rollup` 获取候选，再将返回的 `rollupId` 和每项的来源编号 `sources` 交给 `memory_rollup_commit`。
- 团队记忆可以只面向某些人或某些小组：元数据 `audience` 写 `{"persons": [...], "groups": [...]}`，两组都为空表示全团队；成员令牌里的 `groups` 声明（由管理平台按小组成员写入）决定能看到哪些小组的记忆，管理员和 `team_bot` 看全部。一条已通过的团队记忆对不同的人有不同但都成立的解读时，成员用 `memory_perspective` 并列写下自己的视角（不改正文、不隐藏这条记忆，召回结果的 `perspectives` 会带上），管理员在管理端合并进正文或忽略；成员用 `memory_confirm` 确认符合自己的经历，多人确认数（`confirmCount`）展示给审核人；`memory_flag` 仍用于内容确实不对或过时的情况。
- 会话偏好默认核对用户原话（`LINKEE_DREAM_PREFERENCES=strict`），设为 `legacy` 可恢复旧规则，`off` 关闭抽取。新经验需要任务重复出现。个人模式可在记忆详情评测经验。见[升级说明](docs/升级说明.md)。
- PDF 默认在本机解析。仅在允许向外部服务提交文件时设置 `LINKEE_MINERU=auto` 或 `on`。团队配额在保存库设置后生效。`memory_brief` 支持分区和字数预算，`shortcut_invoke` 返回常用语并记录使用次数。
- 后台默认在同一段任务（同一个 `sessionKey`）调用一次 `evolution_ingest`、并且空闲满 60 秒后开始沉淀；每次调用算一轮，要攒几轮再生成可以用 `dream_configure` 调高，改动重启后仍有效。后台沉淀关闭时，`evolution_ingest` 只保存原始记录并在返回里说明。服务没配模型时，`evolution_ingest` 返回 `needsModel` 和 `prompt`，由智能体用自己的模型作答，再调用 `evolution_continue` 交回。要立刻生成就调用 `evolution_run`，之前排队的轮次会和这次提交的一起处理。评测通过前，经验还不能当作可直接使用的技能。通过后它进入团队层，并写进团队的技能库，`skill_search` 能找到；管理平台上可以取消这一步。原作者修订一条已通过的经验时，旧版归档、它的技能撤下，新版重新评测。后台还会定期整理已有记忆（不需要模型）：过期的按 `validTo` 归档，同组完全重复的只留最新，个人层高度相近的合并成最新那条，归档记录保留正文并记下 `consolidatedInto`；团队层的近似条目、待审和被标记的团队记忆不自动合并。整理用 `dream_configure` 的 `consolidateEnabled` 开关。
- 常用语用 `shortcut_list`、`shortcut_create`、`shortcut_update`、`shortcut_delete` 管理，单独存在 `data/evolution/evolution.sqlite`。
- 模型出错时记忆的读写不受影响，只是经验和事实暂时生成不了。超时、限流和服务端错误会放回队列重试，最多 3 次；`evolution_status` 的 `lastModelError` 记录最近一次失败的时间和原因。

<a id="quick-start"></a>

## 快速开始

需要 Python 3.11 或更高版本，推荐用 [uv](https://docs.astral.sh/uv/) 管理。项目不需要 Node.js。已装好 uv 时，在项目目录执行：

```bash
uv sync --locked
cp .env.example .env          # Windows PowerShell：Copy-Item .env.example .env
uv run --locked python scripts/render_mcp_config.py
```

### 安装 uv

WSL、Linux 或 macOS：

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
```

Windows PowerShell：

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

安装后重新打开终端，让安装器配置的 PATH 生效。

### 安装依赖

```bash
uv sync --locked
uv pip check
```

uv 会自动准备 `.python-version` 指定的 Python 和项目内的 `.venv/`。不用 uv 时，用 Python 3.11 或更高版本自己建虚拟环境，再执行 `pip install -e .`。下文的 `uv run --locked python ...` 在这种情况下换成 `.venv` 里的 `python`。

### 配置

把 `.env.example` 复制为 `.env`。HTTP 和 stdio 入口启动时都会自动加载它，不依赖启动工作目录。真实 `.env` 已被 Git 忽略，不要提交密钥。已有进程环境变量优先于 `.env`，包括空字符串；如果 MCP 配置的 `env` 里有同名的默认值或空值，请移除这些项。修改配置后需要重启服务。

经验生成用的模型：

- `LINKEE_LLM_BASE_URL`
- `LINKEE_LLM_API_KEY`
- `LINKEE_LLM_MODEL`

这三项留空时，记忆的读写仍然可用，经验生成把提示词交回当前智能体。三项都填上之后，服务在进程里自己请求模型，并在空闲后后台沉淀。

`LINKEE_LLM_EXTRA_BODY` 用来给每次模型请求补上同样的字段，值是一个 JSON 对象。模型服务需要标准请求以外的参数时在这里配置，写法见 `.env.example`。

在当前机器上生成 MCP 配置：

```bash
uv run --locked python scripts/render_mcp_config.py
```

首次生成的 `integrations/mcp.json` 包含本机绝对路径，默认使用精简工具档。再次运行会保留这份文件，只刷新 `integrations/` 中带 `__PROJECT_ROOT__` 的三份平台模板。移动仓库后，请更新客户端中的路径，或先备份并重命名本地配置再重新生成。Windows 用 PowerShell 启动 `scripts/run_mcp.ps1`，macOS 和 Linux 用 Bash 启动 `scripts/run_mcp.sh`。`LINKEE_PROFILE` 选择记忆库，默认 `shared`。

<a id="core-preview"></a>

### 核心引擎

核心引擎是默认后端（`LINKEE_CORE=core`，不设该变量时也走核心）。升级后重启并刷新 MCP 工具清单。共支持 35 个工具，实际可见范围取决于权限和配置。新配置和 HTTP 入口默认使用精简档，只列 18 个日常工具，其余工具按名字仍可调用，也可以用 `tool_search` 按关键词查出任意可用工具及完整参数。只写入的 ingestor 角色使用单独的导入精简清单。

- 用 `records_ingest` 导入记录，用 `memory_import_conversation` 或 `evolution_ingest` 导入对话。把回执中的片段 id 作为 `evidence` 传给 `memory_save` 或 `memory_save_batch`。用 `memory_get` 按 id 核对，用 `memory_forget` 归档。
- 调用 `memory_recall` 时传 `{"query":"周报格式","budget":1200}`，查阅结论、原文片段和可见出处。只想核对原文时用 `records_search`。
- 记录里带订单号、运单号这类单号时，同一件事的片段归成一个事件。已知单号就调用 `event_read`，传 `{"key":"JD7701"}`，按时间列出经过；也可按事件 `id` 或时间段 `between` 读取。`memory_recall` 和 `records_search` 的 `include` 带 `events` 时，会附上相关的经过，不占 `top_k` 的名额。
- 看不懂项目缩写或别名时调用 `term_lookup`，传 `{"text":"使用 WMS"}` 查标准词和释义，传 `{"list":true}` 浏览当前项目的术语。术语表存在核心库里，通过 `/admin/terms` 系列接口维护；术语保存后，已有记忆和片段都能用标准词或别名查到。
- 暂停任务时调用 `session_checkpoint`，传 `{"session_key":"weekly","note":"核对新版模板"}`。回到同一项目后，向 `memory_brief` 传 `{"session_key":"weekly"}`。简报默认列出团队、个人和会话三区，可用 `sections` 选择需要的分区。

- 经验沉淀支持两种方式。`evolution_ingest` 按 `sessionKey` 保存对话原话：配置了模型时由服务线程在后台提炼经验；没配置时返回 `needsModel` 和提示词，由宿主模型作答后用 `evolution_continue` 提交。在 `evolution_ingest` 里传 `run=true` 可立即提炼；`evolution_status` 查看进度和后台沉淀状态（`dream` 字段）。`dream_configure` 在个人实例中配置后台模型。
- 用 `conflict_list` 查看冲突单、`conflict_resolve` 裁决，用 `memory_forget_topic` 先预览再按主题归档，用 `memory_share` 把本人的有效记忆提交团队共享。后台整理线程随服务运行；管理员通过 `/admin/tidy`、`/admin/conflicts`、`/admin/shares`、`/admin/departures` 管理整理单、冲突、共享和离职处置。
- 团队公共资料：文档用 `kb_add_text`、`kb_add_upload`（base64 内容上传，支持文本、Markdown、PDF、Word、Excel）或本地的 `kb_add_file` 写入，`kb_search` 检索，`kb_list_documents` 列出（`count` 是文档数、`chunks` 是片段总数）；表格用 `db_import_records` 导入或用 `db_import_upload` 上传 CSV/TSV/Excel，`db_list_tables` 列表（传 `table` 看列和行数），再用 `db_query_sql` 查询；图谱用 `graph_upsert_triples` 写入，`graph_schema`、`graph_search_entities` 定位实体，`graph_walk` 查邻边（传 `entity`、`direction`）或按跳数遍历（传 `start`、`max_hops`）。`kb_add_path`、`workspace_*`、`build_*` 等按路径读文件的旧工具在核心模式下返回说明 `note`；已并入其他工具的旧名（`kb_count`、`db_describe_table`、`dream_status`、`evolution_run`、`graph_neighbors`、`graph_traverse`、`shortcut_*`）也返回 `note`，提示换用新工具。

首次写入旧库前会备份并将 `core.db` 升至 v7。管理平台已适配核心引擎：概览、记忆、知识库、表格、图谱、整理、冲突、离职、共享和设置页面可用；旧版经验、素材、记录、事件管理接口返回 400，并提示改用对应工具。旧引擎（`LINKEE_CORE=legacy`）仅保留用于读取旧的 `memory.db`。迁移单个库用 `uv run --locked python scripts/migrate_core.py --library <库名>`，会先备份旧库，再把记忆、原话片段、文档块和图谱边映射进 `core.db` 并按 id 对账；迁完后旧库改名为 `memory.db.migrated`。详见[升级说明](docs/升级说明.md)。

### 启动

本地 stdio MCP 由 MCP 客户端按上面的配置启动，通过标准输入输出通信，不需要手动运行。进程启动后会顺带打开一个只监听本机的内置页面，默认在 `http://127.0.0.1:8766/`，地址写在启动日志里。在终端里手动执行时，进程会等待协议消息：

```bash
uv run --locked python scripts/run_mcp.py
```

HTTP 服务在项目目录直接启动：

```bash
uv run --locked python scripts/run_http.py
```

默认 MCP 地址是 `http://127.0.0.1:8765/mcp`，这是 MCP 接口。浏览器打开 `http://127.0.0.1:8765/` 是内置页面。首次启动会自动生成令牌，认证方式见[云端与团队](#cloud)。按 `Ctrl+C` 停止服务。

### 内置页面

两个入口都带一个不需要构建的页面，用来看一个库里都有什么：记忆按类型、层、成员和时间的分布，以及常用语、知识库、数据表、图谱和技能。图谱页有一张可以收起的全图，点一个实体看它连着什么，滚轮缩放、拖动平移。打开后粘贴一次令牌，令牌只留在当前标签页里。个人模式填共享令牌；团队模式填管理令牌，再选库。

团队模式下还有一组 `/member/*` 只读接口（`me`、`overview`、`memories`、`memory`），给管理平台的成员登录视图用：只接受团队令牌，按令牌里的 `ws`、`sub`、`role` 过滤，成员只能看到团队共享的已通过记忆、自己的个人记忆和被授权可读的同事记忆；管理员角色令牌看全库有效记忆，`team_bot` 只看团队层，`ingestor` 返回 403，个人模式下返回 404。成员登录页和可视化在 [LinkeeMemAdmin](https://github.com/TongmingLAIC/LinkeeMemAdmin) 管理端里。

| 入口 | 页面地址 |
|---|---|
| HTTP 入口 | `http://127.0.0.1:8765/` |
| 本地 stdio | `http://127.0.0.1:8766/`，被占用时依次往后试 10 个端口 |

几个智能体客户端各起一个 stdio 进程时，它们打开的是同一份数据，页面只需要一个进程来提供：第一个进程提供，其余的直接用它的地址；提供页面的进程退出后，别的进程会接管。stdio 进程开的监听只有页面和 `/admin` 接口（用共享令牌，页面上改正文、归档、恢复、删除靠的就是它），不提供 `/mcp`。设 `LINKEE_LOCAL_CONSOLE=0` 可以关掉，起始端口用 `LINKEE_LOCAL_CONSOLE_PORT` 改。

页面上可以改正文、归档和恢复记忆，彻底删除只在个人模式提供。团队模式下的沉淀时机到管理平台修改。

**知识库**页主要展示检索状态及已索引文档、分块数量；默认折叠的“技术详情”展示检索方式、存储类型（关键词、Chroma 或 LanceDB）、向量接口类型及模型。从现有索引读取统计，不调用向量模型、不重建数据。无法读取统计时显示状态待确认，不误报为未建索引。

**请求记录**页展示每次 MCP 工具调用的开始/结束时间、服务端耗时、调用端和状态，点击一条记录查看内部工具及阶段时间线。时间戳存 UTC，页面按浏览器本地时区显示；耗时包含 MCP 并发排队和响应构造，不含网络传输，嵌套和并行操作的耗时不能相加。只记录元数据，不存参数和记忆正文。共用数据目录的多个 stdio 进程共用 `LINKEE_DATA_ROOT/observability/requests.sqlite3`。默认开启，设 `LINKEE_REQUEST_TIMING=0` 关闭；默认保留 7 天、最多 10000 条，分别由 `LINKEE_REQUEST_RETENTION_DAYS` 和 `LINKEE_REQUEST_MAX_RECORDS` 配置，在写入时分批清理。执行中先显示请求，内部明细在结束后写入；本机进程退出遗留的请求显示中断，不补造结束时间，其他主机或无法判断的进程状态显示未知。响应之后继续运行的后台工作不在该请求时间线内。

请求详情在原行下方展开，分页支持直接点击页码和输入跳转。时间线覆盖记录初始化、请求准备、设备处理、工具校验、钩子以及记忆、知识库、SQL、图谱、技能和经验工具的主要业务步骤；勾选“显示全部细分阶段”查看更深层的存储、检索和模型处理。灰色表示整个请求区间，深色表示当前操作；未覆盖耗时合并重叠区间后计算。初始化耗时计入请求，性能记录最终落盘耗时不计入。旧记录只保留当时采集的阶段，重启服务后的新调用才有新增明细。

<a id="connect"></a>

## 接入智能体

把 `integrations/mcp.json` 里的 `linkeemem` 段合并进智能体的 MCP 配置，再把 `skills/linkeemem/SKILL.md` 放进智能体的技能目录。加载了这份约定，智能体才会在回答前检索、遇到可长期保留的内容时写入，并在多步骤任务结束后把过程收成待评测的经验。

文档、表格、图谱这些工具要先 `operation_begin`，把返回的 `operation_id` 传给后续调用，用完再 `operation_close`，完整约定在 `SKILL.md` 里。

- **WorkBuddy**：打开「连接器 → 自定义连接器 → 配置 MCP」，把 `linkeemem` 这段加进 `%USERPROFILE%\.workbuddy\mcp.json` 的 `mcpServers`。保存后完全退出并重启，在列表里点「信任」。编辑的是 `mcp.json`，不是 `.mcp.json`。
- **OpenClaw、DSH、Codex**：使用各自的 MCP 配置，粘贴同一段。同一台机器上的智能体指向同一个启动脚本。

### 同时接入多个记忆域

同一个智能体可以同时接入几个 LinkeeMem 实例，比如一个个人域、一个企业域。它们各管一份互不相通的记忆，工具名相同。每个实例会把自己的域写进模型看得到的三处：握手说明（这个域叫什么、存放什么）、每个工具描述开头的标签（例如“【个人域】”）、每个工具返回里的 `domain` 字段。智能体靠这些分辨哪一套工具通向哪一份记忆。

如果不想让智能体直接持有多个 MCP 连接，可把本机个人实例配置为记忆网关。默认配置文件是 `data/gateway.json`，也可用 `LINKEE_GATEWAY` 指定。网关示例：

```json
{
  "upstreams": [{
    "name": "企业A",
    "url": "https://mem.example.com/mcp",
    "token_file": "gateway/enterprise-a.token",
    "keywords": ["项目名", "客户"]
  }],
  "bindings": [{
    "path": "D:/work/project/**",
    "domain": "企业A",
    "team": "研发一组",
    "project": "项目名"
  }],
  "default_query": "personal"
}
```

服务把 `token_file` 按配置文件所在的数据目录读取。POSIX 系统要求文件权限为 `0600`；Windows 要求只有当前用户可访问。工作会话开始时调用 `domains_list` 查看上游，再用 `domain_bind` 绑定域、团队和项目。默认 personal 模式下，未绑定会话的查询只访问个人库。查询企业资料前绑定工作域或显式传入 domain。未绑定的写入命中工作域关键词时会返回 `needsDomain`，须先问用户。网关只在个人模式启用，团队模式会忽略此配置并在 `/health` 报告。

| 设置 | 默认值 | 写在哪里 |
| --- | --- | --- |
| `LINKEE_DOMAIN_NAME` | 不配团队公钥时是“个人域”，配了是“企业域” | 标签和 `domain` 字段 |
| `LINKEE_DOMAIN_DESCRIPTION` | 个人实例是“个人生活，例如健康、家人、爱好、个人偏好，以及和工作无关的个人安排”，企业实例是“工作相关的内容，例如工作任务、日程和出差、会议、项目、客户、同事、团队决定和企业资料” | 握手说明，用一句话说明这个域存放什么。模型靠它判断一条内容该进哪个域 |
| `LINKEE_SERVER_NAME` | 个人实例是 `linkeemem`，企业实例是 `linkeemem-enterprise` | 握手时报的服务名 |

客户端里给两个连接起的名字仍由客户端决定，工具名也不变。两个实例是同一种模式时（例如两个个人库），给它们各起一个不同的 `LINKEE_DOMAIN_NAME`。只在接入了多个实例时，握手说明才要求模型按归属选实例、拿不准时先问；只接入一个实例的智能体照常使用。

不填模型和向量配置也能读写记忆。向量召回的配置见[召回](#recall)。

### 工具清单的档位

新生成的配置和 HTTP 服务默认使用 `compact` 档，按权限列出 `session_checkpoint`、`records_search` 和 `event_read`。可设 `LINKEE_RECORDS=0` 隐藏记录和事件工具。要列出全部可用工具，设 `LINKEE_TOOL_PROFILE=full`。客户端的显式配置优先于 `.env`。已有本地配置保留原清单，包括旧版精简档。要切换到新版精简档，可在客户端环境中加上 `LINKEE_DEFAULT_TOOL_PROFILE=compact`，并移除显式设置的 `full`。修改后重启服务。清单省略的工具仍可按名字调用，入参和角色权限保持原样。

握手说明是握手时交给客户端的一段文字，客户端通常把它放进系统提示词。设 `LINKEE_BRIEF_IN_INSTRUCTIONS=1` 后，这段文字的末尾带上最近的 10 条偏好和决定，只带调用方有权看的。它因此每一轮都在系统提示词里：记忆里混进了不该听的话，影响的是之后每一次回答，比按需召回时大得多，所以默认不带。不带时智能体按 `SKILL.md` 的约定在对话开始时调用一次 `memory_brief`，拿到的是同样的内容，只是多一次调用。这两项改完都要重启服务。

<a id="recall"></a>

## 召回

`memory_recall` 默认使用 `include=["memory","segments","evidence"]`，也接受 `records` 作为 `segments` 的别名。`budget` 是字数预算，默认 4000，范围 1 至 50000。默认开启重排（`rerank=true`）。`expand` 默认 0，设为 1 可在本地补查一次关键词。用 `between` 指定时间范围，支持两个 ISO 时间或毫秒时间戳。问题里带单号时，在 `include` 里加 `events` 可一并取回这件事的经过，最多 5 个事件、每个 8 条成员、整块 1200 字。

核心引擎按以下两路合并召回：

- **关键词**：SQLite FTS5。中文不按空格切，按相邻两个字配对，“王五什么时候去健身”能找到“王五每周三下午去健身房”。查询里至少 20% 的词出现在一条记忆中才算命中（`LINKEE_RECALL_MIN_COVERAGE`，默认 0.2）。
- **向量**：能找到换了说法的内容，“李四爱喝什么茶”能找到“李四喜欢喝绿茶”。余弦相似度达到 0.4 才算命中（`LINKEE_RECALL_MIN_SIMILARITY`，默认 0.4；不同模型的分数分布不同，换模型后可按实际情况调）。
- **合并**：两路各自排序，再按排名做倒数排名融合（RRF）。没配向量模型，或这一次向量请求失败、超时，就只用关键词，结果和不配一样。两路都没命中时返回空列表，不凑数。

几个约定：

- **条数**：最多返回 `top_k` 条（默认 8，范围 1 到 100）。还有更多匹配的记忆时返回 `hasMore: true`。`top_k` 不会让调用失败：超出范围按边界处理，不是数字时用默认值，调整过时在返回的 `note` 里说明。
- **过滤**：`person`、`layer` 在库里先过滤，两路都只在过滤后的记忆里找。`person` 要和 `layer=member` 一起传才生效。
- **来源**：每条结果带 `origin`。`agent` 是智能体用 `memory_save` 写的；`model` 是模型生成的，包括后台从文档和对话里抽出的偏好和事实、经验、团队汇总；`import` 是导入的对话原文和用户原话。它由服务端按写入路径填，工具参数改不了，`memory_get` 读到的也带它。只想要其中某几种时传 `origin`，一个值或一组值都行，同样在库里先过滤。取值不对时忽略并在 `note` 里说明，不让调用失败。升级前写入的记忆在第一次打开旧库时按它已有的来源信息补上。
- **最近的偏好和决定**：`memory_brief` 不需要查询词，按时间从新到旧列出，能看的范围和 `memory_recall` 相同。默认取偏好和决定两类、最多 20 条，`limit` 最多到 50；默认只列 `origin` 为 `agent` 和 `import` 的，经验只列评测已通过的。要别的类别或来源时用 `kinds`、`origin` 换。每条最多显示 160 字，超出时截断并带 `truncated: true`，全文用 `memory_get` 取。一次最多显示 4000 字，还有更早的没列出时 `hasMore` 为 `true`。
- **按人授权**：开启团队令牌后，每个人能看的范围（团队记忆、本人的、被授权看的）同样在库里先过滤。别人新写的记忆不会把本人的挤出结果。
- **时间**　`createdAt` 是写入时间，`occurredAt` 是事件发生时间，均为 UTC。用 `memory_save` 可传入 ISO 8601 格式的 `occurredAt`，省略时取写入时间。回答“什么时候”看 `occurredAt`。内容冲突时，向用户展示两种说法及各自的时间，请用户确认。
- **替换**：`memory_save` 带 `supersedes` 填旧记录 id 时，新记录写入，旧记录转为已替换，不再被召回，`memory_get` 仍能查到。只能替换同一个 `person`、同一 `layer` 的有效记录，否则拒绝且不写入。
- **去重**：同一个 `person`、`kind`、`scope`、`layer` 下，内容在忽略大小写、空白和末尾标点后完全相同时，不再写入，返回已有记录的 `id` 并带 `deduplicated: true`。显式传了 `occurredAt` 时，发生时间也要相同才算重复。设 `LINKEE_MEMORY_DEDUP=0` 关闭。
- **导入对话**：`memory_import_conversation` 把一段已有的对话按轮写入，每轮一条，内容前加说话人，带 `sessionKey` 和 `occurredAt`。一次最多 100 轮；先检查全部轮次再写，有一轮格式不对就一条都不写。不触发经验生成，重复导入同一段不会多存。

文档检索 `kb_search` 在配了向量模型时用向量或混合检索，没有向量模型时自动降级为关键词（BM25）检索。

### 配置向量模型

向量这一路默认关闭。在 `.env` 里配置，改完重启服务：

| 想要 | 怎么配 | 特点 |
| --- | --- | --- |
| 不用向量（默认） | 什么都不填 | 只按关键词召回，没有额外开销 |
| 用向量服务 | `LINKEE__EMBEDDING__API_BASE`、`API_KEY`、`MODEL` | 模型选择多，不占本机 CPU；要能访问服务，多数要密钥 |
| 用本地模型 | `LINKEE__EMBEDDING__PROVIDER=local_onnx` 和 `LINKEE__EMBEDDING__MODEL=模型目录` | 不联网、不用密钥；首次调用要等 1 到 3 秒加载模型，之后常驻内存 |

- **向量服务**：任何兼容 OpenAI `/v1/embeddings` 接口的服务都可以，例如 OpenAI、硅基流动、智谱，或本地部署的 TEI、Ollama。`LINKEE__EMBEDDING__API_BASE` 是服务地址，`LINKEE__EMBEDDING__API_KEY` 是密钥，`LINKEE__EMBEDDING__MODEL` 是模型名，中文建议 `BAAI/bge-m3` 或 `BAAI/bge-large-zh-v1.5`。
- **本地模型**：`LINKEE__EMBEDDING__MODEL` 填一个目录，里面放 `model.onnx`（或 `model_quantized.onnx`）和 `tokenizer.json`，例如 BGE、MiniLM 的 ONNX 版本。模型要支持中文。模型目录放在仓库之外，不要提交。

记忆的向量只认这几项，不会借用 `LINKEE_LLM_*` 的地址和密钥。

- 配错了不影响使用：日志里记一条原因（`memory_embedding_unavailable` 或 `memory_embedding_unknown_provider`），记忆照常按关键词召回。
- 写入不被拖住：记忆先存下，再算向量。失败或超过 `LINKEE_MEMORY_EMBED_TIMEOUT` 秒（默认 5）时，这条记忆照样保存、照样能按关键词找到，只是暂时没有向量。
- 补向量：给已有的库启用向量、换了模型，或向量服务曾经中断过，运行 `uv run --locked python scripts/backfill_memory_vectors.py` 补上。`--status` 只看还缺多少条。
- 规模：向量在库里逐条比对，1 万条记忆约 0.2 秒，适合几万条以内。

旧库首次启动时自动补列、建索引、建向量表，不需要手动迁移。所用 SQLite 不带 FTS5 时，关键词一路退回逐条比对，结果相同，只是记忆多了会慢。

<a id="cloud"></a>

## 云端与团队

云端是同一个进程上的 HTTP 入口，工具和数据与本地 stdio 相同。连上来的智能体共用这一份 `data/`，也共用内存里的经验生成轮次。不同团队的召回可以并行；写入由 SQLite WAL 和每个工具自己开启的操作会话串行化。

在服务器上安装依赖后直接启动。未设置令牌时，首次启动会自动生成随机令牌，保存到项目的 `data/http/mcp_token`，后续启动复用。默认只监听本机，由反向代理提供 HTTPS：

```bash
export LINKEE_HTTP_HOST=127.0.0.1
export LINKEE_HTTP_PORT=8765
export LINKEE_LLM_BASE_URL=https://example.com/v1
export LINKEE_LLM_API_KEY=
export LINKEE_LLM_MODEL=
bash scripts/run_http.sh
```

启动日志会显示令牌文件路径，不打印令牌正文。读取文件内容后，填入客户端的 `Authorization: Bearer <令牌>`。可用 `LINKEE_MCP_TOKEN_FILE` 指定保存路径；显式设置 `LINKEE_MCP_TOKEN` 时优先使用环境变量（至少 16 个字符），不修改令牌文件。Windows 上对应的入口是 `scripts/run_http.ps1`。Caddy 示例：

```text
mem.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

如果浏览器会从别的站点调用，把该站点的 Origin 放进 `LINKEE_HTTP_ALLOWED_ORIGINS`，多个值用逗号分开。`localhost`、`127.0.0.1` 和 `::1` 默认允许，没有 Origin 的本地客户端不受这项限制。支持远程 MCP 的智能体使用 `integrations/mcp.remote.example.json` 这一段，把地址换成服务器的 HTTPS 地址，令牌换成服务器实际使用的令牌。令牌放在每个开发者自己的 MCP 配置里，不要写进仓库。只接受本地启动命令的智能体，可以在本机运行一个转发程序，把 stdio 转到这个 HTTPS 地址。

上面这一把令牌就是正常的 MCP 接入，本地 stdio 和云端 HTTP 都这样用。**团队管理是企业增强**：需要按人、按团队隔离时，再设置 `LINKEE_AUTH_PUBLIC_KEY_FILE` 和 `LINKEE_ADMIN_TOKEN`。设置之后，云端 `/mcp` 只接受管理平台签发的令牌，`/admin` 只接受管理令牌，不要挂到公网主机名上。本地 stdio 不读取这两项。管理平台是单独的 [LinkeeMemAdmin](https://github.com/TongmingLAIC/LinkeeMemAdmin) 仓库，团队、成员、令牌签发和待评测经验都在它上面操作；第一次配置可以照着它的[快速上手](https://github.com/TongmingLAIC/LinkeeMemAdmin/blob/master/docs/快速上手.md)一步步做，详见它的 README。

`/admin` 下还有一组只读的汇总接口，两种模式都有，内置页面和管理平台都用它们：`overview`、`memories`、`memory`、`shortcuts`、`kb`、`db`、`graph`、`skills`、`evolution`、`libraries` 和 `dream`。它们直接读各个库的落盘文件，不经过 MCP 工具，也不写任何东西。

`/admin` 下另有两组写接口，只在团队模式有、只接受管理令牌，管理平台用它们：

- **经验**：`/admin/experiences/approve` 通过一条待评测的经验。请求体里可选的 `publishSkill` 默认为 `true`，通过的同时写进团队的技能库；返回的 `skill` 是技能名，或者没写成的原因，写不成不影响通过。修订和驳回用 `/admin/experiences/update`、`/admin/experiences/reject`。
- **沉淀素材**：`GET /admin/materials?workspace=<团队>` 列出交给后台抽取的文档和表格，带每份抽出了几条记忆。`POST /admin/materials/withdraw` 撤回一份，请求体是 `workspace` 和 `id`，可选 `hard`。撤回后它抽出的记忆默认归档，`hard` 为 `true` 时彻底删除；还在排队的素材直接作废。

云端 HTTP 入口不提供读取服务器路径的工具，调用会被拒绝，并提示改用正文导入。本地 stdio 的工具列表里有、云端没有的是这 15 个：`kb_add_file`、`kb_add_path`、`kb_delete_file`、`raw_file_read`、`db_import_path`、`db_update_path`、`db_delete_path`、`build_start`、`build_export`、`graph_replace_source`、`graph_forget_source`、`graph_build_lineage`、`workspace_inspect`、`workspace_prepare`、`workspace_publish`。文件内容改用 `kb_add_upload`、`db_import_upload` 上传或正文类工具写入，例如 `kb_add_text`、`db_import_records`、`graph_upsert_triples`。

用这些工具上传本机的文件时，文件在你机器上的绝对路径会留在上传记录里：台账、回执、审计，以及每一行、每一块索引的来源文件，更新和删除靠它认文件。路径不进沉淀，`kb_search` 的结果里也只有库内的相对路径或文件名。图谱查询（`graph_neighbors`、`graph_traverse`）同理：来源文件只留文件名，引擎为关系留存的证据文件不给出位置；证据文件和内部记录都还在资料目录里，更新和撤回照常。审计日志默认也不记正文，见[运维](#operations)。

<a id="operations"></a>

## 运维

`scripts/data_admin.py` 处理记忆库（`LINKEE_DATA_ROOT`）和经验库（`SKILL_EVOLUTION_DATA_DIR`），不碰 `data/http` 下的令牌：

```bash
uv run --locked python scripts/data_admin.py backup --label before-demo   # 备份到 data/backups/<时间>-before-demo
uv run --locked python scripts/data_admin.py list
uv run --locked python scripts/data_admin.py restore data/backups/<目录> --yes
uv run --locked python scripts/data_admin.py reset --yes                   # 清空
uv run --locked python scripts/data_admin.py reset --seed scripts/seed_example.json --yes   # 清空后灌入初始数据
```

- `restore` 和 `reset` 先自动备份当前数据，可以用 `restore` 撤回；不加 `--yes` 不会执行。
- `restore` 和 `reset` 前先停掉智能体或 HTTP 服务。`backup` 可以在服务运行时做，数据库用 SQLite 在线备份。
- 备份目录默认是 `data/backups`，可用 `LINKEE_BACKUP_DIR` 改。
- 审计日志在 `storage/<库名>/audit.jsonl`，每次工具调用追加一行，记下会话、时间、工具、参数和结果。默认不记正文：`content`、`text`、`items` 这类字段只记长度和哈希，其他字符串达到 512 字的也一样，`metadata` 里的字符串达到 64 字的也一样；路径、id、类别照旧记。写入前服务会按记忆全文做一次查重，那次内部召回的 `query` 就是记忆本身，同样只记长度和哈希。这样删掉一条记忆后，日志里不留它的副本。设 `LINKEE_AUDIT_CONTENT=full` 恢复记录正文，只影响之后的记录。

把项目交给别人时，打包整个目录，不要带 `.venv/`、`data/` 和 `.env`：`.env` 里有模型密钥和令牌，`data/` 里有记忆。对方按[快速开始](#quick-start)在自己的机器上安装和配置。

压测、排查变慢和升级 MCP SDK 见[开发与排查](docs/开发与排查.md)。

<a id="contributing"></a>

## 参与项目

项目欢迎代码、文档、翻译、测试和使用反馈等形式的贡献。

- **问题与建议**：通过 [GitHub Issues](https://github.com/TongmingLAIC/LinkeeMem/issues) 提交需求、问题报告或改进建议。
- **代码与文档**：遵循 [CONTRIBUTING.md](CONTRIBUTING.md) 和 [AGENTS.md](AGENTS.md)，从最新的 `master` 拉出分支，命名成 `<类型>/<简短描述>`，例如 `feature/`、`fix/`、`docs/`、`test/`、`chore/`，通过 Pull Request 提交。说明改动解决了什么问题、怎么验证的。
- **提交前自测**：运行 `uv run --locked python -m unittest discover -s tests -v`。这组测试不访问模型。其中 `tests/test_recall_regression.py` 是一组固定的中文召回用例，改了召回逻辑后它失败，说明用户看到的结果变了。
- **数据与密钥**：实际环境配置、密钥、内部部署说明和个人数据放在 Git 之外。公开文档只放通用说明和脱敏的配置示例。
- **安全报告**：按照 [SECURITY.md](SECURITY.md) 通过私下渠道报告，不要在公开的 Issue 或 Pull Request 里贴出密钥和私有数据。

GitHub 是项目的贡献与评审平台，[Gitee](https://gitee.com/tlaic/LinkeeMem) 提供镜像。

<a id="contributors"></a>

## 贡献者

<!-- ALL-CONTRIBUTORS-BADGE:START - Do not remove or modify this section -->
[![All Contributors](https://img.shields.io/badge/all_contributors-4-orange.svg?style=flat-square)](#contributors)
<!-- ALL-CONTRIBUTORS-BADGE:END -->

LinkeeMem 遵循 [All Contributors 规范](https://allcontributors.org/en/project/specification/requirements/)，记录并认可不同类型和规模的贡献。感谢所有参与项目开发、测试与维护的贡献者。

新增贡献者、推荐他人或更正署名，可[提交贡献者登记](https://github.com/TongmingLAIC/LinkeeMem/issues)。登记流程见[贡献指南](CONTRIBUTING.md)，分类标准见[贡献类型与图标说明](https://allcontributors.org/en/project/specification/emoji-key/)。

<!-- ALL-CONTRIBUTORS-LIST:START - Do not remove or modify this section -->
<!-- prettier-ignore-start -->
<!-- markdownlint-disable -->
<table>
  <tbody>
    <tr>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500"><img src="https://avatars.githubusercontent.com/u/154773143?v=4&size=80" width="80px" height="80px" alt="near500"/><br /><sub><b>near500</b></sub></a><br /><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500" title="Code">💻</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500" title="Tests">⚠️</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500" title="Documentation">📖</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500" title="Tools">🔧</a></td>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=tcmdxc430-rgb"><img src="https://avatars.githubusercontent.com/u/253627334?v=4&size=80" width="80px" height="80px" alt="tcmdxc430-rgb"/><br /><sub><b>tcmdxc430-rgb</b></sub></a><br /><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=tcmdxc430-rgb" title="Code">💻</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=tcmdxc430-rgb" title="Tests">⚠️</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=tcmdxc430-rgb" title="Documentation">📖</a></td>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/Cosica"><img src="https://avatars.githubusercontent.com/u/63365345?v=4&size=80" width="80px" height="80px" alt="Hanbo Zuo"/><br /><sub><b>Hanbo Zuo</b></sub></a><br /><a href="https://github.com/Cosica" title="Code">💻</a> <a href="https://github.com/Cosica" title="Tests">⚠️</a> <a href="https://github.com/Cosica" title="Documentation">📖</a> <a href="https://github.com/Cosica" title="Infrastructure (Hosting, Build-Tools, etc)">🚇</a></td>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=shengcheng%20qin"><img src="docs/assets/contributors/avatar.svg" width="80px" height="80px" alt="shengcheng qin"/><br /><sub><b>shengcheng qin</b></sub></a><br /><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=shengcheng%20qin" title="Code">💻</a></td>
    </tr>
  </tbody>
</table>

<!-- markdownlint-restore -->
<!-- prettier-ignore-end -->

<!-- ALL-CONTRIBUTORS-LIST:END -->

### AI 开发协作

LinkeeMem 的开发与文档工作主要使用 [Cursor](https://cursor.com/) 和 ZCode 提供辅助支持，在此致谢。相关改动的审阅、验证与接受由提交者和维护者负责。

<a id="licensing"></a>

## 开源与商业授权

**LinkeeMem 的原创代码采用 Apache-2.0，允许商业使用、修改和分发，包括闭源分发。** 前提是遵守协议的条件：随代码附上协议副本，保留版权、商标和归属声明，说明改动过的文件，并附上 NOTICE 文件。文件或组件另有许可声明的，以其声明为准：`src/linkeemem/engine/` 下来自 DataMind 的存储实现同样采用 Apache-2.0。协议不授予使用项目名称和商标的权利，需要这类授权时请致函 lierlu@tlaic.ac.cn。

**引入的第三方代码保留各自的许可证与著作权。** LinkeeMem 的开源许可不代替这些组件自身的条款；集成时仍需遵守引用代码及组合作品的适用许可。

完整条款见 [LICENSE](LICENSE)，第三方组件的边界、商业授权和贡献者权利见[授权说明](LICENSING.md)，第三方声明见 [NOTICE](NOTICE)。

<a id="acknowledgements"></a>

## 致谢

以下项目和机构为 LinkeeMem 的实现提供了重要基础，项目向相关的作者、维护者与社区致谢。

| 组件 | 在 LinkeeMem 中的作用 | 集成说明 |
| --- | --- | --- |
| [DataMind](https://github.com/OpenDCAI/DataMind) | 记忆条目、文档、表格和图谱的存储与检索实现。 | 代码在 `src/linkeemem/engine/`，Apache-2.0，见 [NOTICE](NOTICE) |
| [OS-Memory](https://github.com/TongmingLAIC/OS-Memory) | 事件记忆：把带时间的记录归并成事件，由模型写出标题、摘要、事实和长期记忆，按事件检索，按订单号或时间段浏览经过。 | 已引入的能力在实验分支 `feature/event-memory` 上，尚未合入 `master`；Apache-2.0 |
| 中兴（ZTE） | 记忆转化成经验：从对话生成摘要、决定是否沉淀，并写出经验正文和常用语。 | 代码在 [`src/linkeemem/evolution/`](src/linkeemem/evolution/)，未单独开源，由中兴直接贡献给本项目 |

第三方代码保留各自的许可证与著作权声明，详见 [NOTICE](NOTICE) 及各组件的许可证文件。

<a id="about"></a>

## 关于我们

**[通明湖中心](https://tlaic.ac.cn/)**（北京通明湖信息技术应用创新中心）是一家非营利性研究机构，围绕智能体框架共性基础设施开展研究，推动开源开放的操作系统生态。

**[灵玑 OS](https://linkee.tlaic.ac.cn/)** 是通明湖中心组织研发的开源智能体操作系统框架，探索面向人、机、物协作的基础设施与软件形态。LinkeeMem 作为灵玑的记忆能力组件，为智能体、协作工作空间和操作系统提供共享记忆，让个人和团队的任务经验可以延续和复用。

项目面向研究者、开发者、操作系统厂商与使用者开放协作，欢迎参与对接验证、评测与开发。项目讨论与贡献通过 [GitHub](https://github.com/TongmingLAIC/LinkeeMem) 开展；机构与生态信息见[通明湖中心](https://tlaic.ac.cn/)及[灵玑 OS 生态入口](https://linkee.tlaic.ac.cn/)。

### 记录与证据（0.4.0）

新配置和 HTTP 默认列出 `records_search`，完整档还会按权限列出 `records_ingest`。已有本地部署设 `LINKEE_RECORDS=1` 并使用完整档即可列出两者。新的用户原话默认保存到记录表。召回时传入 `include=["memory","records","evidence"]` 可查看匹配记录和可见出处。成员可保存交接点，并将本人记忆提交给管理平台审批共享。

已有大量记录向量时，可用 `uv sync --locked --extra ann` 安装可选依赖 `linkeemem[ann]`。随后用 `uv run --locked --extra ann …` 启动，保留该选项。首次符合条件的查询会在内存中建立 HNSW 索引。每次查询都重新检查可见范围，并对可见候选精算余弦相似度。数据量小、筛选范围窄、缓存关闭或索引不可用时走全量检索。运行 `uv sync --locked` 并重启即可移除可选依赖，无需迁移数据库或重算向量。

### 事件（0.5.0）

系统记录可按具名订单号、交易号、运单号和预订号归并。可用 `event_read` 按 `key`、`id` 或 `between` 查询。向 `memory_recall` 或 `records_search` 的 `include` 加上 `events` 可读取可见的成员时间线。

知道主题、想查上次的决定，用 `memory_recall`。已有记忆编号、想看全文，用 `memory_get`。要核对记录层里的原文，用 `records_search` 搜关键词，可限定时间和来源。遇到矛盾说法，先向用户展示双方内容并请用户确认。

答案要串联多条记忆时，可以向 `memory_recall` 传 `{"query":"白鹭项目的供应商总部在哪？","expand":1}`。引擎从首轮可见的前三条记忆里找出原问题没有提到的名称，在同一库内按原筛选条件补查一次。例如，先查到供应商是“晨星科技”，再用公司名查到总部地址。省略 `expand` 或设为 `0` 保持原检索方式。记录和事件时间线仍按原问题检索。

暂停任务时用 `session_checkpoint` 保存进度和下一步。下次在同一项目中调用 `memory_brief`，传原来的 `session_key` 和 `sections=["session"]` 读取交接记录。更多例子见[工具选择指南](skills/linkeemem/SKILL.md)。

### 整理与遗忘（0.6.0）

用 `conflict_list` 查看待处理冲突，`conflict_resolve` 记录裁决。`memory_forget_topic` 先预览本人的记忆和记录，再用一次性确认码归档选中条目。设置 `LINKEE_TIDY=1` 开启自动整理，HTTP 管理页面可查看建议和裁决历史。
