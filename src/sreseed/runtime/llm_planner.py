"""Optional structured LLM decision policy for the bounded RCA graph."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from sreseed.domain import AgentPackage, Alert, InvestigationStep, Observation
from sreseed.settings import load_settings, resolve_llm_api_key


class LLMRuntimeUnavailableError(RuntimeError):
    """Raised when the optional model integration cannot be used."""


class LLMInvestigationPlanner:
    """Choose one enum-constrained read action at a time."""

    def __init__(
        self,
        *,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> None:
        try:
            from langchain_openai import ChatOpenAI  # type: ignore[import-not-found]
        except ImportError as exc:
            raise LLMRuntimeUnavailableError(
                "install the optional LLM integration with `uv sync --extra llm`"
            ) from exc
        resolved_key = resolve_llm_api_key(api_key)
        if not resolved_key:
            raise LLMRuntimeUnavailableError(
                "set llm.api_key in conf/config.yaml or export DEEPSEEK_API_KEY"
            )

        settings = load_settings()
        kwargs: dict[str, Any] = {
            "model": model or settings.llm.model,
            "api_key": resolved_key,
            "temperature": 0,
        }
        resolved_base_url = base_url or settings.llm.base_url
        if resolved_base_url:
            kwargs["base_url"] = resolved_base_url
        self._model = ChatOpenAI(**kwargs).with_structured_output(InvestigationStep)

    def next_step(
        self,
        *,
        package: AgentPackage,
        alert: Alert,
        observations: Sequence[Observation],
        iteration: int,
    ) -> InvestigationStep:
        allowed_namespaces = sorted(
            {namespace for grant in package.tools for namespace in grant.namespace_scope}
        )
        context = {
            "iteration": iteration,
            "alert": alert.model_dump(mode="json"),
            "services": package.service_ids,
            "namespaces": allowed_namespaces,
            "tools": [grant.name for grant in package.tools],
            "observations": [
                {
                    "id": item.observation_id,
                    "tool": item.tool,
                    "source": item.source,
                    "summary": item.summary,
                    "data": item.data,
                }
                for item in observations[-30:]
            ],
        }
        raw = self._model.invoke(
            [
                (
                    "system",
                    "You are a bounded, read-only SRE investigation planner. "
                    "Choose exactly one allowed InvestigationAction. Use only listed "
                    "namespaces and service ids. Prefer evidence that can disprove the "
                    "leading diagnosis. Finish when evidence supports a bounded conclusion "
                    "or when further allowed tools cannot resolve uncertainty.",
                ),
                (
                    "human",
                    json.dumps(context, ensure_ascii=False, sort_keys=True),
                ),
            ]
        )
        step = raw if isinstance(raw, InvestigationStep) else InvestigationStep.model_validate(raw)
        if step.namespace not in allowed_namespaces:
            raise PermissionError("model selected a namespace outside the Agent Package")
        if step.service_id and step.service_id not in package.service_ids:
            raise PermissionError("model selected a service outside the Agent Package")
        return step
