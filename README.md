# LinKeeMem

一份共享记忆。WorkBuddy、OpenClaw、DSH、Codex 以及其他能拉起本地 MCP 的智能体，接的是同一个服务、同一份数据。

对话里的事实和偏好、文档、表格、图谱，以及从任务里收出来的技能和常用语，都在这一份 LinKeeMem 里。换一个智能体不用把背景再讲一遍。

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

这三项留空时，共享记忆的读写仍然可用。技能生成把提示词交回当前智能体，由它自己的模型完成。填了这三项时，服务改为自己请求模型。

在当前机器上生成配置。Windows 用虚拟环境里的 `python`，macOS 和 Linux 用 `.venv/bin/python`：

```bash
python scripts/render_mcp_config.py
```

生成的 `integrations/mcp.json` 含有本机绝对路径。Windows 用 `powershell.exe` 启动 `scripts/run_mcp.ps1`。macOS 和 Linux 用 `bash` 启动 `scripts/run_mcp.sh`。`integrations/mcp.windows.json`、`mcp.macos.json`、`mcp.linux.json` 保留 `__PROJECT_ROOT__`，用来看各系统的命令形状。把 `mcp.json` 里的 `linkeemem` 段合并进智能体的 MCP 配置。模型三项可以留空。数据范围只用 `LINKEE_PROFILE`，默认 `shared`。

## 接入

WorkBuddy：打开「连接器 → 自定义连接器 → 配置 MCP」，把 `linkeemem` 这段加进 `%USERPROFILE%\.workbuddy\mcp.json` 的 `mcpServers`。保存后完全退出并重启，在列表里点「信任」。编辑的是 `mcp.json`，不是 `.mcp.json`。

OpenClaw、DSH、Codex 使用各自的 MCP 配置，粘贴同一段。同一台机器上的智能体指向同一个启动脚本：Windows 是 `scripts/run_mcp.ps1`，macOS 和 Linux 是 `scripts/run_mcp.sh`。

再把 `skills/linkeemem/SKILL.md` 放进智能体的技能目录。智能体才会在回答前召回、遇到可保留事实时写入，并在多步骤任务结束后沉淀技能。

## 云端

云端是同一个进程上的 HTTP 入口，工具和数据与本地 stdio 相同。服务器只跑一个进程，连上来的智能体共用这一份 `data/`，也共用内存里的技能进化轮次。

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

只接受本地启动命令的智能体，在本机运行一个转发程序，把 stdio 转到这个 HTTPS 地址。记忆仍然只在服务器上。云端同样要把 `skills/linkeemem/SKILL.md` 放进智能体的技能目录。

## 工具

| 工具 | 作用 |
| --- | --- |
| `memory_recall` | 从共享记忆召回，不按智能体过滤。结果带 `createdAt`，相关度相同时新的在前 |
| `memory_save` | 写入事实、偏好、决定或流程。`supersedes` 替换一条旧记录；完全相同的内容自动去重 |
| `memory_get` | 按 id 读取一条记忆，包括已被替换的记录 |
| `memory_forget` | 按 id 删除 |
| `memory_rollup` / `memory_rollup_commit` | 把多人的个人记忆收成团队记忆 |
| `evolution_ingest` | 提交一轮对话。默认满 3 轮或 16000 字后开始生成 |
| `evolution_continue` | 把智能体自己的模型输出交回，继续生成 |
| `evolution_run` | 立刻处理这段对话 |
| `evolution_status` | 查看 profile、技能数、常用语数、模型是否配好 |
| `shortcut_list` / `create` / `update` / `delete` | 共享常用语 |
| 文档、表格、图谱工具 | 与记忆同一份数据。名称以工具列表为准，例如 `kb_search` |

`memory_save` 的 `kind` 可以是 `fact`、`preference`、`decision`、`workflow`、`summary`、`skill`。

### 新旧与去重

- 新旧：召回结果的 `createdAt` 是写入时间（UTC）。内容矛盾时以较新的为准。
- 替换：`memory_save` 带 `supersedes: <旧 id>` 时，新记录写入，旧记录转为已替换，不再被召回，`memory_get` 仍能查到。只能替换同一个 `person`、同一 `layer` 的有效记录，否则拒绝且不写入。
- 去重：同一个 `person`、`kind`、`scope`、`layer` 下，内容在忽略大小写、空白和末尾标点后完全相同时，不再写入，返回已有记录的 `id` 并带 `deduplicated: true`。不同的人说同一句话各自保留。设 `LINKEE_MEMORY_DEDUP=0` 关闭。

暂不支持：语义相近内容的合并、按时间或使用频率的遗忘与衰减、重要性打分、召回重排序。

召回建议配置 embedding（`LINKEE__EMBEDDING__API_BASE`、`LINKEE__EMBEDDING__API_KEY`、`LINKEE__EMBEDDING__MODEL`）。不配时退化为按空格切词的关键词匹配，中文整句很难命中。另外每次召回中 `scope=profile` 的记忆最多 4 条（`global` 和 `session` 各 2 条），`top_k` 不会突破这个上限。

技能文件写在 `data/evolution/skills/shared/<name>/SKILL.md`。记忆、文档、表格和图谱写在 `data/`。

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
