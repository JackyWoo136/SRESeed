from pathlib import Path

import pytest

from sreseed.discovery import ManifestProfileBuilder
from sreseed.domain import EnvironmentKind, ToolMode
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
