# DataMind MCP 网关

一份可以单独拷走、单独修改的项目。数据层在 `datamind/`，MCP 接入在 `src/datamind_mcp_gateway/`。运行时只使用这两份代码，数据默认写在本项目的 `data/` 和 `storage/`。

`datamind/` 来自 DataMind 2.1.0，许可证为 Apache-2.0，见 `LICENSE` 和 `NOTICE`。之后的改动在本目录进行。

任何能拉起本地命令并收发 MCP JSON-RPC 的智能体，都用同一份配置接入。智能体负责推理、SQL、关系抽取和回答；本项目负责执行工具、回执、证据和 Workspace 版本。

## 安装

Windows：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
copy .env.datamind.example .env.datamind
```

macOS 和 Linux：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
cp .env.datamind.example .env.datamind
```

知识库还需要在 `.env.datamind` 里配置 embedding。图、SQL、技能、记忆不需要对话模型密钥。

## 接入

Windows、macOS、Linux 共用 `scripts/run_mcp.py`。外壳分别是 `scripts/run_mcp.ps1` 和 `scripts/run_mcp.sh`，它们负责找到本机的 Python，再进入同一段启动代码。

在当前系统上生成配置：

```powershell
python scripts/render_mcp_config.py
```

macOS 和 Linux 把 `python` 换成 `python3`。脚本会写出：

| 文件 | 用途 |
|---|---|
| `integrations/mcp.json` | 当前系统可直接交给智能体 |
| `integrations/mcp.windows.json` | Windows：`powershell.exe` 调用 `run_mcp.ps1` |
| `integrations/mcp.macos.json` | macOS：`bash` 调用 `run_mcp.sh` |
| `integrations/mcp.linux.json` | Linux：`bash` 调用 `run_mcp.sh` |

在 Windows 上生成时，macOS 和 Linux 文件里的路径是 `__PROJECT_ROOT__`。把项目拷到对应系统后重新运行上面的命令，占位符会换成那台机器的绝对路径。

握手时框架会在 `initialize.clientInfo.name` 里带上自己的名字。服务器名始终是 `datamind`。标准输出只放 JSON-RPC。

## 调用顺序

1. `datamind_operation_begin`，读用 `mode=read`，写入用 `mode=write`。
2. 之后每个工具带上返回的 `operation_id`。
3. 入库先 `datamind_workspace_prepare`，由主智能体抽取三元组，再 `datamind_workspace_publish`。
4. 结束时 `datamind_operation_close`，释放历史快照租约。
5. 发布后要看新版本，必须新开一次读操作。

工具名、参数和权限校验由本项目的 `datamind/mcp.py` 提供。

同一份配置里的 `DATAMIND_PROFILE=default` 让所有智能体读写同一份 Workspace。要给某个部署单独划数据时，复制这份配置并只改 `DATAMIND_PROFILE`。这是数据分区，不是框架适配。

可选限制沿用上游环境变量：

- `DATAMIND_ACCESS_MODE=read`：这个进程只允许读。
- `DATAMIND_ENABLED_SURFACES`：JSON 数组，限制开放的数据面。
- `DATAMIND_MCP_CLIENT_NAME`：客户端没有上报名字时，说明里使用这个宿主名。

## 验证

```powershell
python -m unittest discover -s tests -v
```

这组测试检查项目结构和握手身份，不启动数据层。真正握手要等虚拟环境装好后，由智能体发起 `initialize` 和 `tools/list`。

更细的接入说明见 [docs/MCP_INTEGRATION.md](docs/MCP_INTEGRATION.md)。
