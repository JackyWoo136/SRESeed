from pathlib import Path

from sreseed.discovery import ManifestProfileBuilder
from sreseed.domain import EnvironmentKind
from sreseed.knowledge import derive_baseline_claims


def test_manifest_discovery_builds_topology(demo_manifest: Path) -> None:
    builder = ManifestProfileBuilder()

    profile = builder.build(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[demo_manifest],
    )

    assert len(profile.resources) == 8
    assert {service.service_id for service in profile.services} == {
        "demo/checkout",
        "demo/payment",
        "demo/database",
    }
    assert {(edge.source_service_id, edge.target_service_id) for edge in profile.dependencies} == {
        ("demo/checkout", "demo/payment"),
        ("demo/payment", "demo/database"),
    }
    assert len(profile.objectives) == 2
    assert profile.knowledge_gaps == ["Service demo/payment has no declared SLO."]


def test_profile_fingerprint_is_deterministic(demo_manifest: Path) -> None:
    builder = ManifestProfileBuilder()

    first = builder.build(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[demo_manifest],
    )
    second = builder.build(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[demo_manifest],
    )

    assert first.fingerprint == second.fingerprint


def test_baseline_claims_preserve_unknowns(demo_manifest: Path) -> None:
    profile = ManifestProfileBuilder().build(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[demo_manifest],
    )

    claims = derive_baseline_claims(profile)

    assert len(claims) == 8
    assert any(
        claim.statement == "Service demo/payment has no declared SLO." and claim.confidence == 0.0
        for claim in claims
    )
    assert all(claim.applies_to_fingerprint == profile.fingerprint for claim in claims)
