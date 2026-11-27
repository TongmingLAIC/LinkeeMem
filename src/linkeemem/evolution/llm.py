"""OpenAI-compatible chat completion. No third-party HTTP client."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

DEFAULT_TIMEOUT_S = 60.0
# Rate limits, overload and gateway errors pass; a retry later may succeed.
_TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}


class LlmNotConfigured(RuntimeError):
    pass


class LlmError(RuntimeError):
    """A failed model call. ``transient`` means trying again later may work."""

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


def timeout_from_env() -> float:
    raw = os.environ.get("LINKEE_LLM_TIMEOUT", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT_S
    except ValueError:
        value = DEFAULT_TIMEOUT_S
    return min(max(value, 1.0), 600.0)


class ChatClient:
    def __init__(self, base_url: str, api_key: str, model: str, timeout_s: float | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        # One call waits at most this long; generation makes up to three calls.
        self.timeout_s = timeout_s if timeout_s is not None else timeout_from_env()
        self.last_error: dict[str, Any] | None = None

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def complete(self, prompt: str, *, max_tokens: int = 1500) -> str:
        try:
            content = self._complete(prompt, max_tokens=max_tokens)
        except LlmError as exc:
            self.last_error = {
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "reason": str(exc)[:300],
                "transient": exc.transient,
            }
            raise
        self.last_error = None
        return content

    def _complete(self, prompt: str, *, max_tokens: int) -> str:
        if not self.configured:
            raise LlmNotConfigured("未配置 SKILL_EVOLUTION_LLM_BASE_URL / API_KEY / MODEL")
        url = self.base_url
        if not url.endswith("/chat/completions"):
            url = f"{url}/chat/completions"
        body = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        started = time.monotonic()
        try:
            host = (urlparse(url).hostname or "").lower()
            opener = (
                urllib.request.build_opener(urllib.request.ProxyHandler({}))
                if host in {"127.0.0.1", "localhost", "::1"}
                else None
            )
            call = opener.open if opener is not None else urllib.request.urlopen
            with call(request, timeout=self.timeout_s) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise LlmError(f"LLM HTTP {exc.code}: {detail}", transient=exc.code in _TRANSIENT_STATUS) from exc
        except urllib.error.URLError as exc:
            raise LlmError(f"LLM 请求失败: {exc.reason}", transient=True) from exc
        except (TimeoutError, OSError) as exc:
            # A read timeout or a dropped connection is not a URLError.
            waited = round(time.monotonic() - started)
            raise LlmError(f"LLM 请求超时或连接中断（{waited} 秒）: {type(exc).__name__}", transient=True) from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LlmError("LLM 响应不是 JSON", transient=True) from exc
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LlmError("LLM 响应缺少 content") from exc
        if not isinstance(content, str) or not content.strip():
            raise LlmError("LLM 返回空内容")
        return content
