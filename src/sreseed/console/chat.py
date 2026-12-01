"""Text-only model transport for console conversations."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from sreseed.settings import load_settings, resolve_llm_api_key


class ChatUnavailableError(RuntimeError):
    """Raised when the configured chat model cannot return a response."""


class ChatResponder(Protocol):
    """Generate one text response without exposing tools to the model."""

    def respond(self, *, system_prompt: str, messages: Sequence[dict[str, str]]) -> str:
        """Return an assistant response for the supplied conversation."""


class DeepSeekChatResponder:
    """Call the configured OpenAI-compatible DeepSeek chat endpoint."""

    def respond(self, *, system_prompt: str, messages: Sequence[dict[str, str]]) -> str:
        settings = load_settings().llm
        api_key = resolve_llm_api_key()
        if not api_key:
            raise ChatUnavailableError(
                "请在 conf/config.yaml 配置 llm.api_key, 或设置 DEEPSEEK_API_KEY"
            )
        endpoint = _chat_completions_endpoint(settings.base_url)
        body = json.dumps(
            {
                "model": settings.model,
                "messages": [{"role": "system", "content": system_prompt}, *messages],
                "temperature": 0.2,
                "max_tokens": 1000,
                "stream": False,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "SRESeed-Console/0.1",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=60) as response:
                payload: Any = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise ChatUnavailableError(f"模型请求失败 (HTTP {exc.code})") from exc
        except (URLError, TimeoutError) as exc:
            raise ChatUnavailableError("模型服务当前不可用, 请稍后重试") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ChatUnavailableError("模型返回了无法解析的响应") from exc

        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ChatUnavailableError("模型响应缺少对话内容") from exc
        if not isinstance(content, str) or not content.strip():
            raise ChatUnavailableError("模型返回了空回复")
        return content.strip()


def _chat_completions_endpoint(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    parsed = urlparse(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ChatUnavailableError("llm.base_url 必须是有效的 HTTP 或 HTTPS 地址")
    if normalized.endswith("/chat/completions"):
        return normalized
    return f"{normalized}/chat/completions"
