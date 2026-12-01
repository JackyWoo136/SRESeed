"""LangGraph workflow for the first, offline onboarding milestone."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import Field

from sreseed.discovery import ManifestProfileBuilder
from sreseed.domain import (
    PARENT_AGENT_SKILL,
    AgentPackage,
    ClaimStatus,
    EnvironmentKind,
    KnowledgeClaim,
    SystemProfile,
)
from sreseed.domain.models import StrictModel
from sreseed.knowledge import derive_baseline_claims
from sreseed.packages import AgentPackageBuilder


class OnboardingRequest(StrictModel):
    system_id: str = Field(min_length=1)
    environment: EnvironmentKind
    manifest_paths: list[Path] = Field(min_length=1)
    domain: str | None = None
    service_ids: list[str] = Field(default_factory=list)
    package_version: str = "0.1.0"


class OnboardingResult(StrictModel):
    profile: SystemProfile
    claims: list[KnowledgeClaim]
    package: AgentPackage | None = None


class KnowledgePlanner(Protocol):
    """Extension point for an LLM-backed parent planner.

    Implementations may propose additional hypotheses, but they cannot mutate
    deterministic evidence or mark their own claims as verified.
    """

    def propose(
        self,
        *,
        profile: SystemProfile,
        baseline_claims: Sequence[KnowledgeClaim],
    ) -> list[KnowledgeClaim]: ...


class PassThroughKnowledgePlanner:
    """Deterministic baseline used before an LLM planner is introduced."""

    def propose(
        self,
        *,
        profile: SystemProfile,
        baseline_claims: Sequence[KnowledgeClaim],
    ) -> list[KnowledgeClaim]:
        del profile, baseline_claims
        return []


class KnowledgePlanningError(ValueError):
    """Raised when a probabilistic planner crosses the evidence trust boundary."""


def validate_knowledge_proposals(
    profile: SystemProfile,
    baseline: Sequence[KnowledgeClaim],
    proposals: Sequence[KnowledgeClaim],
) -> None:
    """Keep model proposals on the untrusted side of the knowledge boundary."""

    trusted_statuses = {
        ClaimStatus.VERIFIED,
        ClaimStatus.POLICY,
        ClaimStatus.EXPERIMENT_OBSERVATION,
    }
    known_ids = {claim.claim_id for claim in baseline}
    for proposal in proposals:
        if proposal.claim_id in known_ids:
            raise KnowledgePlanningError(f"planner reused existing claim id {proposal.claim_id}")
        if proposal.system_id != profile.system_id:
            raise KnowledgePlanningError("planner proposal targets a different system")
        if proposal.applies_to_fingerprint != profile.fingerprint:
            raise KnowledgePlanningError("planner proposal uses a stale profile fingerprint")
        if proposal.status in trusted_statuses:
            raise KnowledgePlanningError(
                "planner proposals may only be hypotheses or unknowns; "
                "verification belongs to deterministic evidence workflows"
            )


class OnboardingState(TypedDict, total=False):
    request: OnboardingRequest
    profile: SystemProfile
    claims: list[KnowledgeClaim]
    package: AgentPackage | None


class OnboardingWorkflow:
    """Discover a system, derive claims, and optionally build a child package."""

    SKILL = PARENT_AGENT_SKILL

    def __init__(
        self,
        *,
        profile_builder: ManifestProfileBuilder | None = None,
        knowledge_planner: KnowledgePlanner | None = None,
        package_builder: AgentPackageBuilder | None = None,
    ) -> None:
        self._profile_builder = profile_builder or ManifestProfileBuilder()
        self._knowledge_planner = knowledge_planner or PassThroughKnowledgePlanner()
        self._package_builder = package_builder or AgentPackageBuilder()
        self._graph = self._compile()

    def _compile(
        self,
    ) -> CompiledStateGraph[OnboardingState, None, OnboardingState, OnboardingState]:
        graph = StateGraph(OnboardingState)
        graph.add_node("discover", self._discover)
        graph.add_node("knowledge", self._knowledge)
        graph.add_node("package", self._package)
        graph.add_edge(START, "discover")
        graph.add_edge("discover", "knowledge")
        graph.add_conditional_edges(
            "knowledge",
            self._route_after_knowledge,
            {"package": "package", "finish": END},
        )
        graph.add_edge("package", END)
        return graph.compile()

    def _discover(self, state: OnboardingState) -> OnboardingState:
        request = state["request"]
        profile = self._profile_builder.build(
            system_id=request.system_id,
            environment=request.environment,
            manifest_paths=request.manifest_paths,
        )
        return {"profile": profile}

    def _knowledge(self, state: OnboardingState) -> OnboardingState:
        profile = state["profile"]
        baseline = derive_baseline_claims(profile)
        proposals = self._knowledge_planner.propose(
            profile=profile,
            baseline_claims=baseline,
        )
        validate_knowledge_proposals(profile, baseline, proposals)
        claims = [*baseline, *proposals]
        return {"claims": claims}

    def _route_after_knowledge(self, state: OnboardingState) -> Literal["package", "finish"]:
        request = state["request"]
        if request.domain and request.service_ids:
            return "package"
        return "finish"

    def _package(self, state: OnboardingState) -> OnboardingState:
        request = state["request"]
        domain = request.domain
        if domain is None:
            return {"package": None}
        package = self._package_builder.build(
            profile=state["profile"],
            claims=state["claims"],
            domain=domain,
            service_ids=request.service_ids,
            version=request.package_version,
        )
        return {"package": package}

    def run(self, request: OnboardingRequest) -> OnboardingResult:
        raw_result = self._graph.invoke({"request": request})
        result = cast(OnboardingState, raw_result)
        return OnboardingResult(
            profile=result["profile"],
            claims=result["claims"],
            package=result.get("package"),
        )
