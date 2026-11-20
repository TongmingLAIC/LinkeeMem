# LinKeeMem

一份共享记忆。WorkBuddy、OpenClaw、DSH、Codex 以及其他能拉起本地 MCP 的智能体，接的是同一个服务、同一份数据。

这份记忆包括记忆条目、文档、表格、图谱，以及从任务里收出来的经验。经验正文仍是 SKILL.md，评测通过前以待评测状态存在。换一个智能体不用把背景再讲一遍。

## 共享方式

默认 `LINKEE_PROFILE=shared`。智能体的名字只写在每条记忆的 `agent` 字段上，召回时不过滤。

同一台机器上的多个智能体要共享，就必须启动同一个 LinKeeMem 目录。各装一份、各写各的 `data/`，彼此看不到。

## 安装

需要 Python 3.11 或更高版本。Windows、macOS、Linux 使用同一套代码。

Windows：

```powershell
cd LinKeeMem
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
```

macOS 和 Linux：

```bash
cd LinKeeMem
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

模型密钥放在 MCP 配置的环境变量里，不要写进仓库：

- `LINKEE_LLM_BASE_URL`
- `LINKEE_LLM_API_KEY`
- `LINKEE_LLM_MODEL`

这三项留空时，记忆的读写仍然可用。经验生成把提示词交回当前智能体，由它自己的模型完成。三项都填上之后，服务在进程里自己请求模型，并在空闲后后台沉淀。

在当前机器上生成配置。Windows 用虚拟环境里的 `python`，macOS 和 Linux 用 `.venv/bin/python`：

```bash
python scripts/render_mcp_config.py
```

生成的 `integrations/mcp.json` 含有本机绝对路径。Windows 用 `powershell.exe` 启动 `scripts/run_mcp.ps1`。macOS 和 Linux 用 `bash` 启动 `scripts/run_mcp.sh`。`integrations/mcp.windows.json`、`mcp.macos.json`、`mcp.linux.json` 保留 `__PROJECT_ROOT__`，用来看各系统的命令形状。把 `mcp.json` 里的 `linkeemem` 段合并进智能体的 MCP 配置。模型三项可以留空。数据范围只用 `LINKEE_PROFILE`，默认 `shared`。

## WSL 中使用 uv 配置环境

项目通过 `.python-version` 使用 Python 3.12，虚拟环境位于项目内的 `.venv/`。

首次使用时，按 [uv 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/) 安装：

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

进入自己克隆的项目目录后，安装或重新同步依赖：

```bash
cd /path/to/LinkeeMem
uv sync --locked
uv pip check
```

请将示例路径替换为实际项目路径。uv 会自动准备 Python 3.12 和 `.venv/`，无需手动激活环境或另行执行 `pip install`。

### 启动

配置好环境后，在 WSL Bash 中进入项目目录，直接启动 HTTP 服务：

```bash
cd /path/to/LinkeeMem
uv run --locked python scripts/run_http.py
```

默认 MCP 地址为 `http://127.0.0.1:8765/mcp`，这是 MCP 接口，不是网页管理界面。首次启动会自动生成令牌，具体认证配置见下方「云端」。按 `Ctrl+C` 停止服务。

本地 stdio MCP 使用以下命令，由 MCP 客户端启动并通过标准输入输出通信：

```bash
uv run --locked python scripts/run_mcp.py
```

终端执行 stdio 命令时，进程会等待协议消息，不会打开网页。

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

### 新旧与去重

- 新旧：召回结果的 `createdAt` 是写入时间（UTC）。内容矛盾时以较新的为准。
- 替换：`memory_save` 带 `supersedes` 填旧记录 id 时，新记录写入，旧记录转为已替换，不再被召回，`memory_get` 仍能查到。只能替换同一个 `person`、同一 `layer` 的有效记录，否则拒绝且不写入。
- 去重：同一个 `person`、`kind`、`scope`、`layer` 下，内容在忽略大小写、空白和末尾标点后完全相同时，不再写入，返回已有记录的 `id` 并带 `deduplicated: true`。不同的人说同一句话各自保留。设 `LINKEE_MEMORY_DEDUP=0` 关闭。

召回建议配置 embedding（`LINKEE__EMBEDDING__API_BASE`、`LINKEE__EMBEDDING__API_KEY`、`LINKEE__EMBEDDING__MODEL`）。不配时退化为按空格切词的关键词匹配，中文整句很难命中。另外每次召回中 `scope=profile` 的记忆最多 4 条（`global` 和 `session` 各 2 条），`top_k` 不会突破这个上限。

## 交给别人

把整个 `LinKeeMem` 目录打包。不要带 `.venv/` 和 `data/`。对方按上面的安装步骤在自己的机器上创建虚拟环境，再运行 `scripts/render_mcp_config.py`，把生成的配置接进自己的智能体。

## 验证

```bash
python -m unittest discover -s tests -v
```

这组测试不访问模型。

### 升级 MCP SDK

本地 stdio 和远程 `/mcp` 使用同一套 MCP SDK 适配逻辑，支持 `2026-07-28` 和旧版握手客户端。远程客户端的 `Accept` 应同时包含 `application/json` 和 `text/event-stream`，普通工具调用返回 JSON。

升级时，先在 `pyproject.toml` 更新 `mcp` 的固定版本，再重新安装项目并运行验证命令。发布前，用新版和旧版客户端验证工具列表、记忆写入与召回，并检查远程 Bearer 鉴权和调用者归属。若 SDK 的 Python 接口发生变化，在 `src/linkeemem/mcp_adapter.py` 调整接口映射。若需回滚，恢复上一个已验证的 SDK 版本并重新安装。若升级同时修改了适配代码，部署上一个已验证的项目版本。

仓库内部分组件采用 Apache-2.0，许可证文件随目录提供。
