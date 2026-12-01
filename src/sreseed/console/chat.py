"""Text-only model transport for console conversations."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from sreseed.settings import load_settings, resolve_llm_api_key


class ChatUnavailableError(RuntimeError):
    """Raised when the configured chat model cannot return a response."""


class ChatResponder(Protocol):
    """Generate one text response."""

    def respond(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
    ) -> str:
        """Return an assistant response for the supplied conversation."""


ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]


class ToolAwareChatResponder(Protocol):
    """Generate a response while resolving bounded model tool calls."""

    def respond_with_tools(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        execute_tool: ToolExecutor,
    ) -> str:
        """Return the final assistant response after tool-call rounds."""


class DeepSeekChatResponder:
    """Call the configured OpenAI-compatible DeepSeek chat endpoint."""

    def respond(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
    ) -> str:
        message = self._complete([{"role": "system", "content": system_prompt}, *messages])
        return self._message_content(message)

    def respond_with_tools(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        execute_tool: ToolExecutor,
    ) -> str:
        conversation = [
            {"role": "system", "content": system_prompt},
            *(dict(message) for message in messages),
        ]
        for _round in range(6):
            message = self._complete(conversation, tools=tools)
            tool_calls = message.get("tool_calls")
            if not tool_calls:
                return self._message_content(message)
            if not isinstance(tool_calls, list) or len(tool_calls) > 4:
                raise ChatUnavailableError("模型返回了无效的工具调用")
            conversation.append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": tool_calls,
                }
            )
            for call in tool_calls:
                if not isinstance(call, dict):
                    raise ChatUnavailableError("模型返回了无效的工具调用")
                function = call.get("function")
                call_id = call.get("id")
                if not isinstance(function, dict) or not isinstance(call_id, str):
                    raise ChatUnavailableError("模型返回了无效的工具调用")
                name = function.get("name")
                raw_arguments = function.get("arguments", "{}")
                if not isinstance(name, str):
                    raise ChatUnavailableError("模型工具调用缺少名称")
                try:
                    parsed_arguments: Any = (
                        json.loads(raw_arguments)
                        if isinstance(raw_arguments, str)
                        else raw_arguments
                    )
                except json.JSONDecodeError as exc:
                    raise ChatUnavailableError("模型工具参数不是有效 JSON") from exc
                if not isinstance(parsed_arguments, dict):
                    raise ChatUnavailableError("模型工具参数必须是 JSON 对象")
                result_summary: Any = None
                try:
                    result = execute_tool(name, parsed_arguments)
                    result_summary = result.get("summary")
                    tool_payload = {"ok": True, **result}
                except Exception as exc:
                    tool_payload = {
                        "ok": False,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    }
                serialized_tool_payload = json.dumps(
                    tool_payload,
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if len(serialized_tool_payload) > 50_000:
                    serialized_tool_payload = json.dumps(
                        {
                            "ok": tool_payload["ok"],
                            "summary": result_summary,
                            "truncated": True,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": serialized_tool_payload,
                    }
                )
        raise ChatUnavailableError("模型超过了单次对话的工具调用轮次限制")

    def _complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        settings = load_settings().llm
        api_key = resolve_llm_api_key()
        if not api_key:
            raise ChatUnavailableError(
                "请在 conf/config.yaml 配置 llm.api_key, 或设置 DEEPSEEK_API_KEY"
            )
        endpoint = _chat_completions_endpoint(settings.base_url)
        request_payload: dict[str, Any] = {
            "model": settings.model,
            "messages": list(messages),
            "temperature": 0.2,
            "max_tokens": 1500,
            "stream": False,
        }
        if tools:
            request_payload["tools"] = list(tools)
            request_payload["tool_choice"] = "auto"
        body = json.dumps(request_payload, ensure_ascii=False).encode("utf-8")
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
            message: Any = payload["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ChatUnavailableError("模型响应缺少对话内容") from exc
        if not isinstance(message, dict):
            raise ChatUnavailableError("模型响应缺少对话内容")
        return message

    @staticmethod
    def _message_content(message: dict[str, Any]) -> str:
        content = message.get("content")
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
