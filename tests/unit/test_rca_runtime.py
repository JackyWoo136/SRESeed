from sreseed.domain import (
    AgentPackage,
    Alert,
    Observation,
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
