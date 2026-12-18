"""成文后校验经验，敏感内容在展示和落库之前统一替换。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_PATH = r"(?:[A-Za-z]:\\|/home/|/Users/)"
_PRIVATE = re.compile(
    rf"""(?P<path>"{_PATH}[^"\r\n]*"|'{_PATH}[^'\r\n]*'|{_PATH}[^\s"'`<>，。；、)）\]]*)"""
    r"|(?<![A-Za-z0-9_])(?:sk-|ghp_)[A-Za-z0-9_+=/-]+"
    r"|(?<![a-zA-Z0-9+/])[a-zA-Z0-9+/]{40,}={0,2}"
)
# 原因会进入 dream_sessions，不包含模型正文。
BAD_HEADER = "经验缺少 SKILL.md frontmatter 或正文，请按模板重新生成"
BAD_NAME = "经验 name 不合法，请在 frontmatter 和 JSON 里使用相同的英文 kebab-case 名称，最多 64 字符"
TOO_LONG = "经验超过 300 行，请精简后重新生成"
VALIDATION_ERRORS = (BAD_HEADER, BAD_NAME, TOO_LONG)


def clean_note(value: Any) -> str:
    """经验评分意见与修订说明同样不保留本机路径或密钥。"""
    if not isinstance(value, str):
        return ""
    return _PRIVATE.sub(lambda m: "<路径>" if m["path"] else "<密钥>", value).strip()[:300]


@dataclass
class CheckResult:
    draft: dict[str, Any]
    error: str = ""
    redacted: int = 0
    unverified: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.error


def _unverified(body: list[str], messages: list[dict[str, str]]) -> list[str]:
    """只从工具调用和返回值核对命令。用户和助手的推测不算证据。"""
    words: set[str] = set()
    for item in messages:
        if item.get("role") in {"tool", "toolResult"}:
            for key in ("toolName", "name", "content"):
                words.update(re.findall(r"[\w.-]+", str(item.get(key) or "")))
    missing: dict[str, None] = {}
    fence = ""
    for raw in body:
        line = raw.strip()
        if not fence:
            match = re.match(r"^(`{3,}|~{3,})", line)
            if match:
                fence = match[1]
            continue
        if line.startswith(fence) and not line.strip(fence[0]):
            fence = ""
            continue
        line = line.removeprefix("$ ").strip()
        if line and not line.startswith(("#", "//")) and line.split()[0] not in words:
            missing[line] = None
    return list(missing)


def check_skill(draft: dict[str, Any], messages: list[dict[str, str]]) -> CheckResult:
    """返回净化后的副本。缺失或错误的名称不作为技能名使用。"""
    md = draft.get("skillMd")
    if not isinstance(md, str):
        return CheckResult({}, BAD_HEADER)
    lines = md.strip().splitlines()
    if len(lines) > 300:
        return CheckResult({}, TOO_LONG)
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        return CheckResult({}, BAD_HEADER)
    end = lines.index("---", 1)
    if not lines[end + 1:]:
        return CheckResult({}, BAD_HEADER)
    names = [line[5:].strip() for line in lines[1:end] if line.startswith("name:")]
    name = names[0] if len(names) == 1 else ""
    if len(name) >= 2 and name[0] in "\"'" and name[-1] == name[0]:
        name = name[1:-1]
    if (not _NAME.fullmatch(name) or len(name) > 64 or draft.get("name", name) != name
            or _PRIVATE.search(name)):
        return CheckResult({}, BAD_NAME)

    result = CheckResult({"name": name})

    def replace(match: re.Match[str]) -> str:
        result.redacted += 1
        return "<路径>" if match["path"] else "<密钥>"

    def clean(value: Any) -> str:
        return _PRIVATE.sub(replace, value) if isinstance(value, str) else ""

    for key in ("skillMd", "description", "shortcut"):
        result.draft[key] = clean(draft.get(key)).strip()
    triggers = draft.get("triggers")
    result.draft["triggers"] = [clean(t) for t in triggers[:4] if isinstance(t, str)] if isinstance(triggers, list) else []
    for key in ("scripts", "references"):
        files = draft.get(key)
        if isinstance(files, list):
            result.draft[key] = [
                {"filename": clean(item["filename"]), "content": clean(item["content"])}
                for item in files if isinstance(item, dict) and isinstance(item.get("filename"), str)
                and isinstance(item.get("content"), str)
            ]
    result.unverified = _unverified(result.draft["skillMd"].splitlines()[end + 1:], messages)
    return result


def _one_edit(left: str, right: str) -> bool:
    if len(left) > len(right):
        left, right = right, left
    if len(right) - len(left) > 1:
        return False
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) <= 1
    offset = next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), len(left))
    return left[offset:] == right[offset + 1:]


def check_terms(source_text: str, output_text: str, terms: list[dict[str, Any]]) -> list[dict[str, str]]:
    """只有原词在输出中完全消失，且有别名或近似写法时才报告。"""
    from linkeemem.terms import contains

    issues = []
    for row in terms:
        word = row["term"]
        if not contains(source_text, word) or contains(output_text, word):
            continue
        changed = next((a for a in row.get("aliases", []) if contains(output_text, a)), "")
        if not changed and len(word) >= 3:
            candidates = re.findall(r"[a-zA-Z0-9_-]+|[一-鿿]+", output_text)
            for value in candidates:
                if value.isascii():
                    if _one_edit(value.casefold(), word.casefold()):
                        changed = value
                        break
                else:
                    for size in (len(word), len(word) + 1, len(word) - 1):
                        changed = next((value[i:i + size] for i in range(len(value) - size + 1)
                                        if _one_edit(value[i:i + size], word)), "")
                        if changed:
                            break
                if changed:
                    break
        if changed:
            issues.append({"term": word, "found": changed})
    return issues


def check_card(card: Any, members: dict[str, dict]) -> CheckResult:
    """只放行引用本事件原文、且所有编号与数值能复核的事件卡。"""
    from datetime import datetime, timedelta, timezone
    if not isinstance(card, dict):
        return CheckResult({}, "事件卡必须是对象")
    title, summary, refs = card.get("title"), card.get("summary"), card.get("evidence")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 20:
        return CheckResult({}, "标题需要 1 至 20 字")
    if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 120:
        return CheckResult({}, "摘要需要 1 至 120 字")
    if not isinstance(refs, list) or not refs or any(not isinstance(r, str) or r not in members for r in refs):
        return CheckResult({}, "事件卡引用的成员不存在或属于其他事件")
    date_pattern = re.compile(r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?")
    tokens = re.compile(r"[A-Za-z0-9_]*\d[A-Za-z0-9_-]*(?:\.\d+)?")

    def normalize(text):
        return date_pattern.sub(lambda m: "%04d-%02d-%02d" % tuple(map(int, m.groups())), text).upper()

    facts = set()
    for ref in refs:
        member = members[ref]
        text = member["text"]
        occurred = member.get("occurred_at", member.get("occurredAt"))
        if isinstance(occurred, (int, float)):
            base = datetime.fromtimestamp(occurred, timezone.utc).date()
            for phrase, days in (("昨天", -1), ("今天", 0), ("明天", 1), ("后天", 2)):
                if phrase in text:
                    text += " " + (base + timedelta(days=days)).isoformat()
        facts.update(tokens.findall(normalize(text)))
    missing = set(tokens.findall(normalize(title + " " + summary))) - facts
    if missing:
        return CheckResult({}, "事件卡出现未获原文支持的数字、日期或单号")
    return CheckResult({"title": title.strip(), "summary": summary.strip(), "evidence": list(dict.fromkeys(refs))})


def protect_terms(profile: str, source: str, text: str) -> tuple[str, list[dict[str, str]]]:
    from linkeemem.settings_store import library_setting
    from linkeemem.terms import lookup

    terms = lookup(profile, source)
    if not terms or not library_setting(profile, "terms.protect", True):
        return text, []
    issues = check_terms(source, text, terms)
    for issue in issues:
        text = re.sub(re.escape(issue["found"]), lambda _: issue["term"], text, flags=re.I)
    return text, issues
