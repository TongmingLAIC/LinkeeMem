"""上传内容的解码和限制：MCP 工具和管理端上传接口共用。"""
from __future__ import annotations

import base64
import binascii
from typing import Any

MAX_UPLOAD_BYTES = 20 * 1024 * 1024


def decode_upload(arguments: dict[str, Any], limit: int = MAX_UPLOAD_BYTES) -> bytes:
    """把 contentBase64（或 data URL）解码成文件字节，并检查大小上限。"""
    raw = arguments.get("contentBase64")
    if raw is None:
        raw = arguments.get("content")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("请提供 contentBase64（文件内容的 base64 编码）")
    text = raw.strip()
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1]
    try:
        data = base64.b64decode(text)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("contentBase64 不是有效的 base64 内容") from exc
    if not data:
        raise ValueError("文件内容为空")
    if len(data) > limit:
        raise ValueError(f"文件太大，单文件最多 {limit // (1024 * 1024)}MB")
    return data
