"""写入记录前清理验证码、证件号、银行卡和密钥。"""
from __future__ import annotations

import re
from typing import Any

_CODE = re.compile(r"((?:验证码|校验码|(?<![a-z])code)\s*(?:是|为|is)?\s*[:：=]?\s*)[0-9]{4,8}(?![0-9])", re.I)
_NUMBER = re.compile(r"(?<![0-9])[0-9]{13,19}[Xx]?(?![0-9])")
_KEY = re.compile(r"(?:sk-|ghp_|AKIA)[a-zA-Z0-9_-]+|(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40,}={0,2}")
_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)


def _number(value: str) -> str:
    if len(value) == 18 and value[:17].isdigit():
        total = sum(int(digit) * weight for digit, weight in zip(value, _WEIGHTS))
        if "10X98765432"[total % 11] == value[-1].upper():
            return "<身份证>"
    if value.isdigit() and len(value) <= 19:
        digits = [int(digit) for digit in reversed(value)]
        total = sum(digits[::2]) + sum(2 * x - 9 if x >= 5 else 2 * x for x in digits[1::2])
        if total % 10 == 0:
            return "<卡号>"
    return value


def redact(text: str) -> tuple[str, int]:
    text, count = _CODE.subn(lambda m: m[1] + "<验证码>", text)
    text, keys = _KEY.subn("<密钥>", text)

    def number(match: re.Match) -> str:
        nonlocal count
        clean = _number(match[0])
        count += int(clean != match[0])
        return clean

    return _NUMBER.sub(number, text), count + keys


def clean_data(value: Any, *, position: bool = False, structured: bool = False) -> tuple[Any, int]:
    """递归清理记录。结构化片段还处理字段名、独立验证码字段和数字形式的卡号。"""
    if isinstance(value, str):
        return redact(value)
    if structured and type(value) is int and 10**12 <= value < 10**19:
        masked, n = redact(str(value))
        return (masked, n) if n else (value, 0)
    if isinstance(value, list):
        cleaned = [clean_data(item, position=position, structured=structured) for item in value]
        return [item for item, _ in cleaned], sum(count for _, count in cleaned)
    if isinstance(value, dict):
        result = {}
        count = 0
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("data 中的字段名必须是字符串")
            if position and key.lower() in {"latitude", "longitude", "lat", "lng"}:
                count += 1
                continue
            if structured:
                if redact(key)[1]:
                    count += 1
                    continue
                if key.lower() in {"验证码", "校验码", "code"} and isinstance(item, (int, str)) \
                        and re.fullmatch(r"[0-9]{4,8}", str(item).strip()):
                    result[key] = "<验证码>"
                    count += 1
                    continue
            result[key], n = clean_data(item, position=position, structured=structured)
            count += n
        return result, count
    return value, 0
