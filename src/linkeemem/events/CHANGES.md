# 本地改动

`engine/` 下的代码取自 OS-Memory 1.0.0（https://github.com/TongmingLAIC/OS-Memory，2026-11-26 从 main 分支下载的源码），
版权归原作者，许可证和署名见同目录的 `LICENSE` 和 `NOTICE`。并入 LinKeeMem 时做了下面这些改动，每个源文件开头都有声明。

## 结构

- 只保留用到的 23 个模块。去掉了独立的 MCP 服务、命令行导入和校验工具、评测基准代码、只读连接工具和 HTML 看板。
- 包名改为 `linkeemem.events.engine`。`api.py` 改名 `library.py`，`config.py` 改名 `settings.py`，
  `standardization.py` 改名 `model_service.py`，`online/engine.py` 改名 `online/grouper.py`，
  `online/hyperos_retrieval.py` 改名 `online/graph_retrieval.py`。
- 类名：`HyperMemory` 改为 `EventLibrary`，`OnlineHyperMem` 改为 `OnlineGrouper`，`HyperOSRetriever` 改为 `GraphRetriever`。
- 写进库里的版本串、记录 id 的前缀、环境变量名、提示词和注释里的产品名一并更换。
  表名、元数据键、事件 id 前缀和文件头标记没有变，改名前构建的事件库照样能检索和浏览。

## 行为

- 写锁支持 Windows，用 `msvcrt.locking` 锁旁车文件，协议不变。
- `EventLibrary` 接受可选的 `encoder`，复用进程里已经加载的嵌入模型。
- `EventLibrary` 新增 `formation`、`sage_settings`、`encoder` 三个只读属性和 `add_labelled` 方法
  （按调用方给的名字报告不合格的记录）；新增 `LibraryLockedError`、`LibraryNotBuiltError` 两个异常，
  代替原来靠报错文字区分的两种状态。`EventMemory` 新增 `connection` 属性。
- 模型请求的并发上限和要补进请求体的字段，改由 `llm` 配置段的 `chat_concurrency`、`chat_extra_body` 传入，
  不再从环境变量读。
- 去掉了评测基准用的两种输入格式（`atomic_bundle`、`pmm`）的入口，以及看板导出。
