"""Derive conservative knowledge claims from deterministic discovery output."""

from __future__ import annotations

from sreseed.domain import (
    ClaimStatus,
    Evidence,
    EvidenceKind,
    KnowledgeClaim,
    SystemProfile,
)


def _profile_evidence(profile: SystemProfile, summary: str) -> Evidence:
    sources = ",".join(profile.source_files) or f"profile:{profile.system_id}"
    return Evidence(
        kind=EvidenceKind.KUBERNETES,
        source=sources,
        summary=summary,
        content_hash=profile.fingerprint,
    )


def derive_baseline_claims(profile: SystemProfile) -> list[KnowledgeClaim]:
    """Convert manifest-backed facts and explicit gaps into versioned claims."""

    claims: list[KnowledgeClaim] = []

    for service in profile.services:
        if service.owner:
            summary = f"Service {service.service_id} declares owner {service.owner}."
            claims.append(
                KnowledgeClaim(
                    system_id=profile.system_id,
                    statement=summary,
                    status=ClaimStatus.VERIFIED,
                    confidence=1.0,
                    evidence=[_profile_evidence(profile, summary)],
                    applies_to_fingerprint=profile.fingerprint,
                    verification_method="manifest_discovery",
                )
            )

    for edge in profile.dependencies:
        summary = (
            f"Service {edge.source_service_id} declares a dependency on {edge.target_service_id}."
        )
        claims.append(
            KnowledgeClaim(
                system_id=profile.system_id,
                statement=summary,
                status=ClaimStatus.VERIFIED,
                confidence=edge.confidence,
                evidence=[_profile_evidence(profile, summary)],
                applies_to_fingerprint=profile.fingerprint,
                verification_method="manifest_annotation",
            )
        )

    for objective in profile.objectives:
        targets: list[str] = []
        if objective.availability_target is not None:
            targets.append(f"availability={objective.availability_target}%")
        if objective.latency_ms_target is not None:
            targets.append(f"latency={objective.latency_ms_target}ms")
        summary = f"Service {objective.service_id} declares SLO " + ", ".join(targets) + "."
        claims.append(
            KnowledgeClaim(
                system_id=profile.system_id,
                statement=summary,
                status=ClaimStatus.VERIFIED,
                confidence=1.0,
                evidence=[_profile_evidence(profile, summary)],
                applies_to_fingerprint=profile.fingerprint,
                verification_method="manifest_annotation",
            )
        )

    for gap in profile.knowledge_gaps:
        claims.append(
            KnowledgeClaim(
                system_id=profile.system_id,
                statement=gap,
                status=ClaimStatus.UNKNOWN,
                confidence=0.0,
                applies_to_fingerprint=profile.fingerprint,
                verification_method="discovery_gap",
            )
        )

    return sorted(claims, key=lambda claim: (claim.status.value, claim.statement))
