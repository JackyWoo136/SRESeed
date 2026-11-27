"""Optional LLM planner that can propose hypotheses but cannot verify them."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from pydantic import Field

from sreseed.domain import ClaimStatus, KnowledgeClaim, SystemProfile
from sreseed.domain.models import StrictModel
from sreseed.settings import load_settings, resolve_llm_api_key


class LLMPlannerUnavailableError(RuntimeError):
    """Raised when optional LLM dependencies or credentials are unavailable."""


class HypothesisProposal(StrictModel):
    statement: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=0.8)
    evidence_needed: list[str] = Field(min_length=1)
    experiment_hint: str | None = None


class HypothesisBatch(StrictModel):
    hypotheses: list[HypothesisProposal] = Field(default_factory=list, max_length=10)


class LLMKnowledgePlanner:
    """Structured hypothesis generator for the legislative plane."""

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
            raise LLMPlannerUnavailableError(
                "install the optional LLM integration with `uv sync --extra llm`"
            ) from exc

        resolved_key = resolve_llm_api_key(api_key)
        if not resolved_key:
            raise LLMPlannerUnavailableError(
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
        self._model = ChatOpenAI(**kwargs).with_structured_output(HypothesisBatch)

    def propose(
        self,
        *,
        profile: SystemProfile,
        baseline_claims: Sequence[KnowledgeClaim],
    ) -> list[KnowledgeClaim]:
        profile_summary = {
            "system_id": profile.system_id,
            "fingerprint": profile.fingerprint,
            "services": [
                {
                    "id": service.service_id,
                    "owner": service.owner,
                    "workloads": [item.identity for item in service.workloads],
                }
                for service in profile.services
            ],
            "dependencies": [
                {
                    "source": edge.source_service_id,
                    "target": edge.target_service_id,
                    "confidence": edge.confidence,
                }
                for edge in profile.dependencies
            ],
            "knowledge_gaps": profile.knowledge_gaps,
            "existing_claims": [
                {"statement": claim.statement, "status": claim.status.value}
                for claim in baseline_claims
            ],
        }
        messages = [
            (
                "system",
                "You are the legislative planning component of SRESeed. "
                "Propose falsifiable operational hypotheses for unresolved knowledge gaps. "
                "Never claim that a hypothesis is verified. Never request secrets, arbitrary "
                "shell access, production fault injection, or broader scope. Each proposal "
                "must state concrete evidence needed for verification.",
            ),
            (
                "human",
                "Create at most ten non-duplicative hypotheses from this profile:\n"
                + json.dumps(profile_summary, ensure_ascii=False, sort_keys=True),
            ),
        ]
        raw = self._model.invoke(messages)
        batch = raw if isinstance(raw, HypothesisBatch) else HypothesisBatch.model_validate(raw)
        return [
            KnowledgeClaim(
                system_id=profile.system_id,
                statement=proposal.statement,
                status=ClaimStatus.HYPOTHESIS,
                confidence=proposal.confidence,
                applies_to_fingerprint=profile.fingerprint,
                verification_method=(
                    "llm_proposal; evidence_needed="
                    + " | ".join(proposal.evidence_needed)
                    + (
                        f"; experiment_hint={proposal.experiment_hint}"
                        if proposal.experiment_hint
                        else ""
                    )
                ),
            )
            for proposal in batch.hypotheses
        ]
