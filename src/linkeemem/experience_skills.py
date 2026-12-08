"""经验评测通过后写进团队的技能库；旧版被修订时再撤下。

写出的文件和 skill_upsert 的一样：<技能库>/<名字>/SKILL.md，开头是 name、version、description、keywords 四行。
多带一行 experience_id：读的时候不认它，删的时候靠它核对，所以不会删掉别人手写的同名技能。
运行时每次调用都重新读盘，写完就能被 skill_search 搜到，不用重启。
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

# 和 SkillsService.upsert 用的是同一条规则。
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
VERSION = "1.0.0"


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
) -> dict[str, Any]:
    """把一条经验写成一个技能。

    返回 {"published": True, "name": 技能名}。写不了时 published 为 False 并带 reason，调用方照常往下走：
    发布是审批之外多做的事，不该让审批失败。
    """
    try:
        skill = free_name(profile, experience_id=experience_id, wanted=name)
        write_skill(profile, skill, experience_id=experience_id, description=description, body=body, keywords=keywords)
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
    if marker.exists() and _owner(marker) != experience_id:
        raise ValueError(f"技能 {skill} 已经被别的技能占用")
    directory.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        "---\n"
        f"name: {skill}\n"
        f"version: {json.dumps(VERSION)}\n"
        f"description: {json.dumps(description.strip(), ensure_ascii=False)}\n"
        f"keywords: {json.dumps(shown, ensure_ascii=False)}\n"
        f"experience_id: {experience_id}\n"
        "---\n\n"
        f"{text}\n",
        encoding="utf-8",
    )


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
