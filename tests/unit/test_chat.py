from __future__ import annotations

import json
from typing import Any
from urllib.request import Request

import pytest

from sreseed.console.chat import DeepSeekChatResponder


class _Response:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def read(self) -> bytes:
        return json.dumps(self.payload).encode()


def test_deepseek_chat_responder_executes_tool_call_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "prometheus_query",
                                    "arguments": '{"metric":"availability"}',
                                },
                            }
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "checkout 当前可用副本比例为 1。",
                    }
                }
            ]
        },
    ]
    requests: list[dict[str, Any]] = []

    def fake_urlopen(request: Request, *, timeout: int) -> _Response:
        assert timeout == 60
        requests.append(json.loads(bytes(request.data or b"{}").decode()))
        return _Response(responses.pop(0))

    monkeypatch.setattr("sreseed.console.chat.resolve_llm_api_key", lambda: "test-key")
    monkeypatch.setattr("sreseed.console.chat.urlopen", fake_urlopen)
    calls: list[tuple[str, dict[str, Any]]] = []
    streamed_events: list[Any] = []

    def execute_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        calls.append((name, arguments))
        return {
            "summary": "Prometheus returned one series.",
            "data": {"value": 1},
        }

    result = DeepSeekChatResponder().respond_with_tools(
        system_prompt="Use tools for current facts.",
        messages=[{"role": "user", "content": "checkout 是否可用?"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "prometheus_query",
                    "description": "query metrics",
                    "parameters": {"type": "object"},
                },
            }
        ],
        execute_tool=execute_tool,
        trace_sink=streamed_events.append,
    )

    assert result.content == "checkout 当前可用副本比例为 1。"
    assert calls == [("prometheus_query", {"metric": "availability"})]
    assert [event.kind.value for event in result.trace] == [
        "analysis",
        "tool",
        "analysis",
    ]
    assert result.trace[1].tool_id == "prometheus_query"
    assert result.trace[1].arguments == {"metric": "availability"}
    assert result.trace[1].summary == "Prometheus returned one series."
    assert [event.status.value for event in streamed_events] == [
        "running",
        "completed",
        "running",
        "succeeded",
        "running",
        "completed",
    ]
    assert requests[0]["tool_choice"] == "auto"
    assert requests[0]["tools"][0]["function"]["name"] == "prometheus_query"
    assert requests[1]["messages"][-1]["role"] == "tool"
    assert requests[1]["messages"][-1]["tool_call_id"] == "call_1"
    assert json.loads(requests[1]["messages"][-1]["content"])["ok"] is True


def test_deepseek_chat_responder_accepts_five_bounded_parallel_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"call_{index}",
                                "type": "function",
                                "function": {
                                    "name": "prometheus_query",
                                    "arguments": json.dumps({"metric": f"metric_{index}"}),
                                },
                            }
                            for index in range(5)
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "已完成五项有界查询。",
                    }
                }
            ]
        },
    ]

    def fake_urlopen(request: Request, *, timeout: int) -> _Response:
        del request
        assert timeout == 60
        return _Response(responses.pop(0))

    monkeypatch.setattr("sreseed.console.chat.resolve_llm_api_key", lambda: "test-key")
    monkeypatch.setattr("sreseed.console.chat.urlopen", fake_urlopen)
    calls: list[str] = []

    result = DeepSeekChatResponder().respond_with_tools(
        system_prompt="Use bounded tools.",
        messages=[{"role": "user", "content": "检查全部负载指标"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "prometheus_query",
                    "description": "query metrics",
                    "parameters": {"type": "object"},
                },
            }
        ],
        execute_tool=lambda name, arguments: (
            calls.append(str(arguments["metric"])) or {"summary": name, "data": {}}
        ),
    )

    assert result.content == "已完成五项有界查询。"
    assert calls == [f"metric_{index}" for index in range(5)]
    assert len([event for event in result.trace if event.kind.value == "tool"]) == 5


def test_deepseek_chat_responder_supports_ten_tool_rounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"call_{index}",
                                "type": "function",
                                "function": {
                                    "name": "kubernetes_inspect_workloads",
                                    "arguments": "{}",
                                },
                            }
                        ],
                    }
                }
            ]
        }
        for index in range(10)
    ]
    responses.append(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "十轮调查完成。",
                    }
                }
            ]
        }
    )

    def fake_urlopen(request: Request, *, timeout: int) -> _Response:
        del request
        assert timeout == 60
        return _Response(responses.pop(0))

    monkeypatch.setattr("sreseed.console.chat.resolve_llm_api_key", lambda: "test-key")
    monkeypatch.setattr("sreseed.console.chat.urlopen", fake_urlopen)
    call_count = 0

    def execute_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_count
        del arguments
        call_count += 1
        return {"summary": f"{name} completed", "data": {}}

    result = DeepSeekChatResponder().respond_with_tools(
        system_prompt="Follow the bounded SOP.",
        messages=[{"role": "user", "content": "完成完整调查"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "kubernetes_inspect_workloads",
                    "description": "inspect workloads",
                    "parameters": {"type": "object"},
                },
            }
        ],
        execute_tool=execute_tool,
    )

    assert result.content == "十轮调查完成。"
    assert call_count == 10
    assert max(event.round for event in result.trace) == 11
