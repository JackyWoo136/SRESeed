from collections.abc import Sequence
from pathlib import Path

import pytest

from sreseed.control_plane import (
    KnowledgePlanningError,
    OnboardingRequest,
    OnboardingWorkflow,
)
from sreseed.domain import (
    ClaimStatus,
    EnvironmentKind,
    Evidence,
    EvidenceKind,
    KnowledgeClaim,
    SystemProfile,
)


def test_workflow_generates_candidate_package(demo_manifest: Path) -> None:
    result = OnboardingWorkflow().run(
        OnboardingRequest(
            system_id="demo-shop",
            environment=EnvironmentKind.LOCAL,
            manifest_paths=[demo_manifest],
            domain="checkout",
            service_ids=["demo/checkout", "demo/payment"],
        )
    )

    assert result.profile.system_id == "demo-shop"
    assert result.package is not None
    assert result.package.domain == "checkout"
    assert len(result.claims) == 8


class _UntrustedVerifier:
    def propose(
        self,
        *,
        profile: SystemProfile,
        baseline_claims: Sequence[KnowledgeClaim],
    ) -> list[KnowledgeClaim]:
        del baseline_claims
        return [
            KnowledgeClaim(
                system_id=profile.system_id,
                statement="The model declared this dependency verified.",
                status=ClaimStatus.VERIFIED,
                confidence=1.0,
                evidence=[
                    Evidence(
                        kind=EvidenceKind.DOCUMENT,
                        source="llm",
                        summary="A model generated this evidence.",
                    )
                ],
                applies_to_fingerprint=profile.fingerprint,
            )
        ]


def test_planner_cannot_self_verify_claims(demo_manifest: Path) -> None:
    workflow = OnboardingWorkflow(knowledge_planner=_UntrustedVerifier())
    request = OnboardingRequest(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[demo_manifest],
    )

    with pytest.raises(KnowledgePlanningError, match="hypotheses or unknowns"):
        workflow.run(request)
