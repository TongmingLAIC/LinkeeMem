"""OpenAI-compatible chat completion. No third-party HTTP client."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from linkeemem.request_trace import timed, span

DEFAULT_TIMEOUT_S = 60.0
# Rate limits, overload and gateway errors pass; a retry later may succeed.
_TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
# 有的模型默认先思考再回答，思考的 token 也算在 max_tokens 里。摘要这一步只给 800 个 token，
# 思考就用去了大半，正文被截断成半截 JSON，这一步随之失败。下面这些服务接受关闭思考的字段，
# 关掉后正文几百个 token 就够了。别的服务不一定认这个字段，所以只对已知的服务加。
THINKING_OFF_HOSTS = ("bigmodel.cn",)
THINKING_OFF_BODY = {"thinking": {"type": "disabled"}}
# 要补进每次模型请求的字段，一个 JSON 对象；用来覆盖上面的默认值，或适配别的服务。
EXTRA_BODY_ENV = "LINKEE_LLM_EXTRA_BODY"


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


def extra_body_from_env(base_url: str) -> dict[str, Any]:
    """每次模型请求要补的字段：已知会先思考的服务默认关掉思考，再用环境变量补充或覆盖。"""
    extra: dict[str, Any] = {}
    host = (urlparse(base_url).hostname or "").lower()
    if host.endswith(THINKING_OFF_HOSTS):
        extra.update(THINKING_OFF_BODY)
    raw = os.environ.get(EXTRA_BODY_ENV, "").strip()
    if not raw:
        return extra
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        extra.update(parsed)
    else:
        # 配置写错了不影响使用：按默认值继续请求，只提示一下。
        print(f"[linkeemem] {EXTRA_BODY_ENV} 不是 JSON 对象，已忽略", file=sys.stderr)
    return extra


def note_error(client: Any, exc: BaseException) -> None:
    """记住一次失败的模型步骤。模型给了回答但内容用不了时，状态里也要看得出为什么跳过。"""
    record = getattr(client, "note_error", None)
    if callable(record):
        record(exc)


class ChatClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        # 续写和首次请求各自使用这个超时。
        self.timeout_s = timeout_s if timeout_s is not None else timeout_from_env()
        self.extra_body = extra_body_from_env(self.base_url) if extra_body is None else dict(extra_body)
        self.last_error: dict[str, Any] | None = None

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def complete(self, prompt: str, *, max_tokens: int = 1500) -> str:
        try:
            content = self._complete(prompt, max_tokens=max_tokens)
        except LlmError as exc:
            self.note_error(exc)
            raise
        self.last_error = None
        return content

    def note_error(self, exc: BaseException) -> None:
        transient = bool(getattr(exc, "transient", False))
        self.last_error = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "reason": str(exc)[:300],
            "transient": transient,
        }

    @timed("model.request")
    def _complete(self, prompt: str, *, max_tokens: int, partial: str = "", schema: dict | None = None) -> str:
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
            **self.extra_body,
        }
        if partial:
            body["messages"] = [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": partial},
                {"role": "user", "content": "从断开的地方接着写完，只输出剩下的部分"},
            ]
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "event_cards", "strict": True, "schema": schema}}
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
            if schema is not None and exc.code in (400, 422) and any(
                word in detail.lower() for word in ("response_format", "json_schema", "schema", "structured output")
            ):
                return self._complete(prompt, max_tokens=max_tokens, partial=partial)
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
            choice = payload["choices"][0]
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LlmError("LLM 响应缺少 content") from exc
        if isinstance(choice, dict) and choice.get("finish_reason") == "length":
            # 每一步最多续写一次，保留分界处的空白和 JSON 转义。
            reason = f"LLM 输出被 max_tokens={max_tokens} 截断"
            if partial or not isinstance(content, str) or not content.strip():
                raise LlmError(reason, transient=True)
            try:
                combined = content + self._complete(prompt, max_tokens=max_tokens, partial=content)
                if "{" in content:
                    json.loads(combined[combined.index("{"):combined.rfind("}") + 1])
            except (LlmError, ValueError) as exc:
                raise LlmError(f"{reason}，续写未完成", transient=True) from exc
            return combined
        if not isinstance(content, str) or not content.strip():
            raise LlmError("LLM 返回空内容")
        return content

    def complete_schema(self, prompt: str, schema: dict, *, max_tokens: int = 1500) -> str:
        try:
            content = self._complete(prompt, max_tokens=max_tokens, schema=schema)
        except LlmError as exc:
            self.note_error(exc)
            raise
        self.last_error = None
        return content
