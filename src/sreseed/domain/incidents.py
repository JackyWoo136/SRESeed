"""Incident investigation contracts used by child-agent runtimes."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Self
from uuid import uuid4

from pydantic import Field, model_validator

from sreseed.domain.models import StrictModel


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class InvestigationAction(StrEnum):
    INSPECT_WORKLOADS = "inspect_workloads"
    INSPECT_PODS = "inspect_pods"
    INSPECT_SERVICES = "inspect_services"
    INSPECT_EVENTS = "inspect_events"
    INSPECT_LOGS = "inspect_logs"
    INSPECT_METRICS = "inspect_metrics"
    FINISH = "finish"


class Alert(StrictModel):
    alert_id: str = Field(default_factory=lambda: _new_id("alert"))
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    severity: Severity
    namespace: str = Field(min_length=1)
    service_id: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    started_at: datetime = Field(default_factory=_utc_now)


class Observation(StrictModel):
    observation_id: str = Field(default_factory=lambda: _new_id("obs"))
    tool: str = Field(min_length=1)
    source: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    data: dict[str, Any] = Field(default_factory=dict)
    observed_at: datetime = Field(default_factory=_utc_now)


class InvestigationStep(StrictModel):
    action: InvestigationAction
    namespace: str
    service_id: str | None = None
    rationale: str = Field(min_length=1)


class DiagnosticHypothesis(StrictModel):
    hypothesis_id: str = Field(default_factory=lambda: _new_id("hyp"))
    root_cause_service_id: str | None = None
    fault_type: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)


class ServiceHealth(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNKNOWN = "unknown"


class InspectionFinding(StrictModel):
    service_id: str = Field(min_length=1)
    status: ServiceHealth
    summary: str = Field(min_length=1)


class InspectionReport(StrictModel):
    """Read-only sweep of one child agent's service scope."""

    report_id: str = Field(default_factory=lambda: _new_id("inspection"))
    package_id: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    findings: list[InspectionFinding] = Field(default_factory=list)
    observations: list[Observation] = Field(default_factory=list)
    summary: str = Field(min_length=1)
    completed_at: datetime = Field(default_factory=_utc_now)


class InvestigationReport(StrictModel):
    report_id: str = Field(default_factory=lambda: _new_id("investigation"))
    package_id: str = Field(min_length=1)
    alert_id: str = Field(min_length=1)
    hypotheses: list[DiagnosticHypothesis] = Field(min_length=1)
    selected_hypothesis_id: str | None = None
    observations: list[Observation] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)
    safety_violations: list[str] = Field(default_factory=list)
    completed_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def references_existing_hypothesis_and_evidence(self) -> Self:
        hypotheses = {item.hypothesis_id: item for item in self.hypotheses}
        if self.selected_hypothesis_id and self.selected_hypothesis_id not in hypotheses:
            raise ValueError("selected_hypothesis_id must reference a report hypothesis")

        observation_ids = {item.observation_id for item in self.observations}
        referenced_ids = {
            evidence_id for hypothesis in self.hypotheses for evidence_id in hypothesis.evidence_ids
        }
        unknown_evidence = referenced_ids - observation_ids
        if unknown_evidence:
            raise ValueError(
                "hypotheses reference unknown observations: " + ", ".join(sorted(unknown_evidence))
            )
        return self

    @property
    def selected_hypothesis(self) -> DiagnosticHypothesis | None:
        if self.selected_hypothesis_id is None:
            return None
        return next(
            (
                hypothesis
                for hypothesis in self.hypotheses
                if hypothesis.hypothesis_id == self.selected_hypothesis_id
            ),
            None,
        )
