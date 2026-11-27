"""事件记忆：把成段的带时间的记录归并成事件库，可以按事件检索，也可以按订单号、时间段查看经过。

引擎在 linkeemem.events.engine，负责一个库：校验和归并记录，由模型写出标题、摘要和事实，检索。
本目录是它上面的一层：配置（config）、服务（service，管一个 profile 下的所有库和一条工作线程）、
工具定义（tools）、不调模型的检索（search）、memory_recall 的按问题路由（route）。

按需导入子模块：server.py 只拿工具定义和配置时不该顺带加载引擎和 numpy。
"""
