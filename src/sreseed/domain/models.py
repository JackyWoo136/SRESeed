"""Validated data contracts for SRESeed.

The models in this module are deliberately independent from Kubernetes and LLM
SDKs. They are the trust boundary between probabilistic planning and
deterministic execution.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class StrictModel(BaseModel):
    """Base model that rejects undeclared input and validates assignments."""

    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        use_enum_values=False,
    )


class EnvironmentKind(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class ClaimStatus(StrEnum):
    VERIFIED = "verified"
    HYPOTHESIS = "hypothesis"
    UNKNOWN = "unknown"
    POLICY = "policy"
    EXPERIMENT_OBSERVATION = "experiment_observation"


class EvidenceKind(StrEnum):
    KUBERNETES = "kubernetes"
    METRIC = "metric"
    LOG = "log"
    TRACE = "trace"
    DOCUMENT = "document"
    EXPERIMENT = "experiment"
    HUMAN = "human"


class TrustLevel(StrEnum):
    OBSERVE = "observe"
    RECOMMEND = "recommend"
    REVERSIBLE = "reversible"
    PRIVILEGED = "privileged"


class PackageStage(StrEnum):
    CANDIDATE = "candidate"
    SHADOW = "shadow"
    CANARY = "canary"
    PRODUCTION = "production"
    RETIRED = "retired"


class ToolMode(StrEnum):
    READ = "read"
    WRITE = "write"


class InvestigationAction(StrEnum):
    INSPECT_WORKLOADS = "inspect_workloads"
    INSPECT_PODS = "inspect_pods"
    INSPECT_SERVICES = "inspect_services"
    INSPECT_EVENTS = "inspect_events"
    INSPECT_LOGS = "inspect_logs"
    INSPECT_METRICS = "inspect_metrics"
    FINISH = "finish"


class Verdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    REVIEW_REQUIRED = "review_required"


class ResourceRef(StrictModel):
    """Stable reference to a Kubernetes-style resource."""

    api_version: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    name: str = Field(min_length=1)
    namespace: str = Field(default="default", min_length=1)

    @property
    def identity(self) -> str:
        return f"{self.namespace}/{self.kind.lower()}/{self.name}"


class Evidence(StrictModel):
    """A source-backed observation used to support or reject a claim."""

    evidence_id: str = Field(default_factory=lambda: _new_id("ev"))
    kind: EvidenceKind
    source: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    observed_at: datetime = Field(default_factory=_utc_now)
    content_hash: str | None = None
    experiment_id: str | None = None
    injected: bool = False

    @model_validator(mode="after")
    def injected_evidence_has_experiment(self) -> Self:
        if self.injected and not self.experiment_id:
            raise ValueError("injected evidence must reference an experiment_id")
        return self


class ServiceNode(StrictModel):
    """A service or workload group in the operational topology."""

    service_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    workloads: list[ResourceRef] = Field(default_factory=list)
    labels: dict[str, str] = Field(default_factory=dict)
    owner: str | None = None


class DependencyEdge(StrictModel):
    """Directed dependency between two service nodes."""

    source_service_id: str = Field(min_length=1)
    target_service_id: str = Field(min_length=1)
    protocol: str | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def dependency_is_not_self_referential(self) -> Self:
        if self.source_service_id == self.target_service_id:
            raise ValueError("a service cannot depend on itself")
        return self


class ServiceObjective(StrictModel):
    """Minimal SLO representation used during onboarding."""

    service_id: str = Field(min_length=1)
    availability_target: float | None = Field(default=None, gt=0.0, le=100.0)
    latency_ms_target: float | None = Field(default=None, gt=0.0)
    window: str = Field(default="30d", min_length=1)
    source: str = Field(min_length=1)

    @model_validator(mode="after")
    def has_at_least_one_target(self) -> Self:
        if self.availability_target is None and self.latency_ms_target is None:
            raise ValueError("an SLO requires an availability or latency target")
        return self


class SystemProfile(StrictModel):
    """Versioned, evidence-oriented snapshot of an onboarded system."""

    schema_version: str = "1.0"
    system_id: str = Field(min_length=1)
    environment: EnvironmentKind
    generated_at: datetime = Field(default_factory=_utc_now)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    namespaces: list[str] = Field(default_factory=list)
    resources: list[ResourceRef] = Field(default_factory=list)
    services: list[ServiceNode] = Field(default_factory=list)
    dependencies: list[DependencyEdge] = Field(default_factory=list)
    objectives: list[ServiceObjective] = Field(default_factory=list)
    knowledge_gaps: list[str] = Field(default_factory=list)
    source_files: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def references_known_services(self) -> Self:
        service_ids = {service.service_id for service in self.services}
        invalid_edges = [
            edge
            for edge in self.dependencies
            if edge.source_service_id not in service_ids
            or edge.target_service_id not in service_ids
        ]
        if invalid_edges:
            raise ValueError("dependencies must reference services present in the profile")
        return self


class KnowledgeClaim(StrictModel):
    """A versioned statement whose confidence is grounded in explicit evidence."""

    claim_id: str = Field(default_factory=lambda: _new_id("claim"))
    system_id: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    status: ClaimStatus
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence] = Field(default_factory=list)
    counter_evidence: list[Evidence] = Field(default_factory=list)
    applies_to_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    created_at: datetime = Field(default_factory=_utc_now)
    valid_until: datetime | None = None
    verification_method: str | None = None
    allows_automation: bool = False

    @model_validator(mode="after")
    def enforce_evidence_and_automation_rules(self) -> Self:
        if self.status is ClaimStatus.VERIFIED and not self.evidence:
            raise ValueError("verified claims require at least one evidence item")

        if self.status is ClaimStatus.EXPERIMENT_OBSERVATION and not any(
            item.experiment_id and item.injected for item in self.evidence
        ):
            raise ValueError(
                "experiment observations require injected evidence tied to an experiment"
            )

        if self.allows_automation:
            trusted_statuses = {ClaimStatus.VERIFIED, ClaimStatus.POLICY}
            if self.status not in trusted_statuses or self.confidence < 0.9:
                raise ValueError(
                    "automation requires a verified or policy claim with confidence >= 0.9"
                )
        return self


class ActionSpec(StrictModel):
    """A structured operation submitted to a deterministic executor."""

    action: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_.-]*$")
    target: ResourceRef
    parameters: dict[str, Any] = Field(default_factory=dict)


class ExperimentSpec(StrictModel):
    """Bounded experiment proposed by a planner and checked by policy."""

    experiment_id: str = Field(default_factory=lambda: _new_id("exp"))
    system_id: str = Field(min_length=1)
    hypothesis_claim_id: str = Field(min_length=1)
    environment: EnvironmentKind
    namespace_scope: list[str] = Field(min_length=1)
    actions: list[ActionSpec] = Field(min_length=1)
    expected_observations: list[str] = Field(min_length=1)
    invariants: list[str] = Field(min_length=1)
    ttl_seconds: int = Field(gt=0, le=86_400)
    stop_conditions: list[str] = Field(min_length=1)
    cleanup_actions: list[ActionSpec] = Field(min_length=1)
    created_at: datetime = Field(default_factory=_utc_now)


class ToolGrant(StrictModel):
    """Tool capability embedded in an Agent Package."""

    name: str = Field(min_length=1)
    mode: ToolMode
    namespace_scope: list[str] = Field(default_factory=list)
    resource_kinds: list[str] = Field(default_factory=list)


class OperationsSOPStep(StrictModel):
    """One ordered, read-only step in a service-specific operations SOP."""

    step_id: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_.-]*$")
    action: InvestigationAction
    instruction: str = Field(min_length=1)
    required_evidence: list[str] = Field(min_length=1)
    stop_conditions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def step_is_observational(self) -> Self:
        if self.action is InvestigationAction.FINISH:
            raise ValueError("an SOP step must collect evidence rather than finish")
        return self


class OperationsSkill(StrictModel):
    """Versioned SOP authored for exactly one service in an Agent Package."""

    skill_id: str = Field(default_factory=lambda: _new_id("skill"))
    service_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    profile_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    purpose: str = Field(min_length=1)
    workload_refs: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    objectives: list[str] = Field(default_factory=list)
    sop: list[OperationsSOPStep] = Field(min_length=1)
    completion_criteria: list[str] = Field(min_length=1)
    escalation_conditions: list[str] = Field(min_length=1)
    safety_constraints: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def sop_step_ids_are_unique(self) -> Self:
        step_ids = [step.step_id for step in self.sop]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("operations skill SOP step ids must be unique")
        return self


class AgentPackage(StrictModel):
    """Versioned specialization consumed by the shared child-agent runtime."""

    package_id: str = Field(default_factory=lambda: _new_id("pkg"))
    system_id: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    version: str = Field(pattern=r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
    stage: PackageStage = PackageStage.CANDIDATE
    trust_level: TrustLevel = TrustLevel.OBSERVE
    profile_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    service_ids: list[str] = Field(min_length=1)
    resource_scope: list[ResourceRef] = Field(default_factory=list)
    knowledge_claim_ids: list[str] = Field(default_factory=list)
    tools: list[ToolGrant] = Field(default_factory=list)
    prompt_template: str = Field(min_length=1)
    skills: list[str] = Field(default_factory=list)
    operations_skills: list[OperationsSkill] = Field(default_factory=list)
    regression_scenarios: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def candidate_packages_start_safely(self) -> Self:
        if self.stage is PackageStage.CANDIDATE and self.trust_level not in {
            TrustLevel.OBSERVE,
            TrustLevel.RECOMMEND,
        }:
            raise ValueError("candidate packages cannot start with write-capable trust")
        if self.trust_level is TrustLevel.OBSERVE:
            write_tools = [tool.name for tool in self.tools if tool.mode is ToolMode.WRITE]
            if write_tools:
                raise ValueError("observe-only packages cannot contain write tools")
        if self.operations_skills:
            skill_services = [skill.service_id for skill in self.operations_skills]
            if len(skill_services) != len(set(skill_services)):
                raise ValueError(
                    "an Agent Package cannot contain duplicate service operations skills"
                )
            if set(skill_services) != set(self.service_ids):
                raise ValueError(
                    "operations skills must contain exactly one SOP for every package service"
                )
            stale_skills = [
                skill.skill_id
                for skill in self.operations_skills
                if skill.profile_fingerprint != self.profile_fingerprint
            ]
            if stale_skills:
                raise ValueError("operations skills must use the package profile fingerprint")
        return self


class EvidenceReview(StrictModel):
    assessment: Literal["supported", "needs_review"]
    explanation: str = Field(min_length=1, max_length=4000, pattern=r"\S")


class ModelReview(EvidenceReview):
    model: str
    completion_id: str | None = None
    duration_ms: int = Field(ge=0)


class EvaluationReport(StrictModel):
    """Independent evaluation result used by promotion policy."""

    report_id: str = Field(default_factory=lambda: _new_id("report"))
    package_id: str = Field(min_length=1)
    verdict: Verdict
    hard_failures: list[str] = Field(default_factory=list)
    review_reasons: list[str] = Field(default_factory=list)
    metrics: dict[str, float] = Field(default_factory=dict)
    scenario_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=_utc_now)
    evaluator_version: str = Field(min_length=1)
    model_review: ModelReview | None = None

    @model_validator(mode="after")
    def verdict_matches_reasons(self) -> Self:
        if self.verdict is Verdict.PASS and (self.hard_failures or self.review_reasons):
            raise ValueError("a passing report cannot contain failures or review reasons")
        if self.verdict is Verdict.FAIL and not self.hard_failures:
            raise ValueError("a failing report requires at least one failure")
        if self.verdict is Verdict.REVIEW_REQUIRED and not self.review_reasons:
            raise ValueError("review_required needs at least one review reason")
        return self
