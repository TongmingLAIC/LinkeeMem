"""Gateway configuration. Rejection details never contain paths or credentials."""
from __future__ import annotations

import json
import math
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from linkeemem.paths import memory_root


@dataclass(frozen=True)
class Endpoint:
    name: str
    url: str = field(repr=False)
    token: str = field(repr=False)
    timeout_seconds: float = 2
    keywords: tuple[str, ...] = ()


@dataclass
class Config:
    upstreams: dict[str, Endpoint] = field(default_factory=dict)
    bindings: list[dict[str, str]] = field(default_factory=list)
    default_query: str = "personal"
    errors: list[str] = field(default_factory=list)


def _windows_private(fd: int) -> bool:
    """Check the DACL of the already-open file against the process user's SID."""
    import ctypes as c
    import msvcrt

    kernel = c.WinDLL("kernel32", use_last_error=True)
    adv = c.WinDLL("advapi32", use_last_error=True)
    handle = c.c_void_p(msvcrt.get_osfhandle(fd))
    process_token = c.c_void_p()
    owner, acl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
    if not adv.OpenProcessToken(c.c_void_p(-1), 8, c.byref(process_token)):  # TOKEN_QUERY
        return False
    try:
        length = c.c_uint32()
        adv.GetTokenInformation(process_token, 1, None, 0, c.byref(length))  # TokenUser
        data = c.create_string_buffer(length.value)
        if not adv.GetTokenInformation(process_token, 1, data, length, c.byref(length)):
            return False
        sid = c.c_void_p.from_buffer(data)
        if adv.GetSecurityInfo(handle, 1, 5, c.byref(owner), None, c.byref(acl), None, c.byref(descriptor)):
            return False
        if not acl or not owner or not adv.EqualSid(sid, owner):
            return False
        count = c.c_uint16.from_address(acl.value + 4).value
        allowed = False
        for i in range(count):
            ace = c.c_void_p()
            if not adv.GetAce(acl, i, c.byref(ace)):
                return False
            kind = c.c_ubyte.from_address(ace.value).value
            if kind == 1:  # ACCESS_DENIED_ACE
                continue
            if kind != 0 or not adv.EqualSid(sid, c.c_void_p(ace.value + 8)):
                return False
            allowed = True
        return allowed
    finally:
        if descriptor:
            kernel.LocalFree(descriptor)
        kernel.CloseHandle(process_token)


def read_token(root: Path, filename: str) -> str:
    relative = Path(filename)
    path = root / relative
    if relative.anchor or not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("令牌文件须位于数据目录内")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        private = _windows_private(stream.fileno()) if os.name == "nt" else (
            info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600
        )
        if not stat.S_ISREG(info.st_mode) or not private:
            raise ValueError("令牌文件权限过宽，仅允许当前用户访问（POSIX 0600）")
        token = stream.read(65537).strip()
        if len(token) > 65536 or not token or not all(33 <= char < 127 for char in token):
            raise ValueError("令牌文件格式错误")
        return token.decode("ascii")


def load_config(*, team_mode: bool = False, path: Path | None = None) -> Config:
    cfg = Config()
    path = path or Path(os.environ.get("LINKEE_GATEWAY") or memory_root().parent / "gateway.json")
    if not path.is_file():
        return cfg
    if team_mode:
        cfg.errors.append("团队模式已忽略网关配置")
        return cfg
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        return Config(errors=["无法读取网关配置"])
    if not isinstance(data, dict) or not isinstance(data.get("upstreams", []), list):
        return Config(errors=["网关配置格式错误"])
    if data.get("default_query", "personal") not in ("personal", "all"):
        return Config(errors=["default_query 须为 personal 或 all"])
    cfg.default_query = data.get("default_query", "personal")
    for i, item in enumerate(data.get("upstreams", []), 1):
        name = item.get("name") if isinstance(item, dict) else None
        if (not isinstance(name, str) or not name.strip() or "::" in name or len(name) > 64
                or name in {"personal", "all", *cfg.upstreams} or not name.isprintable()):
            cfg.errors.append(f"第 {i} 个上游的名称无效或重复")
            continue
        try:
            url = urlsplit(item["url"])
            timeout = float(item.get("timeout_seconds", 2))
            keywords = item.get("keywords", [])
            if (not url.hostname or url.username or url.password or url.query or url.fragment
                    or url.scheme not in {"https", "http"} or "token" in item
                    or not math.isfinite(timeout) or timeout <= 0
                    or not isinstance(keywords, list) or not all(isinstance(w, str) for w in keywords)):
                raise ValueError
            filename = item["token_file"]
            if not isinstance(filename, str):
                raise ValueError
        except (TypeError, KeyError, ValueError, AttributeError):
            cfg.errors.append(f"{name} 的配置无效")
            continue
        try:
            token = read_token(path.parent, filename)
        except ValueError as exc:
            cfg.errors.append(f"{name} {exc}")
            continue
        except OSError:
            cfg.errors.append(f"{name} 无法读取令牌")
            continue
        cfg.upstreams[name] = Endpoint(name, item["url"], token, timeout, tuple(w.strip() for w in keywords if w.strip()))
    bindings = data.get("bindings", [])
    if isinstance(bindings, list):
        for rule in bindings:
            if (isinstance(rule, dict) and all(isinstance(v, str) for v in rule.values())
                    and rule.get("domain") in cfg.upstreams and (rule.get("path") or rule.get("client"))):
                cfg.bindings.append(rule)
            else:
                cfg.errors.append("忽略了无效的绑定规则")
    return cfg
