"""可选的云端身份。未配置公钥时不启用，HTTP 仍只校验共享令牌。"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from copy import deepcopy
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey

from linkeemem.paths import product_root

current_auth: contextvars.ContextVar[AuthContext | None] = contextvars.ContextVar("linkee_auth", default=None)
current_access: contextvars.ContextVar[AccessStore | None] = contextvars.ContextVar("linkee_access", default=None)

current_project: contextvars.ContextVar[str] = contextvars.ContextVar("linkee_project", default="")
PROJECT_RE = re.compile(r"[A-Za-z0-9_.\-一-鿿]{1,40}")
PROFILE_RE = re.compile(r"[A-Za-z0-9_.-]+")
ROLES = {"member", "admin", "team_bot", "ingestor"}
# 只有团队管理员能调的工具：别的角色即使 scopes 里写了也不给。成员智能体可以直接汇总并提交团队记忆。
ADMIN_TOOLS = frozenset()
# 团队自己的工作区版本、构建冻结和技能库。管理员默认可用；要给别的角色，
# 签发令牌时把名字写进 scopes。这些工具只动调用者自己团队的数据。
ADMIN_MANAGEMENT_TOOLS = frozenset(
    {
        "workspace_gc",
        "workspace_history",
        "workspace_migrate",
        "workspace_protect",
        "workspace_retention",
        "workspace_rollback",
        "build_freeze",
        "build_status",
        "build_verify",
        # 直接写团队的技能库，不经过经验审批。
        "skill_upsert",
        # 删除团队文档；普通成员不能删。
        "kb_delete_file",
    }
)
OPERATION_TOOLS = frozenset({"operation_begin", "operation_close"})
CLOCK_SKEW = 30
MAX_WORKSPACES = 20

MEMBER_SCOPES = frozenset(
    {
        "records_ingest", "records_search", "event_read", "session_checkpoint", "memory_share",
        "memory_rollup", "memory_rollup_commit",
        "tool_search",
        "grants_list",
        "memory_save",
        "memory_save_batch",
        "memory_import_conversation",
        "memory_recall",
        "memory_brief",
        "memory_slots",
        "memory_get",
        "memory_forget",
        "memory_forget_topic", "conflict_list", "conflict_resolve",
        "memory_flag",
        "memory_perspective",
        "memory_confirm",
        "device_list",
        "kb_search",
        "kb_count",
        "kb_list_documents",
        "kb_add_text",
        "kb_add_file",
        "kb_add_path",
        "kb_add_upload",
        "db_list_tables",
        "db_describe_table",
        "db_query_sql",
        "db_import_records",
        "db_import_path",
        "db_import_upload",
        "graph_schema",
        "graph_search_entities",
        "graph_neighbors",
        "graph_traverse",
        "graph_walk",
        "graph_upsert_triples",
        "skill_list",
        "skill_search",
        "skill_get",
        "evolution_ingest",
        "evolution_continue",
        "evolution_run",
        "evolution_status",
        "dream_status",
        "term_lookup",
        "shortcut_list",
        "shortcut_invoke",
        "shortcut_create",
        "shortcut_update",
        "shortcut_delete",
    }
)
TEAM_BOT_SCOPES = frozenset(
    {
        "tool_search",
        "records_search", "event_read",
        "memory_recall",
        "memory_brief",
        "memory_slots",
        "device_list",
        "kb_search",
        "kb_count",
        "kb_list_documents",
        "db_list_tables",
        "db_describe_table",
        "db_query_sql",
        "graph_schema",
        "graph_search_entities",
        "graph_neighbors",
        "graph_traverse",
        "graph_walk",
        "evolution_status",
        "dream_status",
        "term_lookup",
        "shortcut_list",
    }
)
INGESTOR_SCOPES = frozenset(
    {
        "tool_search",
        "records_ingest",
        "memory_save",
        "memory_save_batch",
        "memory_import_conversation",
        "evolution_ingest",
        "db_import_records",
        "db_import_path",
        "db_import_upload",
        "kb_add_text",
        "kb_add_file",
        "kb_add_path",
        "kb_add_upload",
        "graph_upsert_triples",
    }
)
ROLE_SCOPES = {
    "member": MEMBER_SCOPES | OPERATION_TOOLS,
    "admin": MEMBER_SCOPES | ADMIN_TOOLS | ADMIN_MANAGEMENT_TOOLS | OPERATION_TOOLS,
    "team_bot": TEAM_BOT_SCOPES | OPERATION_TOOLS,
    "ingestor": INGESTOR_SCOPES | OPERATION_TOOLS,
}
# 云端入口提供、但团队令牌一律不能调的工具。dream_configure 改的是整个进程的沉淀开关，
# 只留给未启用团队令牌的本机模式，以及持有平台管理令牌的 /admin/dream。
# tests/test_role_scopes.py 拿这份名单对照实际开放的工具，新增工具时两边要一起改。
PROCESS_WIDE_TOOLS = frozenset({"dream_configure"})


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class AuthContext:
    workspace: str
    person: str
    role: str
    client: str
    scopes: frozenset[str]
    jti: str
    device: Any = None
    # 令牌里的小组名单。团队记忆的 audience.groups 靠它判断这条记忆面向哪些小组。
    groups: frozenset[str] = frozenset()
    proj: str = ""
    proj_any: bool = False
    workspaces: tuple[str, ...] = ()
    roles: dict[str, str] = field(default_factory=dict, hash=False)
    # 跨团队令牌的显式 scopes 只能收窄各团队的角色权限。
    scope_limit: frozenset[str] | None = field(default=None, repr=False)
    device_layer_defaulted: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        if not self.workspaces:
            object.__setattr__(self, "workspaces", (self.workspace,))

    def allows(self, tool: str) -> bool:
        # 进程级的设置只属于平台：团队令牌的角色再高、scopes 里写了名字也不给。
        if tool in PROCESS_WIDE_TOOLS:
            return False
        if tool in {"memory_share","conflict_resolve"} and self.role != "member":
            return False
        if self.role != "admin" and tool in ADMIN_TOOLS:
            return False
        return "*" in self.scopes or tool in self.scopes

    def allows_operation_mode(self, mode: str) -> bool:
        if self.role == "team_bot":
            return mode == "read"
        if self.role == "ingestor":
            return mode == "write"
        return mode in {"read", "write"}


def _team_scopes(role: str, limit: frozenset[str] | None) -> frozenset[str]:
    if limit is None:
        return ROLE_SCOPES[role]
    projects = frozenset(x for x in limit if x.startswith(("proj:", "project:")))
    allowed = ROLE_SCOPES[role] if "*" in limit else ROLE_SCOPES[role] & limit
    return allowed | projects


def contexts_for(auth: AuthContext) -> list[AuthContext]:
    """按签发顺序拆分，角色与权限仅在各自的库中生效。"""
    if len(auth.workspaces) == 1:
        return [auth]
    contexts = []
    for workspace in auth.workspaces:
        role = auth.roles.get(workspace, auth.role)
        device = auth.device
        if device is not None and auth.device_layer_defaulted:
            device = replace(device, layer="team" if role == "team_bot" else "member")
        contexts.append(replace(auth, workspace=workspace, workspaces=(workspace,), role=role,
                                roles={workspace: role}, scopes=_team_scopes(role, auth.scope_limit),
                                device=device))
    return contexts


@dataclass(frozen=True)
class GrantScope:
    projects: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    expires_at: int = 0
    reason: str = ""

    @classmethod
    def parse(cls, record: dict[str, Any]) -> GrantScope:
        def names(key: str) -> tuple[str, ...]:
            value = record.get(key, [])
            if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
                raise ValueError(f"{key} 应为名称列表")
            if key == "projects" and not all(PROJECT_RE.fullmatch(x) for x in value):
                raise ValueError("授权中包含非法项目名")
            return tuple(dict.fromkeys(value))

        expires = record.get("expires_at", 0)
        if expires is None:
            expires = 0
        if type(expires) is not int or expires < 0:
            raise ValueError("expires_at 请填写秒级时间戳")
        return cls(names("projects"), names("kinds"), expires, str(record.get("reason") or "")[:500])

    def fields(self) -> dict[str, Any]:
        values = {"projects": list(self.projects), "kinds": list(self.kinds),
                  "expires_at": self.expires_at, "reason": self.reason}
        return {key: value for key, value in values.items() if value}

    def allows(self, item: dict[str, Any]) -> bool:
        return ((not self.projects or item.get("project") in self.projects)
                and (not self.kinds or item.get("kind") in self.kinds))


@dataclass
class AccessStore:
    path: Path
    _lock: threading.Lock
    _revoked: dict[str, int]
    _grants: dict[tuple[str, str, str], GrantScope]
    _projects: dict[str, dict[str, Any]] = field(default_factory=dict)
    _departed: dict[str, dict[str, float]] = field(default_factory=dict)

    @classmethod
    def open(cls, path: Path) -> AccessStore:
        path.parent.mkdir(parents=True, exist_ok=True)
        revoked: dict[str, int] = {}
        grants: dict[tuple[str, str, str], GrantScope] = {}
        projects: dict[str, dict[str, Any]] = {}
        departed = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = {}
            if isinstance(raw, dict):
                projects = raw.get("projects") or {}
                departed = raw.get("departed") or {}
                for item in raw.get("revoked") or []:
                    if isinstance(item, dict) and str(item.get("jti") or "").strip():
                        revoked[str(item["jti"])] = int(item.get("exp") or 0)
                for item in raw.get("grants") or []:
                    if isinstance(item, dict):
                        triple = (str(item.get("workspace") or ""), str(item.get("reader") or ""), str(item.get("subject") or ""))
                        if all(triple):
                            grants[triple] = GrantScope.parse(item)
        store = cls(path, threading.Lock(), revoked, grants, projects, departed)
        store._prune()
        return store

    def mark_departed(self, workspace: str, person: str, at: float) -> None:
        with self._lock:
            self._departed.setdefault(workspace, {})[person] = at
            self._write()

    def is_revoked(self, jti: str, now: float | None = None) -> bool:
        with self._lock:
            self._prune(now)
            return jti in self._revoked

    def revoke(self, jti: str, exp: int) -> None:
        with self._lock:
            self._revoked[jti] = exp
            self._write()

    def projects(self, workspace: str) -> dict[str, Any]:
        if not _profile_name(workspace):
            raise ValueError("请使用合法的 workspace")
        with self._lock:
            return deepcopy(self._projects.get(workspace, {}))

    def set_projects(self, workspace: str, projects: Any) -> None:
        if not _profile_name(workspace) or not isinstance(projects, dict):
            raise ValueError("请提供库名与 projects 对象")
        result = {}
        for key, entry in projects.items():
            if not isinstance(key, str) or not PROJECT_RE.fullmatch(key) or not isinstance(entry, dict):
                raise ValueError("项目名需为 1 到 40 位字母、数字、中文、点、下划线或连字符")
            members = entry.get("members", [])
            if not isinstance(members, list) or not all(isinstance(x, str) and x.strip() for x in members):
                raise ValueError("members 应为人员列表")
            result[key] = {"members": list(dict.fromkeys(x.strip() for x in members)),
                           "owner": str(entry.get("owner") or "").strip(),
                           "title": str(entry.get("title") or key)}
        with self._lock:
            self._projects[workspace] = result
            self._write()

    def grant(self, workspace: str, reader: str, subject: str, **options: Any) -> None:
        scope = GrantScope.parse(options)
        with self._lock:
            self._grants[workspace, reader, subject] = scope
            self._write()

    def grant_scope(self, workspace: str, reader: str, subject: str) -> GrantScope | None:
        with self._lock:
            self._prune()
            return self._grants.get((workspace, reader, subject))

    def grants_for(self, workspace: str, person: str) -> dict[str, list[dict[str, Any]]]:
        answer: dict[str, list[dict[str, Any]]] = {"canReadMe": [], "iCanRead": []}
        with self._lock:
            self._prune()
            for (ws, reader, subject), scope in sorted(self._grants.items()):
                if ws != workspace:
                    continue
                row = {"projects": list(scope.projects), "kinds": list(scope.kinds),
                       "expiresAt": scope.expires_at or None, "reason": scope.reason}
                if reader == person:
                    answer["iCanRead"].append({"person": subject, **row})
                if subject == person:
                    answer["canReadMe"].append({"person": reader, **row})
        return answer

    def revoke_grant(self, workspace: str, reader: str, subject: str) -> None:
        with self._lock:
            self._grants.pop((workspace, reader, subject), None)
            self._write()

    def replace(self, revoked: list[Any], grants: list[Any]) -> None:
        """用平台记录整份覆盖吊销和授权。过期吊销会在写入时丢掉。"""
        new_revoked: dict[str, int] = {}
        for item in revoked:
            if not isinstance(item, dict):
                raise ValueError("revoked 格式不正确")
            jti = str(item.get("jti") or "").strip()
            exp = item.get("exp")
            if not jti or isinstance(exp, bool) or not isinstance(exp, int) or exp < 0:
                raise ValueError("revoked 需要 jti 和 exp")
            new_revoked[jti] = exp
        new_grants: dict[tuple[str, str, str], GrantScope] = {}
        for item in grants:
            if not isinstance(item, dict):
                raise ValueError("grants 格式不正确")
            triple = (
                str(item.get("workspace") or "").strip(),
                str(item.get("reader") or "").strip(),
                str(item.get("subject") or "").strip(),
            )
            if not all(triple):
                raise ValueError("grants 需要 workspace、reader 和 subject")
            new_grants[triple] = GrantScope.parse(item)
        with self._lock:
            self._revoked = new_revoked
            self._grants = new_grants
            self._prune()
            self._write()

    def can_read(self, workspace: str, reader: str, subject: str) -> bool:
        return self.grant_scope(workspace, reader, subject) is not None

    def readable(self, workspace: str, reader: str) -> list[str]:
        """People in ``workspace`` whose personal memories ``reader`` may read."""
        with self._lock:
            self._prune()
            return sorted(subject for owner, who, subject in self._grants if owner == workspace and who == reader)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._prune()
            return {
                **({"projects": deepcopy(self._projects)} if self._projects else {}),
                "revoked": [{"jti": jti, "exp": exp} for jti, exp in sorted(self._revoked.items())],
                "grants": [
                    {"workspace": workspace, "reader": reader, "subject": subject,
                     **self._grants[workspace, reader, subject].fields()}
                    for workspace, reader, subject in sorted(self._grants)
                ],
            }

    def _prune(self, now: float | None = None) -> None:
        current = time.time() if now is None else now
        stale = [jti for jti, exp in self._revoked.items() if exp and exp < current]
        expired = [key for key, scope in self._grants.items() if scope.expires_at and scope.expires_at <= current]
        if not stale and not expired:
            return
        for key in expired:
            del self._grants[key]
        for jti in stale:
            del self._revoked[jti]
        self._write()

    def _write(self) -> None:
        payload = {
            **({"projects": deepcopy(self._projects)} if self._projects else {}),
            **({"departed": deepcopy(self._departed)} if self._departed else {}),
            "revoked": [{"jti": jti, "exp": exp} for jti, exp in sorted(self._revoked.items())],
            "grants": [
                {"workspace": workspace, "reader": reader, "subject": subject,
                     **self._grants[workspace, reader, subject].fields()}
                for workspace, reader, subject in sorted(self._grants)
            ],
        }
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)


@dataclass
class AccessGate:
    public_key: RSAPublicKey
    admin_token: str
    store: AccessStore

    def verify(self, token: str, now: float | None = None) -> AuthContext:
        claims = verify_rs256(self.public_key, token)
        current = time.time() if now is None else now
        exp = claims.get("exp")
        if not isinstance(exp, int) or exp < current - CLOCK_SKEW:
            raise AuthError("令牌已过期")
        jti = str(claims.get("jti") or "").strip()
        if not jti:
            raise AuthError("令牌缺少 jti")
        if self.store.is_revoked(jti, current):
            raise AuthError("令牌已吊销")
        workspace = str(claims.get("ws") or "").strip()
        person = str(claims.get("sub") or "").strip()[:80]
        if not _profile_name(workspace) or not person:
            raise AuthError("令牌缺少团队或人员")
        role = str(claims.get("role") or "member").strip()
        if role not in ROLES:
            raise AuthError("令牌角色不正确")
        teams = claims.get("wss", [workspace])
        if (not isinstance(teams, list) or not 1 <= len(teams) <= MAX_WORKSPACES or workspace not in teams
                or not all(isinstance(x, str) and _profile_name(x) for x in teams)
                or len(set(teams)) != len(teams)):
            raise AuthError("令牌 wss 需包含默认团队 ws，且最多 20 个不重复的合法团队名")
        roles = claims.get("roles", {})
        if not isinstance(roles, dict) or any(
            team not in teams or not isinstance(value, str) or value not in ROLES
            for team, value in roles.items()
        ):
            raise AuthError("令牌 roles 的团队或角色不正确")
        roles = {team: roles.get(team, role) for team in teams}
        role = roles[workspace]
        client = str(claims.get("client") or person).strip()[:80] or person
        scopes = _scopes(claims.get("scopes"), role)
        limit = None
        if len(teams) > 1 and claims.get("scopes") is not None:
            limit = scopes
            scopes = _team_scopes(role, limit)
        device = None
        raw_device = claims.get("device")
        if isinstance(raw_device, dict):
            from linkeemem.device import DeviceContext

            defaulted = dict(raw_device)
            if role == "team_bot" and not defaulted.get("layer"):
                defaulted["layer"] = "team"
            device = DeviceContext.from_mapping(defaulted, verified=True, source="jwt")
        proj = claims.get("proj", "")
        if not isinstance(proj, str) or (proj and not PROJECT_RE.fullmatch(proj)):
            raise AuthError("令牌 proj 需要合法项目名")
        groups = _groups(claims.get("groups"))
        return AuthContext(workspace, person, role, client, scopes, jti, device=device, groups=groups,
                           proj=proj, proj_any=claims.get("proj_any") is True,
                           workspaces=tuple(teams), roles=roles, scope_limit=limit,
                           device_layer_defaulted=isinstance(raw_device, dict) and not raw_device.get("layer"))

    def admin_ok(self, header: str) -> bool:
        scheme, _, rest = header.strip().partition(" ")
        if scheme.lower() != "bearer" or not rest.strip():
            return False
        return hmac.compare_digest(hashlib.sha256(rest.strip().encode()).digest(), hashlib.sha256(self.admin_token.encode()).digest())


def load_gate(environ: dict[str, str] | os._Environ[str] | None = None) -> AccessGate | None:
    source = os.environ if environ is None else environ
    inline = str(source.get("LINKEE_AUTH_PUBLIC_KEY", "")).strip()
    file_name = str(source.get("LINKEE_AUTH_PUBLIC_KEY_FILE", "")).strip()
    if not inline and not file_name:
        return None
    if file_name:
        try:
            inline = Path(file_name).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"无法读取 LINKEE_AUTH_PUBLIC_KEY_FILE：{exc}") from exc
    admin = str(source.get("LINKEE_ADMIN_TOKEN", "")).strip()
    if len(admin) < 16:
        raise ValueError("LINKEE_ADMIN_TOKEN 至少需要 16 个字符")
    try:
        key = serialization.load_pem_public_key(inline.encode("utf-8"))
    except ValueError as exc:
        raise ValueError("LINKEE_AUTH_PUBLIC_KEY 不是 PEM 公钥") from exc
    if not isinstance(key, RSAPublicKey):
        raise ValueError("LINKEE_AUTH_PUBLIC_KEY 需要 RSA 公钥")
    return AccessGate(key, admin, AccessStore.open(policy_path(source)))


def policy_path(environ: dict[str, str] | os._Environ[str]) -> Path:
    explicit = str(environ.get("LINKEE_AUTH_STORE", "")).strip()
    if explicit:
        return Path(explicit).expanduser()
    root = str(environ.get("LINKEE_DATA_ROOT", "")).strip()
    base = Path(root).expanduser().resolve().parent if root else product_root() / "data"
    return base / "auth" / "policy.json"


def auth_configured(environ: dict[str, str] | os._Environ[str]) -> bool:
    return bool(str(environ.get("LINKEE_AUTH_PUBLIC_KEY", "")).strip() or str(environ.get("LINKEE_AUTH_PUBLIC_KEY_FILE", "")).strip())


def sign_rs256(private_key: RSAPrivateKey, claims: dict[str, Any]) -> str:
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64(json.dumps(claims, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signature = private_key.sign(f"{header}.{payload}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64(signature)}"


def verify_rs256(public_key: RSAPublicKey, token: str) -> dict[str, Any]:
    parts = token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        raise AuthError("令牌格式不正确")
    try:
        header = json.loads(_unb64(parts[0]))
        signature = _unb64(parts[2])
        claims = json.loads(_unb64(parts[1]))
    except (ValueError, json.JSONDecodeError) as exc:
        raise AuthError("令牌格式不正确") from exc
    if not isinstance(header, dict) or header.get("alg") != "RS256":
        raise AuthError("令牌算法不被接受")
    if not isinstance(claims, dict):
        raise AuthError("令牌格式不正确")
    try:
        public_key.verify(signature, f"{parts[0]}.{parts[1]}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except Exception as exc:
        raise AuthError("令牌签名不正确") from exc
    return claims


def generate_keypair() -> tuple[RSAPrivateKey, str, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return private_key, private_pem, public_pem


def visible_projects(auth: AuthContext | None, store: AccessStore | None) -> list[str] | None:
    """None 表示不限制项目。团队机器人仅在指定项目范围时收窄。"""
    if auth is None or auth.role == "admin":
        return None
    if auth.role == "team_bot":
        names = sorted(item.split(":", 1)[1] for item in auth.scopes if item.startswith(("project:", "proj:")))
        return ["", *names] if names else None
    if store is None:
        return [""]
    projects = store.projects(auth.workspace)
    if not projects:
        return None
    return ["", *(name for name, info in projects.items()
                  if not info.get("members") or auth.person in info["members"] or info.get("owner") == auth.person)]


def resolve_project(arguments: dict[str, Any], auth: AuthContext | None, headers: Any) -> str:
    from urllib.parse import unquote

    value = arguments.get("project")
    if value is None or isinstance(value, list) or value == "*":
        value = auth.proj if auth else ""
        if not value and (auth is None or auth.proj_any):
            value = next((unquote(str(v)) for k, v in (headers or {}).items() if k.lower() == "x-linkee-project"), "")
    if not isinstance(value, str) or value and not PROJECT_RE.fullmatch(value):
        raise ValueError("project 请填写合法项目名")
    return value


def project_filter(requested: Any, visible: list[str] | None) -> list[str] | None:
    if requested == "*" or requested is None and not current_project.get():
        return visible
    names = requested if isinstance(requested, list) else [current_project.get() if requested is None else requested]
    if not all(isinstance(x, str) and (not x or PROJECT_RE.fullmatch(x)) for x in names):
        raise ValueError("project 请填写一个或一组项目名，或用 * 查询全部可见项目")
    return list(dict.fromkeys(["", *(x for x in names if visible is None or x in visible)]))


def audience_allows(audience: Any, auth: AuthContext) -> bool:
    """团队记忆的受众范围是否包含这个身份。

    audience 为空、或 persons 和 groups 都是空数组，表示面向全团队。
    管理员和团队机器人看全部团队记忆；成员只有本人列在 persons 里，或者令牌的 groups 与 audience.groups 有交集时才看得到。
    """
    if auth.role in {"admin", "team_bot"}:
        return True
    if not isinstance(audience, dict):
        return True
    persons = [str(name).strip() for name in (audience.get("persons") or []) if str(name).strip()] if isinstance(audience.get("persons"), list) else []
    groups = [str(name).strip() for name in (audience.get("groups") or []) if str(name).strip()] if isinstance(audience.get("groups"), list) else []
    if not persons and not groups:
        return True
    if auth.person in persons:
        return True
    return bool(auth.groups and set(groups) & set(auth.groups))


def can_see(hit: dict[str, Any], auth: AuthContext, store: AccessStore) -> bool:
    projects = visible_projects(auth, store)
    if projects is not None and str(hit.get("project") or "") not in projects:
        return False
    layer = str(hit.get("layer") or "member")
    person = str(hit.get("person") or hit.get("agent") or "")
    if auth.role == "admin":
        return True
    if auth.role == "team_bot":
        return layer == "team"
    if auth.role != "member":
        return False
    if layer == "team":
        return audience_allows(hit.get("audience"), auth)
    if layer == "member" and person == auth.person:
        return True
    scope = store.grant_scope(auth.workspace, auth.person, person)
    return layer == "member" and bool(person) and scope is not None and scope.allows(hit)


def visible_to(auth: AuthContext, store: AccessStore) -> dict[str, Any] | None:
    """Recall filters for the store that match can_see(); None when nothing may be seen.

    Handing these to the store lets it drop what the reader may not see before
    it ranks and cuts to top_k. Filtering afterwards would let other people's
    newer memories push the reader's own out of the result.
    """
    projects = visible_projects(auth, store)
    allowed = {"projects": projects} if projects is not None else {}
    if auth.role == "admin":
        return allowed
    if auth.role == "team_bot":
        return {**allowed, "include_team": True}
    if auth.role != "member":
        return None
    people = [auth.person]
    scoped = {}
    for grant in store.grants_for(auth.workspace, auth.person)["iCanRead"]:
        subject = grant["person"]
        if grant["projects"] or grant["kinds"]:
            scoped[subject] = {k: grant[k] for k in ("projects", "kinds")}
        else:
            people.append(subject)
    return {**allowed, "include_team": True, "member_persons": people,
            **({"member_scopes": scoped} if scoped else {}),
            # 团队记忆按 audience 收窄：只面向本人或本人所在小组的才召回。
            "team_person": auth.person,
            "team_groups": sorted(auth.groups)}


def can_forget(record: dict[str, Any] | None, auth: AuthContext) -> bool:
    if not record:
        return False
    profile = str(record.get("profile") or "")
    if profile and profile != auth.workspace:
        return False
    if auth.role == "admin":
        return True
    if auth.role != "member":
        return False
    return str(record.get("layer") or "member") == "member" and str(record.get("person") or "") == auth.person


def stamp_save(auth: AuthContext, arguments: dict[str, Any]) -> dict[str, Any]:
    stamped = {**arguments, "project": current_project.get()}
    if auth.role == "admin":
        if not str(stamped.get("person") or "").strip():
            stamped["person"] = auth.person
        layer = str(stamped.get("layer") or "member")
        stamped["layer"] = layer if layer in {"member", "team"} else "member"
        return stamped
    stamped["person"] = auth.person
    stamped["layer"] = "member"
    return stamped


def stamp_save_note(requested: dict[str, Any], stamped: dict[str, Any], auth: AuthContext) -> str:
    """写入身份被改写时的一句话说明，放在返回的 note 里；没改时返回空串。"""
    wanted_layer = str(requested.get("layer") or "member").strip() or "member"
    wanted_person = str(requested.get("person") or "").strip()
    notes: list[str] = []
    if wanted_layer != stamped["layer"]:
        notes.append(f"layer={wanted_layer} 没有生效，这条记录写入了 layer={stamped['layer']}")
        if wanted_layer == "team" and auth.role != "admin":
            notes.append("团队层由团队管理员写入")
    if wanted_person and wanted_person != stamped["person"]:
        notes.append(f"person={wanted_person} 没有生效，记录记在令牌对应的 {stamped['person']} 名下")
    return "；".join(notes)


def _scopes(value: Any, role: str) -> frozenset[str]:
    if value is None:
        return ROLE_SCOPES[role]
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise AuthError("令牌 scopes 不正确")
    return frozenset(item.strip() for item in value)


def _groups(value: Any) -> frozenset[str]:
    """令牌里的 groups 声明：字符串数组，每项去空白后最多 80 个字符，最多 50 个；其他形状当没有小组。"""
    if not isinstance(value, list):
        return frozenset()
    names = [item.strip()[:80] for item in value if isinstance(item, str) and item.strip()]
    return frozenset(names[:50])


def _profile_name(value: str) -> bool:
    return value not in {".", ".."} and bool(PROFILE_RE.fullmatch(value))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
