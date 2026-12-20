"""多端设备感知：统一解析接入设备、维护设备注册表，并按隐私边界向知识图谱投影拓扑关系。

三元身份分工：
- person：自然人归属（决定权限隔离、跨端去重与 supersedes 边界）
- device：物理终端（phone / watch / pc / ...）
- agent ：运行在设备上的软件或智能体（XiaoAi / WorkBuddy / KeeCo / ...）
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from filelock import FileLock

from linkeemem.paths import product_root

from linkeemem.request_trace import timed

DEVICE_TYPES = frozenset({"phone", "watch", "pc", "tablet", "speaker", "car", "server", "unknown"})
_TYPE_ALIASES = {
    "mobile": "phone",
    "smartphone": "phone",
    "cellphone": "phone",
    "iphone": "phone",
    "android_phone": "phone",
    "smartwatch": "watch",
    "wearable": "watch",
    "wrist": "watch",
    "band": "watch",
    "desktop": "pc",
    "laptop": "pc",
    "computer": "pc",
    "workstation": "pc",
    "mac": "pc",
    "macos": "pc",
    "windows": "pc",
    "linux": "pc",
    "ipad": "tablet",
    "pad": "tablet",
    "smart_speaker": "speaker",
    "home": "speaker",
    "vehicle": "car",
    "auto": "car",
    "cockpit": "car",
    "cloud": "server",
    "backend": "server",
    "bot": "server",
}
_PREFIX_RE = re.compile(
    r"^(phone|mobile|smartphone|watch|smartwatch|pc|desktop|laptop|tablet|pad|speaker|car|server)\s*[:/]\s*(.+)$",
    re.IGNORECASE,
)
_GENERIC_AGENTS = frozenset({"", "agent", "shared"})
_TOUCH_INTERVAL_SECONDS = 60.0

current_device: contextvars.ContextVar[DeviceContext | None] = contextvars.ContextVar("linkee_device", default=None)
current_request_headers: contextvars.ContextVar[Mapping[str, str] | None] = contextvars.ContextVar(
    "linkee_request_headers", default=None
)
current_client_info: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "linkee_client_info", default=None
)
current_stdio_auto_device: contextvars.ContextVar[bool] = contextvars.ContextVar("linkee_stdio_auto_device", default=False)


@dataclass(frozen=True)
class DeviceContext:
    id: str
    type: str = "unknown"
    name: str = ""
    platform: str = ""
    layer: str = "member"
    verified: bool = False
    source: str = ""

    def to_metadata(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "name": self.name or self.id,
        }
        if self.platform:
            payload["platform"] = self.platform
        return payload

    def to_public(self) -> dict[str, Any]:
        payload = self.to_metadata()
        payload["verified"] = bool(self.verified)
        return payload

    def to_json(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "type": self.type,
                "name": self.name,
                "platform": self.platform,
                "layer": self.layer,
                "verified": self.verified,
                "source": self.source,
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: str | None) -> DeviceContext | None:
        if not raw or not raw.strip():
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return cls.from_mapping(data)

    @classmethod
    def from_mapping(cls, data: Any, *, verified: bool | None = None, source: str = "") -> DeviceContext | None:
        if not isinstance(data, Mapping):
            return None
        device_id = _clean_id(data.get("id") or data.get("deviceId") or data.get("device_id"))
        device_type = normalize_device_type(data.get("type") or data.get("deviceType") or data.get("device_type"))
        name = _clean_text(data.get("name") or data.get("deviceName") or data.get("device_name"), 80)
        platform = _clean_text(data.get("platform") or data.get("devicePlatform") or data.get("device_platform"), 40)
        layer = normalize_device_layer(data.get("layer"))
        if not device_id:
            if name:
                device_id = _slug_id(device_type, name)
            elif device_type != "unknown":
                device_id = device_type
            else:
                return None
        return cls(
            id=device_id,
            type=device_type,
            name=name or device_id,
            platform=platform,
            layer=layer,
            verified=bool(data.get("verified")) if verified is None else bool(verified),
            source=source or str(data.get("source") or ""),
        )


def normalize_device_type(raw: Any) -> str:
    text = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not text:
        return "unknown"
    if text in DEVICE_TYPES:
        return text
    return _TYPE_ALIASES.get(text, "unknown")


def normalize_device_layer(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    return "team" if text == "team" else "member"


def _clean_id(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return text[:80]


def _clean_text(raw: Any, limit: int = 80) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return text[:limit]


def _decode_header_value(raw: Any, limit: int = 80) -> str:
    """支持直接 UTF-8 或 URL percent-encoding，避免中文设备名在 HTTP Header 中乱码。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "%" in text:
        try:
            text = unquote(text)
        except Exception:
            pass
    return text.strip()[:limit]


def _slug_id(device_type: str, name: str) -> str:
    compact = re.sub(r"\s+", "-", name.strip()).strip("-")
    if compact and len(compact) <= 64:
        prefix = f"{device_type}:" if device_type != "unknown" and not compact.lower().startswith(f"{device_type}:") else ""
        return f"{prefix}{compact}"[:80]
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]
    return f"{device_type}-{digest}"


def parse_client_info(client_info: Mapping[str, Any] | None) -> tuple[DeviceContext | None, str]:
    """从 MCP initialize 的 clientInfo 解析设备信息与软件/智能体名。

    支持三种写法：
    1. clientInfo.device 或 clientInfo.meta.device 结构化对象
    2. clientInfo.name 前缀约定，如 "watch:小米手表S4/XiaoAi" 或 "phone/XiaoAi"
    3. 普通名称（如 "WorkBuddy"），仅作为 agent，不猜测设备类型
    """
    if not isinstance(client_info, Mapping):
        return None, ""
    raw_name = _clean_text(client_info.get("name"), 120)
    agent_hint = raw_name[:80]

    # 1. 结构化扩展字段
    meta = client_info.get("meta") if isinstance(client_info.get("meta"), Mapping) else {}
    structured = client_info.get("device") if isinstance(client_info.get("device"), Mapping) else meta.get("device")
    if isinstance(structured, Mapping):
        parsed = DeviceContext.from_mapping(structured, verified=False, source="client_info")
        if parsed is not None:
            return parsed, agent_hint

    # 2. 前缀命名约定："<type>:<name>[/<agent>]" 或 "<type>/<agent>"
    if raw_name:
        match = _PREFIX_RE.match(raw_name)
        if match:
            raw_type = match.group(1)
            rest = match.group(2).strip()
            device_type = normalize_device_type(raw_type)
            separator = ":" if ":" in raw_name[: len(raw_type) + 2] else "/"
            if separator == "/":
                # "watch/XiaoAi" -> 设备类型 watch，智能体 XiaoAi
                agent_name = _clean_text(rest, 80) or raw_name[:80]
                device_id = _slug_id(device_type, agent_name)
                return (
                    DeviceContext(
                        id=device_id,
                        type=device_type,
                        name=f"{device_type}:{agent_name}"[:80],
                        verified=False,
                        source="client_info",
                    ),
                    agent_name,
                )
            # "watch:小米手表S4/XiaoAi" 或 "watch:小米手表S4"
            dev_part, _, agent_part = rest.partition("/")
            dev_name = _clean_text(dev_part, 80)
            agent_name = _clean_text(agent_part, 80) or dev_name or raw_name[:80]
            if dev_name:
                return (
                    DeviceContext(
                        id=_slug_id(device_type, dev_name),
                        type=device_type,
                        name=dev_name,
                        verified=False,
                        source="client_info",
                    ),
                    agent_name,
                )
    return None, agent_hint


def parse_headers_device(headers: Mapping[str, str] | None) -> tuple[DeviceContext | None, str]:
    """从 HTTP Header（X-Linkee-Device-* / X-Linkee-Agent）解析设备与智能体声明。"""
    if not isinstance(headers, Mapping):
        return None, ""
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    agent_hint = _decode_header_value(lowered.get("x-linkee-agent"), 80)
    device_id = _decode_header_value(lowered.get("x-linkee-device-id"), 80)
    raw_type = _decode_header_value(lowered.get("x-linkee-device-type"), 40)
    device_name = _decode_header_value(lowered.get("x-linkee-device-name"), 80)
    platform = _decode_header_value(lowered.get("x-linkee-device-platform"), 40)
    if not any((device_id, raw_type, device_name, platform)):
        return None, agent_hint
    device_type = normalize_device_type(raw_type)
    if not device_id:
        device_id = _slug_id(device_type, device_name) if device_name else device_type
    return (
        DeviceContext(
            id=device_id,
            type=device_type,
            name=device_name or device_id,
            platform=platform,
            verified=False,
            source="header",
        ),
        agent_hint,
    )


def parse_arg_device(raw: Any) -> DeviceContext | None:
    """从工具参数里的 device（字符串或对象）解析设备信息。"""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        match = _PREFIX_RE.match(text)
        if match:
            device_type = normalize_device_type(match.group(1))
            rest = match.group(2).strip()[:80]
            return DeviceContext(
                id=_slug_id(device_type, rest) if rest else device_type,
                type=device_type,
                name=rest or text[:80],
                verified=False,
                source="arg",
            )
        return DeviceContext(id=text[:80], type="unknown", name=text[:80], verified=False, source="arg")
    if isinstance(raw, Mapping):
        return DeviceContext.from_mapping(raw, verified=False, source="arg")
    return None


def env_or_stdio_device(*, auto_pc: bool = False) -> DeviceContext | None:
    """读取 LINKEE_DEVICE_* 环境变量；真实 stdio 进程未配置时自动推断为本机 PC。"""
    env_id = _clean_id(os.environ.get("LINKEE_DEVICE_ID"))
    env_type = os.environ.get("LINKEE_DEVICE_TYPE", "").strip()
    env_name = _clean_text(os.environ.get("LINKEE_DEVICE_NAME"), 80)
    env_platform = _clean_text(os.environ.get("LINKEE_DEVICE_PLATFORM"), 40)
    if any((env_id, env_type, env_name, env_platform)):
        dtype = normalize_device_type(env_type or ("pc" if auto_pc else "unknown"))
        did = env_id or (_slug_id(dtype, env_name) if env_name else dtype)
        return DeviceContext(
            id=did,
            type=dtype,
            name=env_name or did,
            platform=env_platform or _default_platform(),
            verified=False,
            source="env",
        )
    if not auto_pc:
        return None
    host = socket.gethostname().strip() or "local"
    digest = hashlib.sha256(f"{host}:{sys.platform}".encode("utf-8")).hexdigest()[:8]
    return DeviceContext(
        id=f"pc-{digest}",
        type="pc",
        name=f"{host} (PC)"[:80],
        platform=_default_platform(),
        verified=False,
        source="stdio",
    )


def _default_platform() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform[:40]


@timed("device.resolve")
def resolve_device(
    *,
    auth: Any = None,
    headers: Mapping[str, str] | None = None,
    client_info: Mapping[str, Any] | None = None,
    arguments: Mapping[str, Any] | None = None,
    remote: bool = False,
    auto_stdio: bool = False,
) -> tuple[DeviceContext | None, str]:
    """按权限与优先级合并出最终 DeviceContext 及可选 agent 提示。

    团队模式（JWT）：
    - 令牌带 device claim -> 锁定 id/type/layer（verified=True），防 Header 伪造
    - 令牌未带 device claim -> 允许 Header / clientInfo 补充（verified=False，layer 锁定为 member）
    个人模式：
    - 工具入参 > HTTP Header > clientInfo > 环境变量 / stdio 自动 PC
    """
    header_dev, header_agent = parse_headers_device(headers)
    info_dev, info_agent = parse_client_info(client_info)
    arg_dev = parse_arg_device((arguments or {}).get("device")) if isinstance(arguments, Mapping) else None

    if auth is not None:
        jwt_dev = getattr(auth, "device", None)
        if isinstance(jwt_dev, DeviceContext):
            # JWT 绑定设备时锁定身份字段，仅允许用 Header/clientInfo 补充缺失的非身份展示信息
            supplement = header_dev or info_dev
            name = jwt_dev.name or (supplement.name if supplement else jwt_dev.id)
            platform = jwt_dev.platform or (supplement.platform if supplement else "")
            return (
                DeviceContext(
                    id=jwt_dev.id,
                    type=jwt_dev.type,
                    name=name,
                    platform=platform,
                    layer=jwt_dev.layer,
                    verified=True,
                    source="jwt",
                ),
                header_agent or info_agent,
            )
        # 未绑定设备的 JWT：允许 Header / clientInfo / (管理员或采集器)入参声明设备，但 layer 锁定
        chosen = header_dev or info_dev
        if chosen is None and arg_dev is not None and getattr(auth, "role", "") in {"admin", "ingestor"}:
            chosen = arg_dev
        if chosen is not None:
            layer = chosen.layer if getattr(auth, "role", "") == "admin" else "member"
            return (
                DeviceContext(
                    id=chosen.id,
                    type=chosen.type,
                    name=chosen.name,
                    platform=chosen.platform,
                    layer=layer,
                    verified=False,
                    source=chosen.source,
                ),
                header_agent or info_agent,
            )
        return None, header_agent or info_agent

    # 个人模式
    base = env_or_stdio_device(auto_pc=auto_stdio and not remote)
    chosen = _merge_devices(arg_dev, header_dev, info_dev, base)
    return chosen, header_agent or info_agent


def _merge_devices(*candidates: DeviceContext | None) -> DeviceContext | None:
    ordered = [item for item in candidates if item is not None]
    if not ordered:
        return None
    primary = ordered[0]
    dtype = primary.type
    name = primary.name
    platform = primary.platform
    for fallback in ordered[1:]:
        if dtype == "unknown" and fallback.type != "unknown":
            dtype = fallback.type
        if not name and fallback.name:
            name = fallback.name
        if not platform and fallback.platform:
            platform = fallback.platform
    return DeviceContext(
        id=primary.id,
        type=dtype,
        name=name or primary.id,
        platform=platform,
        layer=primary.layer,
        verified=primary.verified,
        source=primary.source,
    )


def default_personal_owner(*, has_device: bool) -> str:
    """个人模式下的默认记忆归属人。

    配置了 LINKEE_DEFAULT_PERSON 时优先使用；否则只要识别到设备，统一落到 "owner"，
    避免手机和手表因各自设备名不同被当成两个不同的人（导致去重和 supersedes 失效）。
    """
    configured = _clean_text(os.environ.get("LINKEE_DEFAULT_PERSON"), 80)
    if configured:
        return configured
    return "owner" if has_device else ""


def team_graph_devices_enabled() -> bool:
    """团队模式下默认保护隐私：不把成员私有设备自动写入团队公共图谱。"""
    return os.environ.get("LINKEE_TEAM_GRAPH_DEVICES", "0").strip().lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# DeviceRegistry：SQLite devices 表 + 低频图谱单向投影
# ---------------------------------------------------------------------------


def _library_root() -> Path:
    root = os.environ.get("LINKEE_DATA_ROOT", "").strip()
    return Path(root).expanduser().resolve() if root else (product_root() / "data" / "memory").resolve()


def _storage_dir(profile: str) -> Path:
    return _library_root() / "storage" / profile


def _memory_db_path(profile: str) -> Path:
    return _storage_dir(profile) / "memory.db"


_registry_lock = threading.Lock()
_recent_seen: dict[tuple[str, str], tuple[float, tuple[Any, ...]]] = {}


def reset_registry_cache() -> None:
    """仅供测试重置内存节流缓存。"""
    with _registry_lock:
        _recent_seen.clear()


def ensure_devices_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS devices (
            device_id     TEXT NOT NULL,
            profile       TEXT NOT NULL,
            owner_person  TEXT NOT NULL DEFAULT '',
            layer         TEXT NOT NULL DEFAULT 'member',
            device_type   TEXT NOT NULL DEFAULT 'unknown',
            device_name   TEXT NOT NULL DEFAULT '',
            platform      TEXT NOT NULL DEFAULT '',
            agents_json   TEXT NOT NULL DEFAULT '[]',
            verified      INTEGER NOT NULL DEFAULT 0,
            graph_synced  INTEGER NOT NULL DEFAULT 0,
            first_seen_at REAL NOT NULL,
            last_seen_at  REAL NOT NULL,
            PRIMARY KEY (profile, device_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_devices_owner ON devices(profile, owner_person, layer)"
    )


@contextmanager
def _device_writer(path: Path) -> Iterator[sqlite3.Connection | None]:
    from linkeemem.engine.capabilities.memory.providers.migrations import library_error

    # 读请求也会触发设备记账。与两种引擎的首次建库共用一把锁，锁内复核后才能打开写连接。
    with FileLock(f"{path}.schema.lock", timeout=15):
        try:
            blocked = bool(library_error(path))
        except (OSError, ValueError, sqlite3.Error):
            blocked = True  # 无法确认归属时跳过附带的记账，让主操作自行报告库错误。
        if blocked:
            yield None
            return
        with closing(sqlite3.connect(path, timeout=30.0)) as conn, conn:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn


@timed("device.update")
def touch_device(
    profile: str,
    device: DeviceContext | None,
    *,
    owner_person: str,
    agent: str = "",
    team_mode: bool = False,
) -> bool:
    """记录或刷新设备档案，仅在拓扑变更时按隐私规则投影到知识图谱。

    返回本次是否写入了数据库。高频同态请求在 60 秒内由内存缓存节流跳过。
    """
    if device is None or not profile.strip():
        return False
    owner = _clean_text(owner_person, 80) or ("team" if device.layer == "team" else "owner")
    clean_agent = _clean_text(agent, 80)
    if clean_agent.lower() in _GENERIC_AGENTS:
        clean_agent = ""
    layer = "team" if (team_mode and device.layer == "team") else "member"
    now = time.time()
    db_path = _memory_db_path(profile)
    cache_key = (str(db_path), device.id)
    signature = (owner, layer, device.type, device.name, device.platform, clean_agent, bool(device.verified), bool(team_mode))

    with _registry_lock:
        cached = _recent_seen.get(cache_key)
        if cached is not None and cached[1] == signature and (now - cached[0]) < _TOUCH_INTERVAL_SECONDS:
            return False

    should_project = (not team_mode) or (layer == "team") or team_graph_devices_enabled()
    topology_changed = False
    agents: list[str] = []

    with _device_writer(db_path) as conn:
        if conn is None:
            return False
        ensure_devices_table(conn)
        row = conn.execute(
            """
            SELECT owner_person, layer, device_type, device_name, platform, agents_json, verified, graph_synced
            FROM devices WHERE profile = ? AND device_id = ?
            """,
            (profile, device.id),
        ).fetchone()
        if row is None:
            agents = [clean_agent] if clean_agent else []
            topology_changed = True
            conn.execute(
                """
                INSERT INTO devices (
                    device_id, profile, owner_person, layer, device_type, device_name,
                    platform, agents_json, verified, graph_synced, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    device.id,
                    profile,
                    owner,
                    layer,
                    device.type,
                    device.name or device.id,
                    device.platform,
                    json.dumps(agents, ensure_ascii=False),
                    1 if device.verified else 0,
                    now,
                    now,
                ),
            )
        else:
            prev_owner, prev_layer, prev_type, prev_name, prev_platform, prev_agents_raw, prev_verified, prev_synced = row
            try:
                agents = [str(item) for item in json.loads(prev_agents_raw or "[]") if str(item).strip()]
            except json.JSONDecodeError:
                agents = []
            if clean_agent and clean_agent not in agents:
                agents.append(clean_agent)
                topology_changed = True
            new_type = device.type if device.type != "unknown" else str(prev_type or "unknown")
            new_name = device.name or str(prev_name or device.id)
            new_platform = device.platform or str(prev_platform or "")
            new_verified = 1 if (device.verified or prev_verified) else 0
            if (
                str(prev_owner or "") != owner
                or str(prev_layer or "member") != layer
                or str(prev_type or "unknown") != new_type
                or str(prev_name or "") != new_name
                or str(prev_platform or "") != new_platform
                or (should_project and not prev_synced)
            ):
                topology_changed = True
            conn.execute(
                """
                UPDATE devices
                SET owner_person = ?, layer = ?, device_type = ?, device_name = ?,
                    platform = ?, agents_json = ?, verified = ?, last_seen_at = ?
                WHERE profile = ? AND device_id = ?
                """,
                (
                    owner,
                    layer,
                    new_type,
                    new_name,
                    new_platform,
                    json.dumps(agents, ensure_ascii=False),
                    new_verified,
                    now,
                    profile,
                    device.id,
                ),
            )
            device = DeviceContext(
                id=device.id,
                type=new_type,
                name=new_name,
                platform=new_platform,
                layer=layer,
                verified=bool(new_verified),
                source=device.source,
            )

    if should_project and topology_changed:
        synced = _project_device_to_graph(
            profile=profile,
            device=device,
            owner_person=owner,
            agents=agents,
            layer=layer,
        )
        if synced:
            with _device_writer(db_path) as conn:
                if conn is None:
                    return True  # 首次记账已经提交，投影期间库转为只读，不再回写标记。
                conn.execute(
                    "UPDATE devices SET graph_synced = 1 WHERE profile = ? AND device_id = ?",
                    (profile, device.id),
                )

    with _registry_lock:
        _recent_seen[cache_key] = (now, signature)
    return True


def _project_device_to_graph(
    *,
    profile: str,
    device: DeviceContext,
    owner_person: str,
    agents: list[str],
    layer: str,
) -> bool:
    """将稳定的人-设备-智能体拓扑单向投影到 storage/<profile>/graph.json。

    使用文件锁安全读写，避免高并发下 JSON 覆盖损坏；失败仅记录并返回 False，不阻断记忆写入。
    """
    graph_path = _storage_dir(profile) / "graph.json"
    graph_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = graph_path.with_suffix(".json.lock")
    try:
        with FileLock(str(lock_path), timeout=15):
            doc: dict[str, Any] = {"nodes": [], "edges": []}
            if graph_path.exists():
                try:
                    parsed = json.loads(graph_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        doc["nodes"] = list(parsed.get("nodes") or [])
                        doc["edges"] = list(parsed.get("edges") or [])
                except (OSError, json.JSONDecodeError):
                    doc = {"nodes": [], "edges": []}

            nodes_by_id: dict[str, dict[str, Any]] = {}
            for node in doc["nodes"]:
                if isinstance(node, dict) and node.get("id"):
                    nodes_by_id[str(node["id"])] = node

            def upsert_node(node_id: str, label: str, node_type: str, props: dict[str, Any]) -> None:
                existing = nodes_by_id.get(node_id)
                merged_props = dict(existing.get("props") or {}) if isinstance(existing, dict) else {}
                merged_props.update({k: v for k, v in props.items() if v not in ("", None)})
                nodes_by_id[node_id] = {
                    "id": node_id,
                    "label": label or node_id,
                    "type": node_type,
                    "props": merged_props,
                }

            from linkeemem.terms import canonical, vocabulary

            words = vocabulary(graph_path.with_name("memory.db"))
            label = canonical(device.name or device.id, words)
            known = any(row["term"] == label for row in words)
            device_nid = f"device:{label if known else device.id}"
            person_nid = f"person:{owner_person}" if owner_person else ""
            upsert_node(
                device_nid,
                label,
                "device",
                {
                    "device_id": device.id,
                    "device_type": device.type,
                    "platform": device.platform,
                    "layer": layer,
                    "_system_managed": True,
                    "source": "device_registry",
                },
            )
            if person_nid:
                upsert_node(
                    person_nid,
                    owner_person,
                    "person",
                    {"_system_managed": True, "source": "device_registry"},
                )

            edges_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
            for edge in doc["edges"]:
                if isinstance(edge, dict) and edge.get("src") and edge.get("dst") and edge.get("rel"):
                    edges_by_key[(str(edge["src"]), str(edge["dst"]), str(edge["rel"]))] = edge

            def upsert_edge(src: str, dst: str, rel: str) -> None:
                key = (src, dst, rel)
                existing = edges_by_key.get(key)
                props = dict(existing.get("props") or {}) if isinstance(existing, dict) else {}
                props.update({"_system_managed": True, "source": "device_registry", "layer": layer})
                edges_by_key[key] = {
                    "src": src,
                    "dst": dst,
                    "key": rel,
                    "rel": rel,
                    "w": float(existing.get("w", 1.0)) if isinstance(existing, dict) else 1.0,
                    "props": props,
                }

            if person_nid:
                upsert_edge(person_nid, device_nid, "uses_device")
            for agent_name in agents:
                clean = agent_name.strip()
                if not clean:
                    continue
                agent_nid = f"agent:{clean}"
                upsert_node(
                    agent_nid,
                    clean,
                    "agent",
                    {"_system_managed": True, "source": "device_registry"},
                )
                upsert_edge(agent_nid, device_nid, "runs_on")
                if person_nid:
                    upsert_edge(person_nid, agent_nid, "uses_agent")

            new_doc = {
                "nodes": list(nodes_by_id.values()),
                "edges": list(edges_by_key.values()),
            }
            tmp = graph_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(new_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(graph_path)
            return True
    except Exception as exc:  # noqa: BLE001
        print(f"LinkeeMem: 设备拓扑投影图谱失败（已跳过）：{type(exc).__name__}: {exc}", file=sys.stderr)
        return False


@timed("device.list")
def list_devices(
    profile: str,
    *,
    auth: Any = None,
    device_type: str = "",
    team_mode: bool = False,
) -> list[dict[str, Any]]:
    """列出当前权限下可见的接入设备档案及活跃记忆条数。"""
    db_path = _memory_db_path(profile)
    if not db_path.exists():
        return []
    wanted_type = normalize_device_type(device_type) if device_type.strip() else ""
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=30.0)) as conn:
        has_devices = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='devices'"
        ).fetchone()
        if not has_devices:
            return []
        clauses = ["profile = ?"]
        params: list[Any] = [profile]
        if wanted_type:
            clauses.append("device_type = ?")
            params.append(wanted_type)
        if team_mode and auth is not None:
            role = getattr(auth, "role", "member")
            person = getattr(auth, "person", "")
            if role == "admin":
                pass
            elif role == "team_bot":
                clauses.append("layer = 'team'")
            elif role == "member":
                clauses.append("(layer = 'team' OR owner_person = ?)")
                params.append(person)
            else:
                return []
        rows = conn.execute(
            f"""
            SELECT device_id, owner_person, layer, device_type, device_name,
                   platform, agents_json, verified, graph_synced, first_seen_at, last_seen_at
            FROM devices
            WHERE {' AND '.join(clauses)}
            ORDER BY last_seen_at DESC, device_id ASC
            """,
            params,
        ).fetchall()

        counts: dict[str, int] = {}
        has_mem = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_v2'"
        ).fetchone()
        if has_mem:
            mem_cols = {r[1] for r in conn.execute("PRAGMA table_info(memory_v2)")}
            if "device_id" in mem_cols:
                for did, total in conn.execute(
                    "SELECT device_id, COUNT(*) FROM memory_v2 WHERE status = 'active' AND device_id IS NOT NULL AND device_id <> '' GROUP BY device_id"
                ):
                    counts[str(did)] = int(total)

    items: list[dict[str, Any]] = []
    for (
        device_id,
        owner_person,
        layer,
        dtype,
        dname,
        platform,
        agents_raw,
        verified,
        graph_synced,
        first_seen,
        last_seen,
    ) in rows:
        try:
            agents = [str(a) for a in json.loads(agents_raw or "[]") if str(a).strip()]
        except json.JSONDecodeError:
            agents = []
        items.append(
            {
                "id": str(device_id),
                "type": str(dtype or "unknown"),
                "name": str(dname or device_id),
                "platform": str(platform or ""),
                "owner": str(owner_person or ""),
                "layer": str(layer or "member"),
                "agents": agents,
                "verified": bool(verified),
                "graphSynced": bool(graph_synced),
                "memoryCount": counts.get(str(device_id), 0),
                "firstSeenAt": float(first_seen or 0),
                "lastSeenAt": float(last_seen or 0),
            }
        )
    return items
