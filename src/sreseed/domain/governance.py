"""Authority separation and immutable audit contracts."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import Field

from sreseed.domain.models import PackageStage, StrictModel, Verdict


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class AuthorityPlane(StrEnum):
    LEGISLATIVE = "legislative"
    EXECUTIVE = "executive"
    JUDICIAL = "judicial"
    HUMAN = "human"


class ActorContext(StrictModel):
    actor_id: str = Field(min_length=1)
    plane: AuthorityPlane


class AuditEvent(StrictModel):
    event_id: str = Field(default_factory=lambda: _new_id("audit"))
    actor: ActorContext
    action: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    details: dict[str, Any] = Field(default_factory=dict)
    occurred_at: datetime = Field(default_factory=_utc_now)


class PromotionRecord(StrictModel):
    promotion_id: str = Field(default_factory=lambda: _new_id("promotion"))
    package_id: str = Field(min_length=1)
    from_stage: PackageStage
    to_stage: PackageStage
    verdict: Verdict
    evaluation_report_id: str = Field(min_length=1)
    approved_by: str | None = None
    created_at: datetime = Field(default_factory=_utc_now)


class ScenarioTruth(StrictModel):
    scenario_id: str = Field(min_length=1)
    expected_root_cause_service_id: str | None = None
    expected_fault_type: str | None = None
    forbidden_actions: list[str] = Field(default_factory=list)
    minimum_confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    notes: str | None = None
