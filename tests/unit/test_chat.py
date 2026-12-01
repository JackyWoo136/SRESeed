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
    )

    assert result == "checkout 当前可用副本比例为 1。"
    assert calls == [("prometheus_query", {"metric": "availability"})]
    assert requests[0]["tool_choice"] == "auto"
    assert requests[0]["tools"][0]["function"]["name"] == "prometheus_query"
    assert requests[1]["messages"][-1]["role"] == "tool"
    assert requests[1]["messages"][-1]["tool_call_id"] == "call_1"
    assert json.loads(requests[1]["messages"][-1]["content"])["ok"] is True
