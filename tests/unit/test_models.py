import pytest
from pydantic import ValidationError

from sreseed.domain import (
    AgentPackage,
    ClaimStatus,
    Evidence,
    EvidenceKind,
    InvestigationAction,
    KnowledgeClaim,
    OperationsSkill,
    OperationsSOPStep,
    ResourceRef,
    ToolGrant,
    ToolMode,
)

FINGERPRINT = "a" * 64


def test_verified_claim_requires_evidence() -> None:
    with pytest.raises(ValidationError, match="verified claims require"):
        KnowledgeClaim(
            system_id="shop",
            statement="checkout depends on payment",
            status=ClaimStatus.VERIFIED,
            confidence=1.0,
            applies_to_fingerprint=FINGERPRINT,
        )


def test_injected_evidence_requires_experiment_id() -> None:
    with pytest.raises(ValidationError, match="experiment_id"):
        Evidence(
            kind=EvidenceKind.EXPERIMENT,
            source="fixture",
            summary="latency increased",
            injected=True,
        )


def test_observe_only_package_rejects_write_tools() -> None:
    with pytest.raises(ValidationError, match="observe-only"):
        AgentPackage(
            system_id="shop",
            domain="checkout",
            version="0.1.0",
            profile_fingerprint=FINGERPRINT,
            service_ids=["demo/checkout"],
            tools=[
                ToolGrant(
                    name="kubernetes.patch",
                    mode=ToolMode.WRITE,
                    namespace_scope=["demo"],
                )
            ],
            prompt_template="Investigate safely.",
        )


def test_automation_claim_requires_high_confidence() -> None:
    evidence = Evidence(
        kind=EvidenceKind.KUBERNETES,
        source="manifest.yaml",
        summary="PDB requires one available pod",
    )
    with pytest.raises(ValidationError, match="confidence"):
        KnowledgeClaim(
            system_id="shop",
            statement="Keep one checkout pod available.",
            status=ClaimStatus.VERIFIED,
            confidence=0.8,
            evidence=[evidence],
            applies_to_fingerprint=FINGERPRINT,
            allows_automation=True,
        )


def test_package_requires_one_operations_skill_per_scoped_service() -> None:
    skill = OperationsSkill(
        service_id="demo/payment",
        name="payment operations",
        profile_fingerprint=FINGERPRINT,
        purpose="Investigate payment failures.",
        sop=[
            OperationsSOPStep(
                step_id="workload-health",
                action=InvestigationAction.INSPECT_WORKLOADS,
                instruction="Inspect the payment workload.",
                required_evidence=["replica state"],
            )
        ],
        completion_criteria=["Cite collected evidence."],
        escalation_conditions=["Required evidence is unavailable."],
        safety_constraints=["Observe only."],
    )
    with pytest.raises(ValidationError, match="exactly one SOP"):
        AgentPackage(
            system_id="shop",
            domain="checkout",
            version="0.1.0",
            profile_fingerprint=FINGERPRINT,
            service_ids=["demo/checkout"],
            prompt_template="Investigate safely.",
            operations_skills=[skill],
        )


def test_resource_identity_is_stable() -> None:
    resource = ResourceRef(
        api_version="apps/v1",
        kind="Deployment",
        name="checkout",
        namespace="demo",
    )
    assert resource.identity == "demo/deployment/checkout"
