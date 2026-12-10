"""Request and view models for the local control console."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from sreseed.console.scheduling import (
    canonical_cron_expression,
    normalize_cron_expression,
    validate_timezone_name,
)
from sreseed.domain.models import StrictModel
from sreseed.settings import load_settings


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TaskKind(StrEnum):
    INSPECTION = "inspection"
    DRILL = "drill"
    CHILD_AGENT = "child_agent"
    SERVICE_DISCOVERY = "service_discovery"
    EVALUATION = "evaluation"


class TaskStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class EvaluationScheduleMode(StrEnum):
    HOURLY = "hourly"
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    CRON = "cron"


class ScheduledTaskKind(StrEnum):
    SERVICE_DISCOVERY = "service_discovery"
    INSPECTION = "inspection"
    EVALUATION = "evaluation"


class TaskRequest(StrictModel):
    kind: TaskKind
    namespace: str = Field(default_factory=lambda: load_settings().cluster.demo_namespace)
    context: str | None = None
    scheduled: bool = False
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
    skill_ids: list[str] = Field(default_factory=list)
    tool_ids: list[str] = Field(default_factory=list)
    operations_skill_count: int = Field(default=0, ge=0)
    cluster_context: str | None = None


class EvaluationSchedule(StrictModel):
    context: str = Field(min_length=1)
    agent_id: str = Field(default="judicial", min_length=1)
    task_kind: ScheduledTaskKind = ScheduledTaskKind.EVALUATION
    namespace: str = Field(min_length=1)
    schedule_mode: EvaluationScheduleMode = EvaluationScheduleMode.DAILY
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=100)
    minute: int = Field(default=0, ge=0, le=59)
    hour: int = Field(default=9, ge=0, le=23)
    day_of_week: int = Field(default=1, ge=0, le=6)
    day_of_month: int = Field(default=1, ge=1, le=31)
    cron_expression: str = Field(default="0 9 * * *", min_length=1, max_length=100)
    enabled: bool = False
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    last_status: str | None = None
    last_error: str | None = None

    @model_validator(mode="after")
    def schedule_is_consistent(self) -> EvaluationSchedule:
        validate_timezone_name(self.timezone)
        expected = canonical_cron_expression(
            self.schedule_mode,
            minute=self.minute,
            hour=self.hour,
            day_of_week=self.day_of_week,
            day_of_month=self.day_of_month,
            custom_expression=self.cron_expression,
        )
        if normalize_cron_expression(self.cron_expression) != expected:
            raise ValueError("cron_expression does not match the selected schedule mode")
        return self


class EvaluationScheduleRequest(StrictModel):
    context: str | None = None
    agent_id: str = Field(default="judicial", min_length=1)
    namespace: str | None = None
    schedule_mode: EvaluationScheduleMode = EvaluationScheduleMode.DAILY
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=100)
    minute: int = Field(default=0, ge=0, le=59)
    hour: int = Field(default=9, ge=0, le=23)
    day_of_week: int = Field(default=1, ge=0, le=6)
    day_of_month: int = Field(default=1, ge=1, le=31)
    cron_expression: str = Field(default="0 9 * * *", min_length=1, max_length=100)
    enabled: bool

    @model_validator(mode="after")
    def schedule_is_valid(self) -> EvaluationScheduleRequest:
        validate_timezone_name(self.timezone)
        canonical_cron_expression(
            self.schedule_mode,
            minute=self.minute,
            hour=self.hour,
            day_of_week=self.day_of_week,
            day_of_month=self.day_of_month,
            custom_expression=self.cron_expression,
        )
        return self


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


class ChatRequest(StrictModel):
    context: str | None = None
    namespace: str | None = Field(default=None, min_length=1)
    conversation_id: str | None = Field(
        default=None,
        pattern=r"^conversation_[a-f0-9]+$",
    )
    content: str = Field(min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def content_is_not_blank(cls, content: str) -> str:
        stripped = content.strip()
        if not stripped:
            raise ValueError("chat content cannot be blank")
        return stripped


class ChatConversationRequest(StrictModel):
    context: str | None = None
    title: str | None = Field(default=None, max_length=80)

    @field_validator("title")
    @classmethod
    def title_is_not_blank(cls, title: str | None) -> str | None:
        if title is None:
            return None
        return title.strip() or None


class ChatConversation(StrictModel):
    conversation_id: str = Field(default_factory=lambda: f"conversation_{uuid4().hex}")
    context: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=80)
    created_at: datetime = Field(default_factory=_utc_now)
    updated_at: datetime = Field(default_factory=_utc_now)
    message_count: int = Field(default=0, ge=0)


class ChatTraceKind(StrEnum):
    ANALYSIS = "analysis"
    TOOL = "tool"


class ChatTraceStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class ChatTraceEvent(StrictModel):
    kind: ChatTraceKind
    round: int = Field(ge=1, le=100)
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=2_000)
    status: ChatTraceStatus
    duration_ms: int = Field(default=0, ge=0, le=3_600_000)
    tool_id: str | None = Field(default=None, min_length=1, max_length=200)
    call_id: str | None = Field(default=None, max_length=200)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatMessage(StrictModel):
    message_id: str = Field(default_factory=lambda: f"chat_{uuid4().hex}")
    conversation_id: str = Field(pattern=r"^conversation_[a-f0-9]+$")
    context: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    sender: str = Field(pattern=r"^(agent|operator)$")
    content: str = Field(min_length=1, max_length=20_000)
    trace: list[ChatTraceEvent] = Field(default_factory=list, max_length=200)
    created_at: datetime = Field(default_factory=_utc_now)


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
