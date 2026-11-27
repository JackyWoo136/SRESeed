from pathlib import Path

import pytest

from sreseed.discovery import ManifestProfileBuilder
from sreseed.domain import EnvironmentKind, InvestigationAction, ToolMode
from sreseed.knowledge import derive_baseline_claims
from sreseed.packages import AgentPackageBuilder, PackageBuildError


def test_package_is_scoped_and_read_only(demo_manifest: Path) -> None:
    profile = ManifestProfileBuilder().build(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[demo_manifest],
    )
    claims = derive_baseline_claims(profile)

    package = AgentPackageBuilder().build(
        profile=profile,
        claims=claims,
        domain="checkout",
        service_ids=["demo/checkout", "demo/payment"],
    )

    assert package.service_ids == ["demo/checkout", "demo/payment"]
    assert all(tool.mode is ToolMode.READ for tool in package.tools)
    assert {resource.name for resource in package.resource_scope} == {
        "checkout",
        "payment",
    }
    assert all(resource.namespace == "demo" for resource in package.resource_scope)
    assert "not allowed to write" in package.prompt_template
    assert package.knowledge_claim_ids
    assert {skill.service_id for skill in package.operations_skills} == {
        "demo/checkout",
        "demo/payment",
    }
    checkout_skill = next(
        skill for skill in package.operations_skills if skill.service_id == "demo/checkout"
    )
    assert checkout_skill.dependencies == ["depends_on:demo/payment"]
    assert checkout_skill.objectives == ["availability=99.9%, latency=500.0ms over 30d"]
    assert [step.action for step in checkout_skill.sop] == [
        InvestigationAction.INSPECT_WORKLOADS,
        InvestigationAction.INSPECT_SERVICES,
        InvestigationAction.INSPECT_PODS,
        InvestigationAction.INSPECT_EVENTS,
        InvestigationAction.INSPECT_METRICS,
        InvestigationAction.INSPECT_LOGS,
    ]


def test_package_rejects_unknown_service(demo_manifest: Path) -> None:
    profile = ManifestProfileBuilder().build(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[demo_manifest],
    )

    with pytest.raises(PackageBuildError, match="unknown services"):
        AgentPackageBuilder().build(
            profile=profile,
            claims=[],
            domain="missing",
            service_ids=["demo/not-found"],
        )
