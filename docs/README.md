# LinkeeMem 文档

本页是仓库内文档的索引。安装、接入和使用的完整说明在根目录的 [README.zh-CN.md](../README.zh-CN.md)（简体中文）和 [README.md](../README.md)（English），两份内容一一对应。`docs/` 下的文档以中文为主。

This page indexes the documents in this repository. The full overview is in the root [README.md](../README.md) (English) and [README.zh-CN.md](../README.zh-CN.md) (Simplified Chinese). The documents under `docs/` are written in Chinese.

## 按需求查找

| 想做什么 | 看哪里 |
| --- | --- |
| 安装、配置、启动 | [README.zh-CN.md · 快速开始](../README.zh-CN.md#quick-start) |
| 把智能体接进来 | [README.zh-CN.md · 接入智能体](../README.zh-CN.md#connect)；智能体加载的约定见 [skills/linkeemem/SKILL.md](../skills/linkeemem/SKILL.md) |
| 了解有哪些工具、数据落在哪、一次对话怎么用 | [开发者同步说明](开发者同步说明.md) |
| 作为操作系统厂商对接 | [操作系统对接说明](操作系统对接说明.md) |
| 部署到服务器、按团队隔离 | [README.zh-CN.md · 云端与团队](../README.zh-CN.md#cloud) |
| 备份、恢复、清空 | [README.zh-CN.md · 运维](../README.zh-CN.md#operations) |
| 压测、排查变慢、升级 MCP SDK | [开发与排查](开发与排查.md) |
| 参与贡献 | [CONTRIBUTING.md](../CONTRIBUTING.md)、[AGENTS.md](../AGENTS.md) |
| 报告安全问题 | [SECURITY.md](../SECURITY.md) |
| 了解许可 | [LICENSING.md](../LICENSING.md)、[LICENSE](../LICENSE)、[NOTICE](../NOTICE) |

## 专题文档

| 文档 | 写给谁 | 内容 |
| --- | --- | --- |
| [开发者同步说明](开发者同步说明.md) | 维护和二次开发 LinkeeMem 的开发者 | 对着当前实现对齐四件事：如何部署、智能体如何接入、一次对话如何使用、背后的运行逻辑。另附数据位置、代码位置和待讨论事项。 |
| [操作系统对接说明](操作系统对接说明.md) | 操作系统厂商 | 操作系统作为 MCP 客户端把整理过的操作数据送进 LinkeeMem 的做法：对接后得到什么、运行条件、调用方式、沉淀时机接口、数据怎么送、建议的接入顺序，以及不要送入的内容。 |
| [开发与排查](开发与排查.md) | 维护者 | 用 `scripts/stress_memory.py` 压测，按阶段耗时排查变慢，升级 MCP SDK 的步骤和回滚办法。 |
| [企业存储与国产化适配开发文档](企业存储与国产化适配开发文档.md) | 维护者和企业交付开发者 | 轻量默认 + 可插拔后端 + 国产化适配的设计与后续开发方案：已完成的基础、存储接口与方言规则、多实例与高可用、国产数据库/OS/CPU 适配、企业安全运维、配置、迁移测试与里程碑。 |

## 仓库根目录的说明文件

| 文件 | 内容 |
| --- | --- |
| [README.zh-CN.md](../README.zh-CN.md) / [README.md](../README.md) | 项目介绍、架构、快速开始、接入、召回、云端与团队、运维、参与项目、贡献者、许可、致谢。中英两份，章节一一对应。 |
| [CONTRIBUTING.md](../CONTRIBUTING.md) | 如何参与：分支与 Pull Request、贡献类型与署名、AI 协助的贡献、提交前的检查。 |
| [AGENTS.md](../AGENTS.md) | 给 AI 编程代理看的仓库约定：工具、参数、并发、存储、第三方代码和文档的规矩。 |
| [SECURITY.md](../SECURITY.md) | 安全问题的私下报告方式。 |
| [LICENSING.md](../LICENSING.md) | 开源协议与商业授权的说明：Apache-2.0 允许什么、要求什么，第三方组件的边界。 |
| [LICENSE](../LICENSE) | Apache License 2.0 全文。 |
| [NOTICE](../NOTICE) | 引入的第三方代码声明。 |
| [skills/linkeemem/SKILL.md](../skills/linkeemem/SKILL.md) | 智能体加载的约定：什么时候检索、什么时候写入、怎么沉淀经验，个人版和企业版怎么选。 |

## 配置模板

| 文件 | 用途 |
| --- | --- |
| [.env.example](../.env.example) | 配置模板，逐项带注释。复制为 `.env` 后使用；真实的 `.env` 不进 Git。 |
| [integrations/mcp.windows.json](../integrations/mcp.windows.json)、[mcp.macos.json](../integrations/mcp.macos.json)、[mcp.linux.json](../integrations/mcp.linux.json) | 各系统本地 stdio 的 MCP 配置示例，保留 `__PROJECT_ROOT__` 占位。 |
| [integrations/mcp.remote.example.json](../integrations/mcp.remote.example.json) | 连接云端 HTTP 入口的 MCP 配置示例。 |

本机实际使用的 `integrations/mcp.json` 由 `scripts/render_mcp_config.py` 生成，带有本机绝对路径，不进 Git。

## 脚本

命令都用 `uv run --locked python scripts/<脚本>` 运行。

| 脚本 | 用途 |
| --- | --- |
| `run_mcp.py`、`run_mcp.ps1`、`run_mcp.sh` | 启动本地 stdio 的 MCP 服务，由 MCP 客户端拉起。 |
| `run_http.py`、`run_http.ps1`、`run_http.sh` | 启动云端 HTTP 入口。 |
| `render_mcp_config.py` | 按当前系统生成 `integrations/mcp.json`。 |
| `data_admin.py` | 备份、恢复、清空记忆库和经验库，或清空后灌入初始数据。 |
| `backfill_memory_vectors.py` | 给还没有向量的记忆补上向量。 |
| `stress_memory.py` | 在临时目录里压测，不碰 `data/`。 |
| `verify_memory_rules.py` | 在临时目录里端到端检查共享记忆的规则，逐项输出 PASS 或 FAIL。 |
| `issue_token.py` | 签发云端用的 RS256 令牌，或生成一对密钥。 |

## 写文档的约定

- 两份 README 同步修改，章节 id 相同；`docs/` 下的文档用中文。
- 按实现来写：工具名、配置项、脚本名以代码为准，写之前先核对。
- 公开文档只放通用说明和脱敏的示例。实际的 `.env`、令牌、密钥、内部部署细节和个人数据不进仓库。
