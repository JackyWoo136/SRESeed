"""Bounded Prometheus HTTP API client used by the governed tool gateway."""

from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from sreseed.settings import load_settings

_MAX_RESPONSE_BYTES = 1_000_000
_MAX_SERIES = 100


class PrometheusAdapterError(RuntimeError):
    """Raised when a bounded Prometheus query cannot be completed."""


class PrometheusClient:
    """Query one configured Prometheus endpoint without accepting arbitrary hosts."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout_seconds: float = 10,
    ) -> None:
        settings = load_settings().monitoring
        self.base_url = (base_url or f"http://127.0.0.1:{settings.prometheus_local_port}").rstrip(
            "/"
        )
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise PrometheusAdapterError("Prometheus base URL must use HTTP or HTTPS")
        self.timeout_seconds = timeout_seconds

    def query(self, expression: str) -> dict[str, Any]:
        query = expression.strip()
        if not query or len(query) > 2_000 or "\x00" in query:
            raise PrometheusAdapterError("Prometheus query is empty or too large")
        endpoint = f"{self.base_url}/api/v1/query?{urlencode({'query': query})}"
        request = Request(
            endpoint,
            headers={"Accept": "application/json", "User-Agent": "SRESeed-Tools/0.1"},
            method="GET",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raise PrometheusAdapterError(f"Prometheus request failed (HTTP {exc.code})") from exc
        except (URLError, TimeoutError) as exc:
            raise PrometheusAdapterError("Prometheus service is unavailable") from exc
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise PrometheusAdapterError("Prometheus response exceeds the size limit")
        try:
            payload: Any = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PrometheusAdapterError("Prometheus returned invalid JSON") from exc
        if not isinstance(payload, dict) or payload.get("status") != "success":
            error = (
                payload.get("error", "query failed")
                if isinstance(payload, dict)
                else "query failed"
            )
            raise PrometheusAdapterError(f"Prometheus rejected the query: {error}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise PrometheusAdapterError("Prometheus response does not contain data")
        result = data.get("result", [])
        if not isinstance(result, list):
            raise PrometheusAdapterError("Prometheus result has an invalid shape")
        return {
            "query": query,
            "result_type": str(data.get("resultType", "unknown")),
            "result": result[:_MAX_SERIES],
            "truncated": len(result) > _MAX_SERIES,
            "warnings": list(payload.get("warnings") or []),
        }
