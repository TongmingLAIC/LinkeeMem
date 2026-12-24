"""产品目录与共享配置。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv

SHARED_AGENT = "shared"
DEFAULT_PROFILE = "shared"


def product_root() -> Path:
    return Path(__file__).resolve().parents[2]


def memory_root() -> Path:
    raw = os.environ.get("LINKEE_DATA_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    root = product_root()
    current = root / "data" / "memory"
    previous = root / "data" / "datamind"
    if previous.exists() and not current.exists():
        return previous
    return current


def shared_profile() -> str:
    return os.environ.get("LINKEE_PROFILE", "").strip() or DEFAULT_PROFILE


def prepare_environment() -> None:
    """所有智能体读写同一份 profile 和同一份数据目录。"""
    root = product_root()
    # Resolve against the product, not the MCP client's working directory.
    # Explicit process settings (including empty values) take precedence.
    load_dotenv(root / ".env", override=False, encoding="utf-8-sig")
    profile = shared_profile()
    os.environ["LINKEE_PROFILE"] = profile
    os.environ["LINKEE_DATA_ROOT"] = str(memory_root())
    os.environ.setdefault("SKILL_EVOLUTION_DATA_DIR", str(root / "data" / "evolution"))
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for source, target in (
        ("LINKEE_LLM_BASE_URL", "SKILL_EVOLUTION_LLM_BASE_URL"),
        ("LINKEE_LLM_API_KEY", "SKILL_EVOLUTION_LLM_API_KEY"),
        ("LINKEE_LLM_MODEL", "SKILL_EVOLUTION_LLM_MODEL"),
    ):
        if os.environ.get(source) and not os.environ.get(target):
            os.environ[target] = os.environ[source]


def extra_path_roots() -> list[Path]:
    """LINKEE__HOOKS__PATH_ALLOWLIST_EXTRA 追加的目录：JSON 数组，每项是一个目录，写得不合规的项不计入。"""
    raw = os.environ.get("LINKEE__HOOKS__PATH_ALLOWLIST_EXTRA", "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    items = items if isinstance(items, list) else [items]
    return [Path(item.strip()).expanduser() for item in items if isinstance(item, str) and item.strip()]


def allowed_path_roots(data_dir: Path, extra: list[Path] | None = None) -> list[Path]:
    """按路径读取本地文件的工具可以访问的目录，范围沿用旧引擎的默认值。

    数据目录总是允许。本机使用（LINKEE_REMOTE 不是 1）再加上进程工作目录及其上一级、系统临时目录；
    HTTP 入口只留数据目录，远程调用方可以传任意路径。
    """
    roots = [Path(data_dir).expanduser()]
    if os.environ.get("LINKEE_REMOTE", "").strip() != "1":
        cwd = Path.cwd()
        roots.extend([cwd, cwd.parent, Path(tempfile.gettempdir())])
        if os.name != "nt":
            # macOS 和部分 Linux 上 /tmp 不在 tempfile 的临时目录里，或者是 /private/tmp 的链接。
            roots.extend([Path("/tmp"), Path("/private/tmp")])
    roots.extend(extra or [])
    roots.extend(extra_path_roots())
    unique: dict[str, Path] = {}
    for root in roots:
        # 工作目录的上一级常常就是临时目录，重复的只留一个。
        unique.setdefault(os.path.normcase(str(root.expanduser().resolve(strict=False))), root)
    return list(unique.values())


def resolve_allowed_path(raw: str, roots: list[Path]) -> Path:
    """解析路径并确认它在允许的目录之内：先跟随符号链接和 .. 再比较，不在范围内就拒绝。"""
    if not str(raw or "").strip():
        raise ValueError("请提供 path")
    try:
        resolved = Path(raw).expanduser().resolve(strict=False)
    except (OSError, ValueError) as exc:
        raise ValueError(f"路径无法解析：{exc}") from None
    for root in roots:
        try:
            resolved.relative_to(Path(root).expanduser().resolve(strict=False))
            return resolved
        except ValueError:
            continue
    pretty = "、".join(str(r) for r in roots)
    raise ValueError(
        f"文件不在允许导入的目录内：{resolved}。允许的目录：{pretty}。"
        "请把文件移到这些目录下再导入，或用 LINKEE__HOOKS__PATH_ALLOWLIST_EXTRA 追加目录")
