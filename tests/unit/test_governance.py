from pathlib import Path

import pytest

from sreseed.discovery import ManifestProfileBuilder
from sreseed.domain import (
    ActorContext,
    AuthorityPlane,
    EnvironmentKind,
    EvaluationReport,
    PackageStage,
    Verdict,
)
from sreseed.knowledge import derive_baseline_claims
from sreseed.packages import AgentPackageBuilder
from sreseed.storage import AuthorizationError, SQLiteRegistry


def _actors() -> tuple[ActorContext, ActorContext, ActorContext]:
    return (
        ActorContext(actor_id="builder", plane=AuthorityPlane.LEGISLATIVE),
        ActorContext(actor_id="judge", plane=AuthorityPlane.JUDICIAL),
        ActorContext(actor_id="operator", plane=AuthorityPlane.HUMAN),
    )


def test_governance_planes_cannot_take_each_others_actions(
    tmp_path: Path,
    demo_manifest: Path,
) -> None:
    registry = SQLiteRegistry(tmp_path / "state.db")
    legislative, judicial, _ = _actors()
    profile = ManifestProfileBuilder().build(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[demo_manifest],
    )

    with pytest.raises(AuthorizationError):
        registry.save_profile(judicial, profile)

    registry.save_profile(legislative, profile)
    assert registry.get_latest_profile("demo-shop") == profile


def test_passing_evaluation_requires_human_for_production(
    tmp_path: Path,
    demo_manifest: Path,
) -> None:
    registry = SQLiteRegistry(tmp_path / "state.db")
    legislative, judicial, human = _actors()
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
    registry.save_candidate(legislative, package)
    report = EvaluationReport(
        package_id=package.package_id,
        verdict=Verdict.PASS,
        evaluator_version="test/1",
    )
    registry.save_evaluation(judicial, report)

    registry.promote(
        judicial,
        package_id=package.package_id,
        report_id=report.report_id,
        to_stage=PackageStage.SHADOW,
    )
    with pytest.raises(AuthorizationError):
        registry.promote(
            judicial,
            package_id=package.package_id,
            report_id=report.report_id,
            to_stage=PackageStage.PRODUCTION,
            approved_by="operator",
        )

    registry.promote(
        human,
        package_id=package.package_id,
        report_id=report.report_id,
        to_stage=PackageStage.PRODUCTION,
        approved_by="operator",
    )

    promoted = registry.get_package(package.package_id)
    assert promoted is not None
    assert promoted.stage is PackageStage.PRODUCTION
    assert len(registry.list_audit_events()) == 4
