"""事件记忆的服务：事件库的管理、构建和检索。

事件库的连接只能由创建它的线程使用，一次构建又要跑上几分钟。所以每项操作
都排到一条专用线程上执行，工具调用只负责提交和等结果。LinKeeMem 的全部工具调用
本身排在同一条线程上，构建不能占住它，否则构建期间所有智能体的召回都会停住。

这一层之上是 MCP 工具（tools.py），之下是引擎（linkeemem.events.engine）：
引擎管一个库，这里管一个 profile 下的所有库。
"""
from __future__ import annotations

import json
import os
import queue
import threading
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from linkeemem.auth import _profile_name
from linkeemem.engine.core.logging import get_logger
from linkeemem.memory_port import SharedMemory
from linkeemem.events.config import (
    EMBED_KEY_ENV,
    LLM_KEY_ENV,
    LLM_RETRIES,
    PATH_EXTRA_ENV,
    Embedding,
    EventSettings,
    chat_transport,
)
from linkeemem.events.encoder import ProviderEncoder
from linkeemem.events.records import jsonl_records
from linkeemem.events.search import _index_for, describe, embed, rank_library
from linkeemem.events.search import forget as forget_index
from linkeemem.events.search import search as search_grouped
from linkeemem.events.engine import EventLibrary, LibraryLockedError, LibraryNotBuiltError
from linkeemem.events.engine.memory.writer_lock import WriterBusyError
from linkeemem.events.engine.model_service import HTTPEncoder, ModelServiceError, make_encoder
from linkeemem.events.engine.online.grouper import OnlineGrouper

_log = get_logger("linkeemem.events")

DEFAULT_LIBRARY = "default"
DB_FILE = "memory.sqlite"
# 记下一个库是用哪个嵌入模型建的。换过模型之后，旧向量不能再用。
STATE_FILE = "linkeemem.json"
# event_add 一次最多接收的记录数。更多的分几次调用，或者用 jsonl_path。
MAX_INLINE_RECORDS = 2000
# 两种构建方式。group 只把记录归并成事件，不调用模型；full 在归并之后再用模型写出
# 标题、摘要、事实和长期记忆。
GROUP, FULL = "group", "full"
BUILD_MODES = (GROUP, FULL)
# 完整构建时每条观测大约要发多少次模型请求。实测 36 条观测用了 110 次。
REQUESTS_PER_OBSERVATION = 3

EMBEDDING_HINT = (
    "没有配置嵌入模型，事件记忆的构建和检索都要用它。最简单的做法是给 LinKeeMem 自己配上"
    "（LINKEE__EMBEDDING__PROVIDER 和 LINKEE__EMBEDDING__MODEL），事件记忆会沿用；"
    "只想给事件记忆配，就用 LINKEE_EVENT_EMBED_*。写入记录不受影响。"
)
LLM_HINT = (
    "没有配置生成用的模型，完整构建要用它写标题、摘要、事实和长期记忆："
    "在 .env 里填 LINKEE_LLM_BASE_URL、LINKEE_LLM_API_KEY、LINKEE_LLM_MODEL；"
    "或者调用 event_build 时传 mode=group，只归并记录，不调用模型。"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _reason(exc: BaseException) -> str:
    """把引擎的报错换成调用方照着做就能解决的一句话。"""
    text = str(exc)
    if isinstance(exc, WriterBusyError):
        return "另一个进程正在写这个事件库，稍后再试"
    if isinstance(exc, ModelServiceError):
        return f"模型服务故障（连不上、超时，或拒绝了密钥、地址、模型）：{text}"
    if isinstance(exc, LibraryLockedError):
        return "这个库已经开始构建，不能再写入记录。新数据请换一个库名"
    if isinstance(exc, LibraryNotBuiltError):
        return "这个事件库还不能按意思检索，先用 event_status 查看它走到了哪一步"
    return text


def _library(value: Any) -> str:
    name = str(value or "").strip() or DEFAULT_LIBRARY
    if not _profile_name(name):
        raise ValueError("库名只能包含字母、数字、点、下划线和减号")
    return name


def _build_mode(raw: Any, llm_configured: bool) -> tuple[str, str]:
    """要怎么构建，以及对传入值做过修正时的说明。

    不传时：配置了模型就用 full，没配就用 group。认不出来的值按不传处理。
    """
    wanted = str(raw or "").strip().lower()
    if wanted in BUILD_MODES:
        return wanted, ""
    chosen = FULL if llm_configured else GROUP
    note = "" if raw in (None, "") else f"mode={json.dumps(raw, ensure_ascii=False)} 无法识别，已按 {chosen} 处理"
    return chosen, note


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 直接写目标文件。有些沙箱拦截覆盖已存在文件的 rename，换名写入在这里行不通。
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=1)


class _Worker:
    """一条守护线程加一个队列，所有事件库调用都在这条线程上。

    用守护线程而不是线程池：构建跑到一半时进程退出，不会被它拖住。引擎的
    构建每一步都有记录，下次调用 event_build 会从断点续建。
    """

    def __init__(self, name: str) -> None:
        self._queue: queue.Queue[tuple[Callable[[], Any], Future] | None] = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def submit(self, fn: Callable[[], Any]) -> Future:
        future: Future = Future()
        self._queue.put((fn, future))
        return future

    def run(self, fn: Callable[[], Any]) -> Any:
        return self.submit(fn).result()

    def close(self) -> None:
        """做完排着的操作后退出。"""
        self._queue.put(None)

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            fn, future = item
            try:
                if not future.set_running_or_notify_cancel():
                    continue
                result = fn()
            except BaseException as exc:
                future.set_exception(exc)
                # 调用方可能已经不等了；先取一次，免得回收时再当作没人处理过打印一遍。
                future.exception()
            else:
                future.set_result(result)


class EventService:
    def __init__(self, memory: SharedMemory, settings: EventSettings, *,
                 encoder_factory: Callable[[Embedding], Any] | None = None) -> None:
        self.memory = memory
        self.settings = settings
        # 测试用它换掉本地嵌入模型。
        self._encoder_factory = encoder_factory
        self._worker: _Worker | None = None
        self._worker_lock = threading.Lock()
        self._job: dict[str, Any] | None = None
        self._job_lock = threading.Lock()
        # 第一次用到时才在库线程上确定：加载本地模型要几秒。
        self._embed: dict[str, Any] | None = None
        self._closed = False
        # 密钥交给环境变量，引擎按变量名去读，密钥不会写进事件库。
        if settings.llm_api_key:
            os.environ[LLM_KEY_ENV] = settings.llm_api_key
        if settings.embedding is not None and settings.embedding.api_key:
            os.environ[EMBED_KEY_ENV] = settings.embedding.api_key
        # 请求怎么发（同时几条、补哪些字段）随构建配置的 llm 段交给引擎，见 _config。
        self._transport = chat_transport(settings.llm_base_url)

    @property
    def tools_enabled(self) -> bool:
        return self.settings.tools

    # -- 写入 -----------------------------------------------------------------

    def add(self, *, library: Any = None, records: Any = None, jsonl_path: Any = None,
            user: Any = None) -> dict[str, Any]:
        library = _library(library)
        if (records is None) == (jsonl_path is None):
            raise ValueError("records 和 jsonl_path 二选一")
        notes: list[str] = []
        if records is not None:
            if not isinstance(records, list):
                raise ValueError("records 必须是数组")
            if len(records) > MAX_INLINE_RECORDS:
                more = len(records) - MAX_INLINE_RECORDS
                notes.append(f"一次最多写入 {MAX_INLINE_RECORDS} 条，多出的 {more} 条未写入；更多记录请用 jsonl_path")
                records = records[:MAX_INLINE_RECORDS]
            if not records:
                raise ValueError("records 是空的")
            source = [(f"records[{index}]", record) for index, record in enumerate(records)]
        else:
            # 生成器：文件在库线程上才打开，大文件逐行读。
            source = jsonl_records(self._allowed_path(jsonl_path))
        self._require_idle()
        profile = self.memory.profile
        return self._run(lambda: self._add(profile, library, source, user, notes))

    def _add(self, profile: str, library: str, source: Any, user: Any, notes: list[str]) -> dict[str, Any]:
        path = self._path(profile, library, create=True)
        try:
            with self._open(path) as mem:
                counts = mem.add_labelled(source, None if user is None else str(user))
                started = mem.is_started
        except ValueError as exc:
            raise ValueError(f"记录不合法，这一批都没有写入。{exc}") from None
        body = {"library": library, "profile": profile, "records": counts["records"],
                "observations": counts["observations"], "isStarted": started}
        if notes:
            body["note"] = "；".join(notes)
        return body

    # -- 构建 -----------------------------------------------------------------

    def build(self, *, library: Any = None, mode: Any = None) -> dict[str, Any]:
        library = _library(library)
        if self._running():
            raise ValueError(f"已有构建在进行（事件库 {self._job['library']}），用 event_status 查看进度，结束后再启动下一个")
        wanted, note = _build_mode(mode, self.settings.llm_configured)
        profile = self.memory.profile
        path = self._path(profile, library)
        if not path.exists():
            raise ValueError(f"事件库 {library} 还不存在，先用 event_add 写入记录")
        worker = self._db()
        prelude = worker.run(lambda: self._prebuild(path, wanted))
        body: dict[str, Any] = {"library": library, "profile": profile, **prelude}
        if prelude["status"] != "ready":
            return body
        job = {"library": library, "profile": profile, "mode": wanted, "state": "running",
               "startedAt": _now(), "progress": None}
        with self._job_lock:
            # 检查和登记放在一起：两个同时到达的构建请求只有一个能排上。
            if self._running():
                raise ValueError("已有构建在进行，用 event_status 查看进度，结束后再启动下一个")
            self._job = job
        worker.submit(lambda: self._build(job, path, wanted))
        body["status"] = "running"
        if wanted == FULL:
            # 完整构建的花费随记录数增长，启动之前先把要发多少次模型请求说清楚。
            note = "；".join(part for part in (note, f"完整构建要调用模型，预计约 {prelude['estimatedModelRequests']} 次请求") if part)
        if note:
            body["note"] = note
        return body

    def _prebuild(self, path: Path, mode: str) -> dict[str, Any]:
        """构建前的检查。在工具调用里就报错，而不是等到后台任务失败。"""
        config, encoder = self._config(llm=(mode == FULL))
        self._check_pin(path)
        try:
            with self._open(path, config=config, encoder=encoder) as mem:
                built, started = mem.is_built, mem.is_started
                counts = mem.count()
        except RuntimeError as exc:
            raise ValueError(_reason(exc)) from None
        if built:
            return {"status": "built", "mode": FULL, "events": counts["events"]}
        if counts["observations"] == 0:
            raise ValueError("这个事件库还没有记录，先用 event_add 写入")
        if mode == GROUP and started:
            # 记录已经归并过，再归并一次不会有变化，不用起后台任务。
            self._mark_built(path, GROUP)
            return {"status": "grouped", "mode": GROUP, "events": counts["events"]}
        self._pin(path)
        ready: dict[str, Any] = {"status": "ready", "mode": mode, "observations": counts["observations"],
                                 "resumed": started}
        if mode == FULL:
            ready["estimatedModelRequests"] = counts["observations"] * REQUESTS_PER_OBSERVATION
        return ready

    def _build(self, job: dict[str, Any], path: Path, mode: str) -> None:
        def progress(info: dict[str, Any]) -> None:
            job["progress"] = {**info, "at": _now()}

        # 从这里开始每一步都可能失败，而 job 已经登记为 running：任何异常都要落到 job 上，
        # 否则它会永远停在“进行中”，之后所有操作都被拒。
        try:
            config, encoder = self._config(llm=(mode == FULL))
            _log.info("event_build_started", extra={"library": job["library"], "profile": job["profile"], "mode": mode})
            if mode == GROUP:
                report = self._group(path, config, encoder)
            else:
                with self._open(path, config=config, encoder=encoder) as mem:
                    report = mem.build(progress=progress)
            self._mark_built(path, mode)
        except Exception as exc:  # noqa: BLE001 - 后台任务：原因交给 event_status
            job.update(state="failed", error=_reason(exc), canResume=not isinstance(exc, ValueError),
                       finishedAt=_now())
            _log.warning("event_build_failed", extra={"library": job["library"], "mode": mode, "reason": str(exc)})
        else:
            job.update(state="done", report=report, finishedAt=_now())
            _log.info("event_build_done", extra={"library": job["library"], "mode": mode, "sage": report.get("sage")})
        finally:
            # 事件的归属改过了，只归并的库用的检索索引不能留到下一次。
            forget_index(path)

    def _group(self, path: Path, config: dict[str, Any], encoder: Any) -> dict[str, Any]:
        """只归并：按订单号、实体和嵌入相似度把记录归成事件，不调用模型。

        这是完整构建的第一步。之后随时可以用 full 接着做，已经归并过的部分不会重来。
        """
        with self._open(path, config=config, encoder=encoder) as mem:
            engine = OnlineGrouper(mem.memory, mem.formation, encoder=encoder)
            engine.replay()
            counts = mem.count()
        return {"status": "grouped", "observations": counts["observations"], "events": counts["events"]}

    # -- 查看 -----------------------------------------------------------------

    def status(self, *, library: Any = None) -> dict[str, Any]:
        selected = None if library is None else _library(library)
        body: dict[str, Any] = {
            "profile": self.memory.profile,
            "tools": self.settings.tools,
            "embedding": self._embedding_info(),
            "llm": {
                "configured": self.settings.llm_configured, "model": self.settings.llm_model,
                "concurrency": self._transport["concurrency"],
                "extraBody": self._transport["extraBody"] or None,
                "extraBodyAutomatic": self._transport["extraBodyAutomatic"],
                **({"note": self._transport["note"]} if self._transport["note"] else {}),
            },
            # memory_recall 自动带事件的方式：auto 按问题判断，always 每次都带，off 不带。
            "route": {"mode": self.settings.route,
                      **({"note": self.settings.route_note} if self.settings.route_note else {})},
            "build": self._snapshot(),
            "libraries": [],
        }
        if self._running():
            # 库线程正忙着构建，这里不碰它：只列出库名。
            names = self._names()
            if selected is not None:
                if selected not in names:
                    raise ValueError(f"事件库 {selected} 不存在")
                names = [selected]
            body["libraries"] = [{"name": name} for name in names]
            body["note"] = "正在构建，各库的详情要等构建结束"
            return body
        profile = self.memory.profile
        body["libraries"] = self._run(lambda: self._states(profile, selected))
        return body

    def search(self, *, library: Any = None, query: Any = "", top_k: int = 20,
               as_text: bool = True) -> dict[str, Any]:
        library = _library(library)
        query = str(query or "").strip()
        if not query:
            raise ValueError("缺少 query")
        self._require_idle()
        profile = self.memory.profile
        path = self._require_library(profile, library)

        def run() -> dict[str, Any]:
            config, encoder = self._config(llm=False)
            self._check_pin(path)
            with self._open(path, config=config, encoder=encoder) as mem:
                if not mem.is_started:
                    raise ValueError(self._why_unsearchable())
                if mem.is_built:
                    result = mem.search(query, top_k=top_k, as_text=bool(as_text))
                else:
                    # 只归并的库还没有模型写出的标题和摘要，用记录自己的向量检索。
                    # 用远程向量服务时没有注入编码器，按引擎自己的配置建一个，和引擎自带的检索同一做法。
                    encoder = mem.encoder or make_encoder(mem.sage_settings["embedding"])
                    result = search_grouped(mem.memory, encoder, query, top_k=top_k, as_text=bool(as_text))
            return {**result, "library": library, "profile": profile}

        return self._run(run)

    def search_events(self, *, query: str, top_k: int) -> dict[str, Any] | None:
        """事件这一维度：把当前 profile 里所有能检索的库放在一起找事件，不调用模型。

        给 memory_recall 自动带上事件用，所以不让错误冒出去：查不了的库跳过，原因放在返回里。
        一个能查的库都没有时返回 None；否则返回 {"events": [...], "problem": 没查出事件时的原因}。
        """
        if self._running():
            # 库线程正忙着构建，排进去要等它跑完。这次不带事件就是了。
            return {"events": [], "problem": f"事件库 {self._job['library']} 正在构建"}
        profile = self.memory.profile
        return self._run(lambda: self._search_events(profile, query, top_k))

    def _search_events(self, profile: str, query: str, top_k: int) -> dict[str, Any] | None:
        names = self._names(profile)
        if not names:
            return None
        config, encoder = self._config(llm=False)
        # (得分, 单号是否被点到, 开始时间, 库名, 索引, 事件 id)
        found: list[tuple[float, bool, str, str, Any, str]] = []
        problem, raw = "", None
        for name in names:
            try:
                ranked, raw = self._rank_one(profile, name, config, encoder, query, top_k, raw)
            except Exception as exc:  # noqa: BLE001 - 一个库查不了不影响别的库，原因带回给调用方
                _log.warning("event_lookup_skipped", extra={"library": name, "reason": str(exc)})
                problem = problem or f"事件库 {name} 没能查：{_reason(exc)}"
                continue
            found.extend(ranked)
        if not found:
            return {"events": [], "problem": problem} if problem else None
        # 单号被问题点到的事件最前，其余按得分，分数相同的开始时间早的在前。
        found.sort(key=lambda item: (not item[1], -item[0], item[2]))
        events = [{**describe(index, event_id, score), "library": name}
                  for score, _, _, name, index, event_id in found[:top_k]]
        return {"events": events, "problem": ""}

    def _rank_one(self, profile: str, name: str, config: dict[str, Any], encoder: Any, query: str,
                  top_k: int, raw: Any) -> tuple[list[tuple[float, bool, str, str, Any, str]], Any]:
        """一个库里最靠前的几个事件。raw 是问题的向量：第一个库算过之后，后面的库直接用。"""
        path = self._path(profile, name)
        self._check_pin(path)
        with self._open(path, config=config, encoder=encoder) as mem:
            if not mem.is_started:
                return [], raw
            index = _index_for(mem.memory)
            # 用远程向量服务时没有注入编码器，按引擎自己的配置建一个，和引擎自带的检索同一做法。
            library_encoder = mem.encoder or make_encoder(mem.sage_settings["embedding"])
            if raw is None:
                raw = embed(library_encoder, query)
            ranked = rank_library(index, library_encoder, query, raw=raw)[:top_k]
        return ([(score, named, index.events[event_id]["start_time"], name, index, event_id)
                 for event_id, score, named in ranked], raw)

    @staticmethod
    def _why_unsearchable() -> str:
        return "这个事件库还没有构建，先调用 event_build"

    def read(self, *, library: Any = None, event_id: Any = None, start: Any = None, end: Any = None,
             entity: Any = None, anchor: Any = None, limit: int = 20, include_facts: bool = True,
             include_observations: bool = False, include_raw: bool = False,
             include_long_memories: bool = False) -> dict[str, Any]:
        library = _library(library)
        self._require_idle()
        profile = self.memory.profile
        path = self._require_library(profile, library)
        text = lambda value: str(value).strip() if value not in (None, "") else None  # noqa: E731
        filters = {
            "event_id": text(event_id), "start": text(start), "end": text(end), "entity": text(entity),
            "anchor": text(anchor), "limit": limit, "include_facts": bool(include_facts),
            "include_observations": bool(include_observations), "include_raw": bool(include_raw),
            "include_long_memories": bool(include_long_memories),
        }

        def run() -> dict[str, Any]:
            note = ""
            with self._open(path) as mem:
                if (mem.is_started and not mem.is_built
                        and not (filters["include_raw"] or filters["include_observations"])):
                    # 只归并的库没有标题和摘要，不附上记录的话返回里几乎看不到内容。
                    filters["include_raw"] = True
                    note = "这个库只归并了记录，没有标题和摘要，已附上原始记录"
                result = mem.read(**filters)
            if note:
                result["note"] = note
            return {**result, "library": library, "profile": profile}

        return self._run(run)

    # -- 库线程上的内部实现 ---------------------------------------------------

    def _embedding(self) -> dict[str, Any]:
        """引擎用的嵌入：配置片段和编码器。只在库线程上调用，第一次会加载本地模型。"""
        if self._embed is not None:
            return self._embed
        plan = self.settings.embedding
        if plan is None:
            self._embed = {"section": None, "encoder": None, "model": "", "dimension": 0}
            return self._embed
        section: dict[str, Any] = {"batch_size": 32, "timeout": 60, "retries": 2, "api_key_env": EMBED_KEY_ENV}
        if plan.remote:
            # 与 LinKeeMem 的向量服务同一写法：地址带不带 /v1 都可以，拼出来只有一个。
            base = plan.api_base.rstrip("/")
            if not base.endswith("/v1"):
                base += "/v1"
            section.update(base_url=base[: -len("/v1")], path="/v1/embeddings", model=plan.model)
            section["dimension"] = plan.dimension or _probe(section)
            self._embed = {"section": section, "encoder": None, "model": plan.model,
                           "dimension": section["dimension"]}
        else:
            try:
                encoder = (self._encoder_factory(plan) if self._encoder_factory
                           else ProviderEncoder(_load_provider(plan)))
            except Exception as exc:  # noqa: BLE001 - 配置和模型目录的问题都换算成一句能照着做的话
                raise ValueError(f"本地嵌入模型用不了：{exc}") from exc
            self._embed = {"section": {**section, "base_url": "local", "path": "/v1/embeddings",
                                       "model": encoder.model, "dimension": encoder.dimension},
                           "encoder": encoder, "model": encoder.model, "dimension": encoder.dimension}
        return self._embed

    def _embedding_info(self) -> dict[str, Any]:
        """给 event_status 看的嵌入概况，不加载模型。"""
        plan = self.settings.embedding
        if plan is None:
            return {"configured": False, "note": self.settings.embedding_note or "没有配置嵌入模型",
                    "howToConfigure": EMBEDDING_HINT}
        info: dict[str, Any] = {"configured": True, "provider": plan.provider, "source": plan.source,
                                "model": plan.shown, "dimension": plan.dimension or None}
        if self._embed is not None and self._embed.get("section"):
            info["dimension"] = self._embed["dimension"]
        return info

    def _config(self, *, llm: bool) -> tuple[dict[str, Any], Any]:
        embedding = self._embedding()
        if embedding["section"] is None:
            raise ValueError(self.settings.embedding_note or EMBEDDING_HINT)
        config: dict[str, Any] = {"embedding": dict(embedding["section"])}
        if llm:
            if not self.settings.llm_configured:
                raise ValueError(LLM_HINT)
            # 请求怎么发（同时几条、补哪些字段）也在这里交给引擎；续建不比较 llm 段，中途可以调整。
            config["llm"] = {"base_url": self.settings.llm_base_url, "model": self.settings.llm_model,
                             "api_key_env": LLM_KEY_ENV, "retries": LLM_RETRIES,
                             "chat_concurrency": self._transport["concurrency"],
                             "chat_extra_body": dict(self._transport["extraBody"])}
        return config, embedding["encoder"]

    def _pin(self, path: Path) -> None:
        state_file = path.parent / STATE_FILE
        if state_file.exists():
            return
        plan = self.settings.embedding
        _write_json(state_file, {
            "version": 1, "library": path.parent.name, "startedAt": _now(),
            "embedding": {"model": self._embed["model"], "dimension": self._embed["dimension"],
                          "provider": plan.provider if plan else "", "source": plan.source if plan else ""},
            "llmModel": self.settings.llm_model,
        })

    def _mark_built(self, path: Path, mode: str) -> None:
        state_file = path.parent / STATE_FILE
        state = _read_json(state_file)
        state.update(buildMode=mode, builtAt=_now())
        _write_json(state_file, state)

    def _check_pin(self, path: Path) -> None:
        pinned = _read_json(path.parent / STATE_FILE).get("embedding") or {}
        if not pinned:
            return
        same = (pinned.get("model") == self._embed["model"]
                and int(pinned.get("dimension") or 0) == self._embed["dimension"])
        if not same:
            raise ValueError(
                "这个库是用另一个嵌入模型建的（建库时：{}，{} 维；当前：{}，{} 维）。向量不能跨模型复用："
                "换回原来的模型，或者换一个库名重新写入和构建".format(
                    pinned.get("model"), pinned.get("dimension"), self._embed["model"], self._embed["dimension"]))

    def _states(self, profile: str, selected: str | None) -> list[dict[str, Any]]:
        states = []
        for name in self._names(profile):
            if selected is not None and name != selected:
                continue
            path = self._path(profile, name)
            try:
                with self._open(path) as mem:
                    counts = mem.count()
                    built, started = mem.is_built, mem.is_started
                    state = {"name": name, "isStarted": started, "isBuilt": built,
                             # written：只写入；grouped：已归并成事件，还没有标题和摘要；built：完整构建过
                             "stage": "built" if built else "grouped" if started else "written",
                             # 归并过就能按意思检索：完整构建过的带标题和摘要，只归并的返回原始记录。
                             "searchable": started,
                             # 完整构建过就是 full；还没构建完的库看状态文件里记的是哪一种。
                             "mode": FULL if built else _read_json(path.parent / STATE_FILE).get("buildMode"),
                             "records": counts["raw_records"], "observations": counts["observations"],
                             "events": counts["events"]}
            except Exception as exc:  # noqa: BLE001 - 一个库打不开不影响看其他的
                state = {"name": name, "error": _reason(exc)}
            states.append(state)
        if selected is not None and not states:
            raise ValueError(f"事件库 {selected} 不存在")
        return states

    # -- 路径与线程 -----------------------------------------------------------

    def _root(self, profile: str) -> Path:
        from linkeemem.engine.mcp import load_settings

        return load_settings(profile).data.storage_dir / "events"

    def _names(self, profile: str | None = None) -> list[str]:
        root = self._root(profile or self.memory.profile)
        if not root.is_dir():
            return []
        return sorted(path.name for path in root.iterdir() if path.is_dir() and (path / DB_FILE).exists())

    def _path(self, profile: str, library: str, *, create: bool = False) -> Path:
        directory = self._root(profile) / library
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        return directory / DB_FILE

    def _require_library(self, profile: str, library: str) -> Path:
        path = self._path(profile, library)
        if not path.exists():
            raise ValueError(f"事件库 {library} 不存在，先用 event_add 写入记录")
        return path

    def _allowed_path(self, raw: Any) -> Path:
        text = str(raw or "").strip()
        if not text:
            raise ValueError("缺少 jsonl_path")
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise ValueError(f"jsonl_path 必须是绝对路径：{text}")
        path = path.resolve()
        roots = [self._root(self.memory.profile)]
        roots += [Path(item.strip()).expanduser() for item in os.environ.get(PATH_EXTRA_ENV, "").split(os.pathsep)
                  if item.strip()]
        allowed = [os.path.normcase(str(root.resolve())) for root in roots]
        target = os.path.normcase(str(path))
        if not any(target.startswith(root.rstrip("\\/") + os.sep) for root in allowed):
            raise ValueError(f"jsonl_path 只能放在事件库目录（{roots[0]}）里，或在 {PATH_EXTRA_ENV} 列出的目录里")
        if not path.is_file():
            raise ValueError(f"jsonl_path 不是文件：{path}")
        return path

    @staticmethod
    def _open(path: Path, *, config: dict[str, Any] | None = None, encoder: Any = None) -> EventLibrary:
        # 每次操作打开、用完就关，连接只在库线程上出现和消失。
        return EventLibrary(str(path), config=config, encoder=encoder)

    def _db(self) -> _Worker:
        with self._worker_lock:
            if self._closed:
                raise ValueError("事件记忆服务已经关闭")
            if self._worker is None:
                self._worker = _Worker("linkeemem-events")
            return self._worker

    def _run(self, fn: Callable[[], Any]) -> Any:
        try:
            return self._db().run(fn)
        except WriterBusyError as exc:
            raise ValueError(_reason(exc)) from None
        except ModelServiceError as exc:
            raise ValueError(f"{_reason(exc)}。模型恢复后再调用一次 event_build，会从断点续建") from None
        except RuntimeError as exc:
            raise ValueError(_reason(exc)) from None

    def _running(self) -> bool:
        return self._job is not None and self._job["state"] == "running"

    def _snapshot(self) -> dict[str, Any] | None:
        job = self._job
        return dict(job) if job is not None else None

    def _require_idle(self) -> None:
        if self._running():
            raise ValueError(f"事件库 {self._job['library']} 正在构建，构建期间不能写入或检索；用 event_status 查看进度")

    def close(self) -> None:
        """不再接收新的操作。正在跑的构建不被打断：它所在的线程随进程一起结束，下次会续建。"""
        with self._worker_lock:
            self._closed = True
            worker, self._worker = self._worker, None
        if worker is not None:
            worker.close()


def _load_provider(plan: Embedding) -> Any:
    from linkeemem.engine.capabilities.embedding.factory import build_embedding
    from linkeemem.engine.config import EmbeddingConfig

    return build_embedding(EmbeddingConfig(provider=plan.provider, model=plan.model_dir))


def _probe(section: dict[str, Any]) -> int:
    """向量服务的维度没有配置时，用一句话问一次。"""
    try:
        return len(HTTPEncoder(section).encode(["dimension"])[0])
    except Exception as exc:  # noqa: BLE001 - 连不上和配错了都指向同一件事：没能拿到维度
        raise ValueError(
            f"没能从向量服务拿到维度，构建和检索需要先知道它：{exc}。可以直接写明 LINKEE_EVENT_EMBED_DIMENSION"
        ) from exc
