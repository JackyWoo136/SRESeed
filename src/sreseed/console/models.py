"""Request and view models for the local control console."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import Field

from sreseed.domain.models import StrictModel
from sreseed.settings import load_settings


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TaskKind(StrEnum):
    INSPECTION = "inspection"
    DRILL = "drill"
    CHILD_AGENT = "child_agent"
    EVALUATION = "evaluation"


class TaskStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class TaskRequest(StrictModel):
    kind: TaskKind
    namespace: str = Field(default_factory=lambda: load_settings().cluster.demo_namespace)
    context: str | None = None
    package_id: str | None = None
    system_id: str = "demo-shop"
    domain: str | None = None
    services: list[str] = Field(default_factory=list)
    deployment: str | None = None
    replicas: int | None = Field(default=None, ge=0, le=20)
    report_id: str | None = None
    expected_root_cause_service_id: str | None = None
    expected_fault_type: str | None = None
    minimum_confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class TaskRecord(StrictModel):
    task_id: str = Field(default_factory=lambda: f"task_{uuid4().hex}")
    kind: TaskKind
    status: TaskStatus
    title: str
    request: dict[str, Any]
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    created_at: datetime = Field(default_factory=_utc_now)


class AgentView(StrictModel):
    agent_id: str
    role: str
    name: str
    stage: str
    status: str
    summary: str
    services: list[str] = Field(default_factory=list)
    operations_skill_count: int = Field(default=0, ge=0)
    cluster_context: str | None = None


class ClusterView(StrictModel):
    context: str
    cluster: str
    namespace: str | None = None
    server: str | None = None
    active: bool = False


class AgentMessage(StrictModel):
    message_id: str
    agent_id: str
    sender: str = Field(pattern=r"^(agent|operator|system)$")
    kind: str
    title: str
    body: str
    status: str
    created_at: datetime
    report_id: str | None = None
    task_id: str | None = None


class Overview(StrictModel):
    agents: list[AgentView]
    package_counts: dict[str, int]
    report_count: int
    evaluation_count: int
    task_count: int


class ReportSummary(StrictModel):
    report_id: str
    kind: str
    package_id: str
    title: str
    status: str
    natural_language: str
    created_at: datetime


class PromotionRequest(StrictModel):
    package_id: str = Field(min_length=1)
    report_id: str = Field(min_length=1)
    to_stage: str = Field(pattern=r"^(shadow|production)$")
    approved_by: str | None = None
