"""经验评测通过后写进团队的技能库；旧版被修订时再撤下。

写出的文件和 skill_upsert 的一样：<技能库>/<名字>/SKILL.md，开头是 name、version、description、keywords 四行。
多带一行 experience_id：读的时候不认它，删的时候靠它核对，所以不会删掉别人手写的同名技能。
运行时每次调用都重新读盘，写完就能被 skill_search 搜到，不用重启。
"""
from __future__ import annotations

import json
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

# 和 SkillsService.upsert 用的是同一条规则。
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
VERSION = "1.0.0"


def version_text(value: Any) -> str:
    """旧经验未登记版本时视为首版。"""
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}", value) else VERSION


def next_version(value: Any, upgrade: str) -> str:
    major, minor, patch = map(int, version_text(value).split("."))
    if upgrade == "major":
        return f"{major + 1}.0.0"
    if upgrade == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def skills_dir(profile: str) -> Path:
    """这个库的技能目录，和 skill_upsert、skill_search 读写的是同一个。"""
    return settings_for(profile).data.profile_skills_dir


def settings_for(profile: str):
    """这个库的存储设置，和引擎每次处理调用时取的是同一份。"""
    from linkeemem.engine.mcp import load_settings

    return load_settings(profile)


def publish(
    profile: str,
    *,
    experience_id: str,
    name: str,
    description: str,
    body: str,
    keywords: list[str] | None = None,
    version: str = VERSION,
) -> dict[str, Any]:
    """把一条经验写成一个技能。

    返回 {"published": True, "name": 技能名}。写不了时 published 为 False 并带 reason，调用方照常往下走：
    发布是审批之外多做的事，不该让审批失败。
    """
    try:
        skill = free_name(profile, experience_id=experience_id, wanted=name)
        write_skill(profile, skill, experience_id=experience_id, description=description, body=body, keywords=keywords, version=version)
        return {"published": True, "name": skill}
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never raised past the approval
        return {"published": False, "reason": f"{type(exc).__name__}: {exc}"[:300]}


def write_skill(
    profile: str,
    skill: str,
    *,
    experience_id: str,
    description: str,
    body: str,
    keywords: list[str] | None = None,
    version: str = VERSION,
    replace_owner: str = "",
) -> None:
    """写出 SKILL.md。名字要先经 free_name 定下来；写不了就抛出来。

    目标位置上已经是别的技能（不是这条经验写的）时不覆盖。
    """
    # 经验正文自带一层 frontmatter（name、description、shortcut）；技能文件有自己的一层，这层去掉。
    text = body.strip()
    matched = _FRONTMATTER_RE.match(text)
    inner = _header(matched.group(1)) if matched else {}
    if matched:
        text = matched.group(2).strip()
    if not description.strip():
        description = inner.get("description") or skill
    if not keywords:
        keywords = [inner["shortcut"]] if inner.get("shortcut") else []
    shown = [str(item).strip() for item in keywords if str(item).strip()]
    directory = skills_dir(profile) / skill
    marker = directory / "SKILL.md"
    if marker.exists():
        owner = _owner(marker)
        if owner != experience_id and not (replace_owner and owner == replace_owner):
            raise ValueError(f"技能 {skill} 已经被别的技能占用")
    directory.mkdir(parents=True, exist_ok=True)
    text = (
        "---\n"
        f"name: {skill}\n"
        f"version: {json.dumps(version_text(version))}\n"
        f"description: {json.dumps(description.strip(), ensure_ascii=False)}\n"
        f"keywords: {json.dumps(shown, ensure_ascii=False)}\n"
        f"experience_id: {experience_id}\n"
        "---\n\n"
        f"{text}\n"
    )
    _replace_file(marker, text.encode("utf-8"))


def _replace_file(marker: Path, data: bytes) -> None:
    """同目录临时文件加原子替换，读者只会看到完整的技能文件。"""
    stream = tempfile.NamedTemporaryFile(dir=marker.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        temporary.replace(marker)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def restore_publication(
    profile: str, current_id: str, current_name: str, previous_id: str, previous_name: str,
    *, body: str, description: str, keywords: list[str], version: str,
) -> Iterator[None]:
    """与库事务一起恢复发布状态。只修改这两版经验拥有的 SKILL.md。"""
    if not (current_name or previous_name):
        yield
        return
    root = skills_dir(profile)
    before: dict[Path, bytes | None] = {}
    for name in {current_name, previous_name} - {""}:
        if not _NAME_RE.fullmatch(name):
            raise ValueError("技能名不合法，请先检查发布记录")
        marker = root / name / "SKILL.md"
        if marker.parent.is_symlink() or marker.is_symlink():
            raise ValueError("技能目录含符号链接，请先检查发布记录")
        if marker.exists() and _owner(marker) not in {current_id, previous_id}:
            raise ValueError("技能已由其他记录占用，未回滚")
        before[marker] = marker.read_bytes() if marker.exists() else None
    try:
        if previous_name:
            write_skill(profile, previous_name, experience_id=previous_id, body=body,
                        description=description, keywords=keywords, version=version,
                        replace_owner=current_id if previous_name == current_name else "")
        if current_name and current_name != previous_name:
            current = root / current_name / "SKILL.md"
            if _owner(current) == current_id:
                current.unlink()
        yield
    except Exception:
        for marker, original in before.items():
            if original is not None:
                if not marker.exists() or marker.read_bytes() != original:
                    _replace_file(marker, original)
            elif marker.exists() and _owner(marker) == previous_id:
                marker.unlink()
        raise


def unpublish(profile: str, skill_name: str, *, experience_id: str = "") -> bool:
    """删掉一条经验发布出去的技能。

    只有文件里记着是这条经验写的才删：给了 experience_id 就必须对得上，不给也必须是某条经验发布的。
    别人手写的同名技能不动，返回 False。
    """
    name = str(skill_name or "").strip()
    if not _NAME_RE.fullmatch(name):
        return False
    directory = skills_dir(profile) / name
    marker = directory / "SKILL.md"
    if not marker.is_file():
        return False
    owner = _owner(marker)
    if not owner or (experience_id and owner != experience_id):
        return False
    shutil.rmtree(directory, ignore_errors=True)
    return not directory.exists()


def free_name(profile: str, *, experience_id: str, wanted: str) -> str:
    """这条经验的技能该叫什么。

    经验名转成小写字母、数字和连字符。转不出来（名字里一个字母数字都没有）、和内置技能重名、
    或者已经有一条别的经验用了这个名字时，改用带经验编号后缀的名字。同一条经验重复发布沿用原名。
    """
    slug = re.sub(r"[^a-z0-9]+", "-", wanted.lower()).strip("-")[:64].strip("-")
    base = slug if _NAME_RE.fullmatch(slug) else f"experience-{experience_id[:8]}"
    if _free(profile, base, experience_id):
        return base
    candidate = f"{base[:56].rstrip('-')}-{experience_id[:6]}"
    if _free(profile, candidate, experience_id):
        return candidate
    raise ValueError(f"技能名 {candidate} 已被占用")


def _free(profile: str, name: str, experience_id: str) -> bool:
    """这个名字能不能给这条经验用：内置技能没占，库里要么没人用，要么就是这条经验自己写的。"""
    from linkeemem.engine.capabilities.skills.loader import discover_skills

    settings = settings_for(profile)
    if any(manifest.name == name for manifest in discover_skills(settings.data.skills_dir)):
        return False
    marker = settings.data.profile_skills_dir / name / "SKILL.md"
    if not marker.exists():
        return True
    owner = _owner(marker)
    return bool(owner) and owner == experience_id


def _owner(marker: Path) -> str:
    """这个技能文件是哪条经验写的；不是经验发布的技能返回空串。"""
    try:
        matched = _FRONTMATTER_RE.match(marker.read_text(encoding="utf-8"))
    except OSError:
        return ""
    return _header(matched.group(1)).get("experience_id", "") if matched else ""


def _header(text: str) -> dict[str, str]:
    """frontmatter 里的单值项，够认出 description、shortcut 和 experience_id。"""
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip():
            values[key.strip()] = value.strip().strip("'\"")
    return values
