"""事件记忆的运行参数。模型沿用 LINKEE_LLM_*，嵌入可以单独配。

事件库的归并和检索都离不开向量，而 LinKeeMem 自己的记忆条目默认只按关键词召回。
两者用的是同一组配置时，给事件记忆配上向量会顺带改变记忆条目的召回方式，
前后对比就不干净了。所以 LINKEE_EVENT_EMBED_* 优先，没有单独配时才沿用
LINKEE__EMBEDDING__*。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from linkeemem.evolution.config import Settings

# 引擎按变量名到环境变量里读密钥，配置里只放变量名，密钥不会写进事件库。这两个名字只有本进程使用。
LLM_KEY_ENV = "LINKEE_EVENT_LLM_API_KEY"
EMBED_KEY_ENV = "LINKEE_EVENT_EMBEDDING_API_KEY"
# jsonl_path 除了事件库自己的目录，还允许放在这些目录里，多个目录用 os.pathsep 分隔。
PATH_EXTRA_ENV = "LINKEE_EVENT_PATH_EXTRA"

# 引擎的构建默认从 8 条线程同时请求模型，这是按它自己的网关调的。有的服务遇到这样的
# 突发会直接限流（HTTP 429），整个构建随之暂停，所以这里默认收窄到 2，可以改。
LLM_CONCURRENCY_ENV = "LINKEE_EVENT_LLM_CONCURRENCY"
DEFAULT_LLM_CONCURRENCY = 2
# 模型服务出错时，引擎默认一共试 3 次。限流往往要过几秒才恢复，多给两次。
LLM_RETRIES = 4
# 要补进每次模型请求的字段，一个 JSON 对象。
LLM_EXTRA_BODY_ENV = "LINKEE_EVENT_LLM_EXTRA_BODY"
# memory_recall 要不要另外查事件库：auto 按问题判断，always 每次都查，off 不查。
ROUTE_ENV = "LINKEE_EVENT_ROUTE"
AUTO, ALWAYS, OFF = "auto", "always", "off"
ROUTES = (AUTO, ALWAYS, OFF)
DEFAULT_ROUTE = AUTO
# 引擎本来就不想要思考过程：请求里带 enable_thinking=false，提示词以 /no_think 开头。
# 那是 vLLM 的写法，下面这些服务不认，要换成它们自己的字段，否则每次请求都先推理上几千个 token。
THINKING_OFF_HOSTS = ("bigmodel.cn",)
THINKING_OFF_BODY = {"thinking": {"type": "disabled"}}

# 在本进程里算向量、不需要地址和密钥的 provider，与 engine/capabilities/embedding 的说法一致。
LOCAL_PROVIDERS = frozenset({"local_onnx", "huggingface"})


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "on", "yes", "y"}


def _positive(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _route(value: Any) -> tuple[str, str]:
    """memory_recall 的路由方式，以及对传入值做过修正时的说明。"""
    wanted = str(value or "").strip().lower() or DEFAULT_ROUTE
    if wanted in ROUTES:
        return wanted, ""
    return DEFAULT_ROUTE, f"{ROUTE_ENV}={json.dumps(value, ensure_ascii=False)} 无法识别，已按 {DEFAULT_ROUTE} 处理"


@dataclass(frozen=True)
class Embedding:
    """事件记忆用的嵌入模型。

    remote 为真时由引擎请求向量服务，否则复用进程里已经加载的本地模型。
    """

    provider: str
    remote: bool
    # "event"：来自 LINKEE_EVENT_EMBED_*；"linkeemem"：沿用了 LinKeeMem 自己的向量配置。
    source: str
    model: str = ""
    model_dir: str = ""
    api_base: str = ""
    # 0 表示要等模型加载、或探测过向量服务之后才知道。
    dimension: int = 0
    api_key: str = field(default="", repr=False)

    @property
    def shown(self) -> str:
        return self.model_dir if self.model_dir else self.model


@dataclass(frozen=True)
class EventSettings:
    tools: bool
    llm_configured: bool
    llm_base_url: str
    llm_model: str
    llm_api_key: str = field(default="", repr=False)
    embedding: Embedding | None = None
    # 配了但配不全时，说明缺什么。
    embedding_note: str = ""
    # memory_recall 另外查事件库的方式：auto、always、off。
    route: str = AUTO
    route_note: str = ""


def load_event_settings(evolution: Settings) -> EventSettings:
    embedding, note = _own_embedding()
    if embedding is None and not note:
        embedding, note = _shared_embedding()
    route, route_note = _route(os.environ.get(ROUTE_ENV))
    return EventSettings(
        tools=_flag(os.environ.get("LINKEE_EVENT_TOOLS")),
        llm_configured=evolution.llm_configured,
        llm_base_url=evolution.llm_base_url,
        llm_model=evolution.llm_model,
        llm_api_key=evolution.llm_api_key,
        embedding=embedding,
        embedding_note=note,
        route=route,
        route_note=route_note,
    )


_OWN_KEYS = ("PROVIDER", "MODEL", "API_BASE", "API_KEY", "DIMENSION")


def chat_transport(llm_base_url: str) -> dict[str, Any]:
    """发给模型服务的请求怎么发：同时发几条，补哪些字段。

    两项随构建配置的 llm 段交给引擎，但引擎续建时不比较这一段，所以中途调整不影响续建。
    返回值里带 note 时，说明有配置写错了，已经按默认值处理。
    """
    note = ""
    raw = os.environ.get(LLM_CONCURRENCY_ENV, "").strip()
    concurrency = DEFAULT_LLM_CONCURRENCY
    if raw:
        try:
            concurrency = int(raw)
            if concurrency < 1:
                note = f"{LLM_CONCURRENCY_ENV}={raw} 小于 1，已按默认的 {DEFAULT_LLM_CONCURRENCY} 处理"
                concurrency = DEFAULT_LLM_CONCURRENCY
        except ValueError:
            note = f"{LLM_CONCURRENCY_ENV}={raw} 不是整数，已按默认的 {DEFAULT_LLM_CONCURRENCY} 处理"
    extra_raw = os.environ.get(LLM_EXTRA_BODY_ENV, "").strip()
    automatic = False
    extra: dict[str, Any] = {}
    if extra_raw:
        try:
            parsed = json.loads(extra_raw)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            note = "；".join(part for part in (note, f"{LLM_EXTRA_BODY_ENV} 不是 JSON 对象，已忽略") if part)
        else:
            extra = parsed
    if not extra_raw and any(host in llm_base_url for host in THINKING_OFF_HOSTS):
        extra, automatic = dict(THINKING_OFF_BODY), True
    return {"concurrency": concurrency, "extraBody": extra, "extraBodyAutomatic": automatic, "note": note}


def _own_embedding() -> tuple[Embedding | None, str]:
    """LINKEE_EVENT_EMBED_*。一项都没填，表示没有为事件记忆单独配。"""
    values = {key: os.environ.get(f"LINKEE_EVENT_EMBED_{key}", "").strip() for key in _OWN_KEYS}
    if not any(values.values()):
        return None, ""
    provider = values["PROVIDER"].lower()
    if provider in LOCAL_PROVIDERS:
        if not values["MODEL"]:
            return None, "LINKEE_EVENT_EMBED_PROVIDER 选了本地模型，但 LINKEE_EVENT_EMBED_MODEL 没有填模型目录"
        return Embedding(provider, False, "event", model_dir=values["MODEL"]), ""
    # 其余情况都按 OpenAI 兼容的向量服务处理，PROVIDER 可以不填。
    missing = [f"LINKEE_EVENT_EMBED_{key}" for key in ("API_BASE", "MODEL") if not values[key]]
    if missing:
        return None, f"向量服务配置不全，缺少 {'、'.join(missing)}"
    return Embedding("openai", True, "event", model=values["MODEL"], api_base=values["API_BASE"],
                     dimension=_positive(values["DIMENSION"]), api_key=values["API_KEY"]), ""


def _shared_embedding() -> tuple[Embedding | None, str]:
    """LinKeeMem 自己的向量配置。没有为向量召回配本地模型或服务地址时，等于没配。"""
    try:
        from linkeemem.engine.config import Settings as EngineSettings

        config = EngineSettings().embedding
    except Exception:  # noqa: BLE001 - 读不出配置就按没配处理，记忆条目的召回照常工作
        return None, ""
    if config.provider in LOCAL_PROVIDERS:
        if not str(config.model).strip():
            return None, ""
        return Embedding(config.provider, False, "linkeemem", model_dir=str(config.model)), ""
    if config.api_base is None:
        return None, ""
    key = config.api_key
    return Embedding("openai", True, "linkeemem", model=config.model, api_base=str(config.api_base),
                     dimension=_positive(config.dimension),
                     api_key=key.get_secret_value() if hasattr(key, "get_secret_value") else str(key or "")), ""
