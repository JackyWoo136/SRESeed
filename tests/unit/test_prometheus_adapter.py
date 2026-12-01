from __future__ import annotations

import json
from typing import Any
from urllib.request import Request

import pytest

from sreseed.adapters import PrometheusClient


class _Response:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def read(self, limit: int) -> bytes:
        assert limit == 1_000_001
        return json.dumps(self.payload).encode()


def test_prometheus_client_uses_configured_api_and_bounds_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[str] = []
    payload = {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [
                {"metric": {"index": str(index)}, "value": [1, str(index)]} for index in range(101)
            ],
        },
    }

    def fake_urlopen(request: Request, *, timeout: float) -> _Response:
        requested.append(request.full_url)
        assert timeout == 3
        return _Response(payload)

    monkeypatch.setattr("sreseed.adapters.prometheus.urlopen", fake_urlopen)
    result = PrometheusClient(
        base_url="http://prometheus.test:9090",
        timeout_seconds=3,
    ).query('up{job="demo"}')

    assert requested == ["http://prometheus.test:9090/api/v1/query?query=up%7Bjob%3D%22demo%22%7D"]
    assert result["result_type"] == "vector"
    assert len(result["result"]) == 100
    assert result["truncated"] is True
