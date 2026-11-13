# 把 DataMind 接到任意智能体

本目录是一份自包含项目。`datamind/` 是数据层，`src/datamind_mcp_gateway/` 是 MCP 接入。接入合同只有一份：一条启动命令、一组环境变量、一套 `datamind_*` 工具。框架之间的差别只出现在它自己发出的 MCP `initialize` 请求里。

## 进程边界

```text
任意 MCP 客户端
        │  initialize.clientInfo.name = 该客户端自己的名字
        │  随后 tools/list、tools/call
        ▼
datamind-mcp  scripts/run_mcp.ps1
        │  服务器名固定为 datamind
        │  说明文字写入客户端自报的名字
        ▼
本项目 datamind/mcp.py
        │
        ▼
KB / DB / Graph / Skills / Memory
```

网关和数据层在同一个进程里：启动后导入本项目的 `datamind.mcp`，由它处理 stdio。不要把这个进程嵌进另一个服务的事件循环。智能体侧只通过标准输入输出说话。

本项目也带有原来的 CLI 和 HTTP 入口，命令是 `datamind` 和 `python -m uvicorn datamind.server:app`。多框架接入走 MCP。

## 启动脚本做了什么

三个系统最后都进入 `scripts/run_mcp.py`：

1. Windows 由 `run_mcp.ps1` 找到 `python` 或 `py -3`。macOS 和 Linux 由 `run_mcp.sh` 找到 `python3`。已有虚拟环境时直接使用它。
2. `run_mcp.py` 把工作目录切到本项目，让 `.env` 和 `.env.datamind` 生效。数据默认也写在这里。
3. 把项目根目录和 `src` 放进模块搜索路径。
4. Windows 虚拟环境解释器是 `.venv/Scripts/python.exe`，macOS 和 Linux 是 `.venv/bin/python`。当前解释器不同时会换成虚拟环境里的解释器。
5. 执行 `datamind_mcp_gateway` 的 MCP 服务。

解释器里需要已经安装本项目依赖。缺包时进程会在标准错误退出，标准输出不会写半条 JSON。

`python scripts/render_mcp_config.py` 会按当前系统写出 `integrations/mcp.json`，并同时维护 Windows、macOS、Linux 三份配置。另外两个系统的路径保留 `__PROJECT_ROOT__`，到那台机器上再运行一次即可替换。

## 客户端怎样被识别

MCP 握手的标准字段是：

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"OpenClaw","version":"1.0.0"}}}
```

网关读取 `clientInfo.name`，写进返回的 `instructions`。`serverInfo.name` 固定为 `datamind`。DSH 报 `DSH`，另一个框架报自己的名字，走的是同一段代码。客户端不带这个字段时，说明里使用「接入本服务的智能体」。

名字只做一行显示：连续空白会收成一个空格，长度不超过 80 个字符。它不改变工具列表，也不选择数据目录。

| 环境变量 | 作用 | 默认 |
|---|---|---|
| `DATAMIND_MCP_SERVER_NAME` | 覆盖 `initialize` 返回的服务器名 | `datamind` |
| `DATAMIND_MCP_INSTRUCTIONS` | 覆盖整段说明 | 按客户端名字生成，并保留操作约定 |
| `DATAMIND_MCP_CLIENT_NAME` | 客户端没报名字时的显示名 | 「接入本服务的智能体」 |
| `DATAMIND_PROFILE` | 数据分区 | `default`，所有客户端共用 |
| `DATAMIND_DATA_ROOT` | 数据根目录 | 本项目根目录 |
| `DATAMIND_ACCESS_MODE` | `read` 时上游拒绝写操作 | 不限制 |
| `DATAMIND_ENABLED_SURFACES` | 上游按数据面裁剪工具 | 全部工具 |
| `DATAMIND_WORKSPACE_REVISION` | 上游把读操作固定到该版本 | 不固定 |

工具列表仍是上游的 `datamind_*` 工具，名称和 schema 不变。

## 一次读操作

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"datamind_operation_begin","arguments":{"mode":"read"}}}
```

从结果里取出 `operation_id`，再查知识库：

```json
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"datamind_kb_search","arguments":{"operation_id":"<上一步返回的 id>","query":"项目负责人是谁"}}}
```

结束：

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"datamind_operation_close","arguments":{"operation_id":"<同一个 id>"}}}
```

知识库没有配置 embedding 时，`kb_*` 不可用。数据库、图谱、技能和记忆不依赖对话模型。

## 一次入库

1. `datamind_operation_begin`，`mode` 为 `write`。
2. `datamind_skill_get` 读取 `workspace-ingest`。
3. `datamind_workspace_prepare` 拿到源文件 URI 和 SHA-256。
4. 主智能体自己读新增或变更的文档，抽出三元组。没有关系也要交空列表。
5. `datamind_workspace_publish` 提交 `path`、`surfaces` 和 `graph_sources`。
6. 检查回执里每个数据面的状态。出现回执编号不等于写入成功。
7. `datamind_operation_close`。要读取刚发布的版本时，另开一个读操作。

## 换一台机器

配置里的绝对路径只对当前检出有效。在新位置执行：

```powershell
python scripts/render_mcp_config.py
```

macOS 和 Linux 使用 `python3 scripts/render_mcp_config.py`。它会重写 `integrations/mcp.json` 以及三份系统配置。把当前系统那一份放进智能体的 MCP 设置。

## 代码从哪里来

`datamind/` 是随本项目一起维护的数据层，初始内容来自 DataMind 2.1.0。MCP 行为以本目录里的 `datamind/mcp.py` 为准。
