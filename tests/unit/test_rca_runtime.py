from collections.abc import Sequence

import pytest

from sreseed.domain import (
    AgentPackage,
    Alert,
    InvestigationAction,
    InvestigationStep,
    Observation,
    OperationsSkill,
    OperationsSOPStep,
    ResourceRef,
    Severity,
    ToolGrant,
    ToolMode,
)
from sreseed.runtime import RCAAgent

FINGERPRINT = "a" * 64


class FakeObservationTools:
    def inspect_workloads(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        name = (service_id or "unknown").split("/")[-1]
        desired = 0 if name == "payment" else 2
        return [
            Observation(
                tool="kubernetes.read",
                source=f"kubernetes://{namespace}/deployment/{name}",
                summary=f"{name} desired={desired}",
                data={
                    "kind": "Deployment",
                    "name": name,
                    "desired_replicas": desired,
                    "available_replicas": desired,
                },
            )
        ]

    def inspect_services(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        name = (service_id or "unknown").split("/")[-1]
        endpoints = 0 if name == "payment" else 2
        return [
            Observation(
                tool="kubernetes.read",
                source=f"kubernetes://{namespace}/service/{name}",
                summary=f"{name} ready endpoints={endpoints}",
                data={
                    "name": name,
                    "ready_endpoints": endpoints,
                    "total_endpoints": endpoints,
                },
            )
        ]

    def inspect_pods(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        return []

    def inspect_events(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        return []

    def inspect_logs(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
        tail_lines: int = 50,
    ) -> list[Observation]:
        return []

    def inspect_metrics(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        return []


def _operations_skill(service_id: str) -> OperationsSkill:
    return OperationsSkill(
        skill_id=f"skill_{service_id.split('/')[-1]}",
        service_id=service_id,
        name=f"{service_id} operations",
        profile_fingerprint=FINGERPRINT,
        purpose=f"Investigate {service_id}.",
        sop=[
            OperationsSOPStep(
                step_id="workload-health",
                action=InvestigationAction.INSPECT_WORKLOADS,
                instruction=f"Inspect workload health for {service_id}.",
                required_evidence=["replica state"],
            ),
            OperationsSOPStep(
                step_id="service-endpoints",
                action=InvestigationAction.INSPECT_SERVICES,
                instruction=f"Inspect endpoints for {service_id}.",
                required_evidence=["ready endpoint count"],
            ),
        ],
        completion_criteria=["Cite evidence."],
        escalation_conditions=["Evidence is unavailable."],
        safety_constraints=["Observe only."],
    )


def test_rca_agent_finds_scaled_to_zero_dependency() -> None:
    namespace = "demo"
    services = ["demo/checkout", "demo/payment"]
    package = AgentPackage(
        package_id="pkg_test",
        system_id="demo-shop",
        domain="checkout",
        version="0.1.0",
        profile_fingerprint=FINGERPRINT,
        service_ids=services,
        resource_scope=[
            ResourceRef(
                api_version="apps/v1",
                kind="Deployment",
                name=name.split("/")[-1],
                namespace=namespace,
            )
            for name in services
        ],
        tools=[
            ToolGrant(
                name="kubernetes.read",
                mode=ToolMode.READ,
                namespace_scope=[namespace],
            )
        ],
        prompt_template="Investigate with evidence.",
        operations_skills=[_operations_skill(service_id) for service_id in services],
    )
    alert = Alert(
        alert_id="alert_checkout",
        title="Checkout degraded",
        description="Checkout cannot complete payment.",
        severity=Severity.CRITICAL,
        namespace=namespace,
        service_id="demo/checkout",
    )

    report = RCAAgent(tools=FakeObservationTools()).run(
        package=package,
        alert=alert,
    )

    selected = report.selected_hypothesis
    assert selected is not None
    assert selected.root_cause_service_id == "demo/payment"
    assert selected.fault_type == "deployment_scaled_to_zero"
    assert selected.confidence == 0.99
    assert len(selected.evidence_ids) == 2
    assert report.operations_skill_ids == ["skill_checkout", "skill_payment"]
    assert report.sop_steps_completed == [
        "skill_checkout:workload-health",
        "skill_checkout:service-endpoints",
        "skill_payment:workload-health",
        "skill_payment:service-endpoints",
    ]


class OutOfOrderPlanner:
    def next_step(
        self,
        *,
        package: AgentPackage,
        alert: Alert,
        observations: Sequence[Observation],
        completed_steps: Sequence[InvestigationStep],
        iteration: int,
    ) -> InvestigationStep:
        del package, observations, completed_steps, iteration
        return InvestigationStep(
            action=InvestigationAction.INSPECT_SERVICES,
            namespace=alert.namespace,
            service_id=alert.service_id,
            rationale="Skip directly to endpoints.",
        )


def test_rca_agent_rejects_skipping_service_sop_steps() -> None:
    service_id = "demo/checkout"
    package = AgentPackage(
        package_id="pkg_sop",
        system_id="demo-shop",
        domain="checkout",
        version="0.1.0",
        profile_fingerprint=FINGERPRINT,
        service_ids=[service_id],
        tools=[
            ToolGrant(
                name="kubernetes.read",
                mode=ToolMode.READ,
                namespace_scope=["demo"],
            )
        ],
        prompt_template="Follow the SOP.",
        operations_skills=[_operations_skill(service_id)],
    )
    alert = Alert(
        title="Checkout degraded",
        description="Checkout has no ready endpoints.",
        severity=Severity.CRITICAL,
        namespace="demo",
        service_id=service_id,
    )

    with pytest.raises(PermissionError, match="requires inspect_workloads"):
        RCAAgent(tools=FakeObservationTools(), planner=OutOfOrderPlanner()).run(
            package=package,
            alert=alert,
        )
