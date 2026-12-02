from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sreseed.console.app import create_app
from sreseed.console.chat import ToolChatResponse, TraceSink
from sreseed.console.models import (
    ChatTraceEvent,
    ChatTraceKind,
    ChatTraceStatus,
)
from sreseed.console.service import ConsoleService
from sreseed.domain import (
    ActorContext,
    AgentPackage,
    AuthorityPlane,
    EvaluationReport,
    Observation,
    ResourceRef,
    ServiceNode,
    SystemProfile,
    ToolGrant,
    ToolMode,
    Verdict,
)
from sreseed.storage import SQLiteRegistry
from sreseed.tools import (
    AgentToolGateway,
    ToolGatewayError,
    ToolSession,
    ToolTransport,
)

FINGERPRINT = "a" * 64


def _package() -> AgentPackage:
    return AgentPackage(
        package_id="pkg_checkout",
        system_id="demo",
        domain="checkout",
        version="0.1.0",
        profile_fingerprint=FINGERPRINT,
        service_ids=["demo/checkout"],
        resource_scope=[
            ResourceRef(
                api_version="apps/v1",
                kind="Deployment",
                name="checkout",
                namespace="demo",
            ),
            ResourceRef(
                api_version="v1",
                kind="Service",
                name="checkout",
                namespace="demo",
            ),
        ],
        tools=[
            ToolGrant(
                name=name,
                mode=ToolMode.READ,
                namespace_scope=["demo"],
            )
            for name in ("kubernetes.read", "metrics.query", "logs.query")
        ],
        prompt_template="Use read-only evidence.",
    )


class _FakeObservationTools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    def _result(
        self,
        tool: str,
        namespace: str,
        service_id: str | None,
    ) -> list[Observation]:
        self.calls.append((tool, namespace, service_id))
        return [
            Observation(
                tool=tool,
                source=f"fake://{namespace}/{service_id}",
                summary=f"{tool} completed",
                data={"service_id": service_id},
            )
        ]

    def inspect_workloads(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        return self._result("kubernetes.read", namespace, service_id)

    def inspect_pods(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        return self._result("kubernetes.read", namespace, service_id)

    def inspect_services(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        return self._result("kubernetes.read", namespace, service_id)

    def inspect_events(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        return self._result("kubernetes.read", namespace, service_id)

    def inspect_logs(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
        tail_lines: int = 50,
    ) -> list[Observation]:
        del tail_lines
        return self._result("logs.query", namespace, service_id)

    def inspect_metrics(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        return self._result("metrics.query", namespace, service_id)


class _FakePrometheus:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def query(self, expression: str) -> dict[str, Any]:
        self.queries.append(expression)
        return {
            "query": expression,
            "result_type": "vector",
            "result": [{"metric": {"service": "checkout"}, "value": [1, "2"]}],
            "truncated": False,
            "warnings": [],
        }


class _FakeDiscovery:
    def discover(
        self,
        *,
        system_id: str,
        environment: object,
        namespaces: list[str],
    ) -> SystemProfile:
        del environment
        namespace = namespaces[0]
        return SystemProfile(
            system_id=system_id,
            environment="local",
            fingerprint=FINGERPRINT,
            namespaces=namespaces,
            resources=[
                ResourceRef(
                    api_version="v1",
                    kind="Service",
                    name="checkout",
                    namespace=namespace,
                )
            ],
            services=[
                ServiceNode(
                    service_id=f"{namespace}/checkout",
                    name="checkout",
                    namespace=namespace,
                )
            ],
        )


class _ToolAwareResponder:
    def __init__(self) -> None:
        self.tool_names: list[str] = []

    def respond(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
    ) -> str:
        del system_prompt, messages
        raise AssertionError("tool-aware response path was not used")

    def respond_with_tools(
        self,
        *,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        execute_tool: Callable[[str, dict[str, Any]], dict[str, Any]],
        trace_sink: TraceSink | None = None,
    ) -> ToolChatResponse:
        del messages
        self.tool_names = [str(tool["function"]["name"]) for tool in tools]
        assert "统一工具网关" in system_prompt
        assert "metric=cpu" in system_prompt
        assert "metric=memory" in system_prompt
        result = execute_tool(
            "prometheus_query",
            {"metric": "availability"},
        )
        response = ToolChatResponse(
            content=str(result["summary"]),
            trace=(
                ChatTraceEvent(
                    kind=ChatTraceKind.TOOL,
                    round=1,
                    title="prometheus_query",
                    summary=str(result["summary"]),
                    status=ChatTraceStatus.SUCCEEDED,
                    tool_id="prometheus_query",
                    arguments={"metric": "availability"},
                ),
            ),
        )
        if trace_sink is not None:
            trace_sink(response.trace[0])
        return response


def _gateway(
    registry: SQLiteRegistry,
) -> tuple[AgentToolGateway, _FakeObservationTools, _FakePrometheus]:
    observations = _FakeObservationTools()
    prometheus = _FakePrometheus()
    gateway = AgentToolGateway(
        registry,
        observation_factory=lambda package, context: observations,
        discovery_factory=lambda context: _FakeDiscovery(),
        prometheus=prometheus,
        prometheus_context="kind-demo",
    )
    return gateway, observations, prometheus


def test_child_gateway_dispatches_standard_and_prometheus_tools(
    tmp_path: Path,
) -> None:
    registry = SQLiteRegistry(tmp_path / "gateway.db")
    gateway, observations, prometheus = _gateway(registry)
    package = _package()
    session = ToolSession(
        agent_id=package.package_id,
        role="executive",
        context="kind-demo",
        namespace="demo",
        package=package,
        visible_package_ids=(package.package_id,),
    )
    actor = ActorContext(actor_id="child", plane=AuthorityPlane.EXECUTIVE)

    catalog = gateway.catalog(session)
    standard = gateway.invoke(
        session,
        tool_id="kubernetes_inspect_workloads",
        arguments={},
        actor=actor,
    )
    metric = gateway.invoke(
        session,
        tool_id="prometheus_query",
        arguments={"metric": "error_ratio"},
        actor=actor,
    )

    assert {tool.transport for tool in catalog} == {
        ToolTransport.STANDARD,
        ToolTransport.PROMETHEUS,
    }
    assert standard.data["service_id"] == "demo/checkout"
    assert observations.calls == [("kubernetes.read", "demo", "demo/checkout")]
    assert metric.data["metric"] == "error_ratio"
    assert prometheus.queries == [
        'sum(rate(http_requests_total{namespace="demo",service="checkout",'
        'status=~"5.."}[1m])) / clamp_min(sum(rate(http_requests_total'
        '{namespace="demo",service="checkout"}[1m])), 0.000000001)'
    ]
    assert registry.list_audit_events(2)[0].action == "tool.invoked"


def test_gateway_rejects_cross_service_and_cross_namespace_access(
    tmp_path: Path,
) -> None:
    registry = SQLiteRegistry(tmp_path / "gateway.db")
    gateway, _, _ = _gateway(registry)
    package = _package()
    actor = ActorContext(actor_id="child", plane=AuthorityPlane.EXECUTIVE)
    session = ToolSession(
        agent_id=package.package_id,
        role="executive",
        context="kind-demo",
        namespace="demo",
        package=package,
    )

    with pytest.raises(ToolGatewayError, match="outside"):
        gateway.invoke(
            session,
            tool_id="prometheus_query",
            arguments={
                "metric": "cpu",
                "service_id": "demo/payment",
            },
            actor=actor,
        )
    with pytest.raises(ToolGatewayError, match="unsupported service metric"):
        gateway.invoke(
            session,
            tool_id="prometheus_query",
            arguments={"metric": 'up{namespace=~".*"}'},
            actor=actor,
        )

    other_namespace = session.model_copy(update={"namespace": "other"})
    assert gateway.catalog(other_namespace) == ()
    with pytest.raises(ToolGatewayError, match="not granted"):
        gateway.invoke(
            other_namespace,
            tool_id="prometheus_query",
            arguments={"metric": "cpu"},
            actor=actor,
        )


def test_gateway_hides_prometheus_for_unconfigured_cluster(tmp_path: Path) -> None:
    registry = SQLiteRegistry(tmp_path / "gateway.db")
    gateway, _, _ = _gateway(registry)
    package = _package()
    session = ToolSession(
        agent_id=package.package_id,
        role="executive",
        context="another-cluster",
        namespace="demo",
        package=package,
    )

    tool_ids = {tool.tool_id for tool in gateway.catalog(session)}

    assert "kubernetes_inspect_metrics" in tool_ids
    assert "prometheus_query" not in tool_ids


def test_parent_and_evaluator_gateway_expose_only_bounded_records(
    tmp_path: Path,
) -> None:
    registry = SQLiteRegistry(tmp_path / "gateway.db")
    gateway, _, _ = _gateway(registry)
    package = _package()
    parent = ActorContext(actor_id="parent", plane=AuthorityPlane.LEGISLATIVE)
    evaluator = ActorContext(actor_id="evaluator", plane=AuthorityPlane.JUDICIAL)
    registry.save_candidate(parent, package)
    report = EvaluationReport(
        package_id=package.package_id,
        verdict=Verdict.PASS,
        evaluator_version="test",
    )
    registry.save_evaluation(evaluator, report)

    parent_session = ToolSession(
        agent_id="legislative",
        role="legislative",
        context="kind-demo",
        namespace="demo",
        visible_package_ids=(package.package_id,),
    )
    evaluation_session = ToolSession(
        agent_id="judicial",
        role="judicial",
        context="kind-demo",
        namespace="demo",
        visible_package_ids=(package.package_id,),
    )

    discovery = gateway.invoke(
        parent_session,
        tool_id="system_discover",
        arguments={},
        actor=parent,
    )
    reports = gateway.invoke(
        evaluation_session,
        tool_id="evaluation_list_reports",
        arguments={},
        actor=evaluator,
    )

    assert discovery.data["services"][0]["service_id"] == "demo/checkout"
    assert reports.data["reports"][0]["report_id"] == report.report_id
    assert "scenario_truth" not in reports.model_dump_json()


def test_tool_gateway_http_api_lists_and_invokes_tools(tmp_path: Path) -> None:
    registry = SQLiteRegistry(tmp_path / "gateway.db")
    gateway, _, prometheus = _gateway(registry)
    responder = _ToolAwareResponder()
    service = ConsoleService(
        registry,
        context="kind-demo",
        tool_gateway=gateway,
        chat_responder=responder,
    )
    package = _package()
    service.registry.save_candidate(service._legislative, package)

    with TestClient(create_app(service)) as client:
        catalog = client.get(
            f"/api/tool-gateway/agents/{package.package_id}/tools",
            params={"context": service.context, "namespace": "demo"},
        )
        result = client.post(
            f"/api/tool-gateway/agents/{package.package_id}/invoke",
            json={
                "context": service.context,
                "namespace": "demo",
                "tool_id": "prometheus_query",
                "arguments": {"metric": "availability"},
            },
        )
        chat = client.post(
            f"/api/agents/{package.package_id}/chat",
            json={
                "context": service.context,
                "namespace": "demo",
                "content": "checkout 当前可用吗?",
            },
        )
        history = client.get(
            f"/api/agents/{package.package_id}/chat",
            params={
                "context": service.context,
                "conversation_id": chat.json()["conversation_id"],
            },
        )
        stream = client.post(
            f"/api/agents/{package.package_id}/chat/stream",
            json={
                "context": service.context,
                "namespace": "demo",
                "conversation_id": chat.json()["conversation_id"],
                "content": "再次检查 checkout。",
            },
        )

    assert catalog.status_code == 200
    assert "prometheus_query" in {item["tool_id"] for item in catalog.json()}
    assert result.status_code == 200
    assert result.json()["transport"] == "prometheus"
    assert chat.status_code == 200
    assert "Prometheus 返回" in chat.json()["content"]
    assert chat.json()["trace"][0]["tool_id"] == "prometheus_query"
    assert history.json()[-1]["trace"][0]["status"] == "succeeded"
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert "event: status" in stream.text
    assert "event: trace" in stream.text
    assert "event: message" in stream.text
    assert "prometheus_query" in responder.tool_names
    assert prometheus.queries == [
        "kube_deployment_status_replicas_available"
        '{namespace="demo",deployment="checkout"} / '
        "clamp_min(kube_deployment_spec_replicas"
        '{namespace="demo",deployment="checkout"}, 1)',
        "kube_deployment_status_replicas_available"
        '{namespace="demo",deployment="checkout"} / '
        "clamp_min(kube_deployment_spec_replicas"
        '{namespace="demo",deployment="checkout"}, 1)',
        "kube_deployment_status_replicas_available"
        '{namespace="demo",deployment="checkout"} / '
        "clamp_min(kube_deployment_spec_replicas"
        '{namespace="demo",deployment="checkout"}, 1)',
    ]
