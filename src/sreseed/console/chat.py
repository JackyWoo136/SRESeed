"""Text-only model transport for console conversations."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from sreseed.console.models import (
    ChatTraceEvent,
    ChatTraceKind,
    ChatTraceStatus,
)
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
TraceSink = Callable[[ChatTraceEvent], None]

_MAX_TOOL_ROUNDS = 10
_MAX_TOOL_CALLS_PER_ROUND = 8
_MAX_TOOL_CALLS_TOTAL = 48


@dataclass(frozen=True)
class ToolChatResponse:
    """Final answer plus a safe, user-visible execution trace."""

    content: str
    trace: tuple[ChatTraceEvent, ...]


def _elapsed_ms(started: float) -> int:
    return min(int((perf_counter() - started) * 1_000), 3_600_000)


def _bounded_text(value: Any, *, fallback: str) -> str:
    text = str(value).strip() if value is not None else ""
    return (text or fallback)[:2_000]


def _bounded_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    serialized = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    if len(serialized) <= 4_000:
        return arguments
    return {
        "_truncated": True,
        "_preview": serialized[:4_000],
    }


def _emit_trace(trace_sink: TraceSink | None, event: ChatTraceEvent) -> None:
    if trace_sink is None:
        return
    try:
        trace_sink(event)
    except Exception:
        return


class ToolAwareChatResponder(Protocol):
    """Generate a response while resolving bounded model tool calls."""

    def respond_with_tools(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        execute_tool: ToolExecutor,
        trace_sink: TraceSink | None = None,
    ) -> ToolChatResponse:
        """Return the final assistant response after tool-call rounds."""


class DeepSeekChatResponder:
    """Call the configured OpenAI-compatible DeepSeek chat endpoint."""

    def respond(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
    ) -> str:
        message, _, _ = self._complete([{"role": "system", "content": system_prompt}, *messages])
        return self._message_content(message)

    def respond_json(self, *, system_prompt: str, content: str) -> tuple[str, str, str | None]:
        """Return JSON-mode output together with model and provider completion ID."""
        message, model, completion_id = self._complete(
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": content}],
            json_response=True,
        )
        return self._message_content(message), model, completion_id

    def respond_with_tools(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        execute_tool: ToolExecutor,
        trace_sink: TraceSink | None = None,
    ) -> ToolChatResponse:
        conversation = [
            {"role": "system", "content": system_prompt},
            *(dict(message) for message in messages),
        ]
        total_tool_calls = 0
        trace: list[ChatTraceEvent] = []
        for round_index in range(1, _MAX_TOOL_ROUNDS + 2):
            analysis_call_id = f"model-analysis-{round_index}"
            _emit_trace(
                trace_sink,
                ChatTraceEvent(
                    kind=ChatTraceKind.ANALYSIS,
                    round=round_index,
                    title=f"第 {round_index} 轮分析中",
                    summary="模型正在结合当前对话与已返回证据决定下一步。",
                    status=ChatTraceStatus.RUNNING,
                    call_id=analysis_call_id,
                ),
            )
            model_started = perf_counter()
            message, _, _ = self._complete(conversation, tools=tools)
            model_duration_ms = _elapsed_ms(model_started)
            tool_calls = message.get("tool_calls")
            if not tool_calls:
                final_analysis = ChatTraceEvent(
                    kind=ChatTraceKind.ANALYSIS,
                    round=round_index,
                    title=f"第 {round_index} 轮分析完成",
                    summary=(
                        "模型已综合工具返回的证据并生成最终回答。"
                        if total_tool_calls
                        else "模型基于当前对话上下文直接生成回答, 未调用工具。"
                    ),
                    status=ChatTraceStatus.COMPLETED,
                    duration_ms=model_duration_ms,
                    call_id=analysis_call_id,
                )
                trace.append(final_analysis)
                _emit_trace(trace_sink, final_analysis)
                return ToolChatResponse(
                    content=self._message_content(message),
                    trace=tuple(trace),
                )
            if not isinstance(tool_calls, list):
                raise ChatUnavailableError("模型工具调用格式无效")
            if round_index > _MAX_TOOL_ROUNDS:
                raise ChatUnavailableError(
                    f"模型超过了单次对话的工具调用轮次限制 ({_MAX_TOOL_ROUNDS})"
                )
            if len(tool_calls) > _MAX_TOOL_CALLS_PER_ROUND:
                raise ChatUnavailableError(
                    f"模型单轮请求了过多工具 ({len(tool_calls)} > {_MAX_TOOL_CALLS_PER_ROUND})"
                )
            total_tool_calls += len(tool_calls)
            if total_tool_calls > _MAX_TOOL_CALLS_TOTAL:
                raise ChatUnavailableError(
                    f"模型超过了单次对话的工具调用上限 ({_MAX_TOOL_CALLS_TOTAL})"
                )
            parsed_calls: list[tuple[dict[str, Any], str, str, dict[str, Any]]] = []
            for call in tool_calls:
                if not isinstance(call, dict):
                    raise ChatUnavailableError("模型工具调用格式无效")
                function = call.get("function")
                call_id = call.get("id")
                if not isinstance(function, dict) or not isinstance(call_id, str):
                    raise ChatUnavailableError("模型工具调用缺少 function 或 id")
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
                parsed_calls.append((call, call_id, name, parsed_arguments))
            tool_names = ", ".join(name for _, _, name, _ in parsed_calls)
            tool_decision = ChatTraceEvent(
                kind=ChatTraceKind.ANALYSIS,
                round=round_index,
                title=f"第 {round_index} 轮工具决策",
                summary=(f"模型根据当前证据选择调用 {len(parsed_calls)} 个工具: {tool_names}。"),
                status=ChatTraceStatus.COMPLETED,
                duration_ms=model_duration_ms,
                call_id=analysis_call_id,
            )
            trace.append(tool_decision)
            _emit_trace(trace_sink, tool_decision)
            conversation.append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": tool_calls,
                }
            )
            for _call, call_id, name, parsed_arguments in parsed_calls:
                _emit_trace(
                    trace_sink,
                    ChatTraceEvent(
                        kind=ChatTraceKind.TOOL,
                        round=round_index,
                        title=name,
                        summary="正在通过统一工具网关执行受控只读调用。",
                        status=ChatTraceStatus.RUNNING,
                        tool_id=name,
                        call_id=call_id[:200],
                        arguments=_bounded_arguments(parsed_arguments),
                    ),
                )
                result_summary: Any = None
                tool_started = perf_counter()
                try:
                    result = execute_tool(name, parsed_arguments)
                    result_summary = result.get("summary")
                    tool_payload = {"ok": True, **result}
                    trace_status = ChatTraceStatus.SUCCEEDED
                    trace_summary = _bounded_text(
                        result_summary,
                        fallback=f"{name} 调用成功。",
                    )
                except Exception as exc:
                    tool_payload = {
                        "ok": False,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    }
                    trace_status = ChatTraceStatus.FAILED
                    trace_summary = _bounded_text(
                        f"{type(exc).__name__}: {exc}",
                        fallback=f"{name} 调用失败。",
                    )
                tool_event = ChatTraceEvent(
                    kind=ChatTraceKind.TOOL,
                    round=round_index,
                    title=name,
                    summary=trace_summary,
                    status=trace_status,
                    duration_ms=_elapsed_ms(tool_started),
                    tool_id=name,
                    call_id=call_id[:200],
                    arguments=_bounded_arguments(parsed_arguments),
                )
                trace.append(tool_event)
                _emit_trace(trace_sink, tool_event)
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
        raise ChatUnavailableError(f"模型超过了单次对话的工具调用轮次限制 ({_MAX_TOOL_ROUNDS})")

    def _complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] = (),
        json_response: bool = False,
    ) -> tuple[dict[str, Any], str, str | None]:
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
        if json_response:
            request_payload["response_format"] = {"type": "json_object"}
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
        return message, str(payload.get("model") or settings.model), payload.get("id")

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
