"""Unified, least-privilege tool gateway for console and model callers."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import uuid4

from pydantic import Field

from sreseed.adapters import (
    KubernetesDiscoveryAdapter,
    KubernetesObservationTools,
    PrometheusClient,
)
from sreseed.domain import ActorContext, AgentPackage, EnvironmentKind
from sreseed.domain.models import StrictModel
from sreseed.runtime.rca import ObservationTools
from sreseed.settings import load_settings
from sreseed.storage import SQLiteRegistry


class ToolGatewayError(RuntimeError):
    """Raised when a tool is unknown, unauthorized, or receives invalid input."""


class ToolTransport(StrEnum):
    STANDARD = "standard"
    PROMETHEUS = "prometheus"


class GatewayTool(StrictModel):
    tool_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str = Field(min_length=1)
    transport: ToolTransport
    input_schema: dict[str, Any]

    def as_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.tool_id,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


class ToolSession(StrictModel):
    agent_id: str = Field(min_length=1)
    role: str = Field(pattern=r"^(legislative|judicial|executive)$")
    context: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    package: AgentPackage | None = None
    visible_package_ids: tuple[str, ...] = ()


class ToolInvokeRequest(StrictModel):
    context: str | None = None
    namespace: str | None = None
    tool_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolInvocationResult(StrictModel):
    invocation_id: str = Field(default_factory=lambda: f"toolcall_{uuid4().hex}")
    tool_id: str
    transport: ToolTransport
    summary: str
    data: dict[str, Any]
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class _DiscoveryAdapter(Protocol):
    def discover(
        self,
        *,
        system_id: str,
        environment: EnvironmentKind,
        namespaces: list[str],
    ) -> Any: ...


class _PrometheusClient(Protocol):
    def query(self, expression: str) -> dict[str, Any]: ...


ObservationFactory = Callable[[AgentPackage, str], ObservationTools]
DiscoveryFactory = Callable[[str], _DiscoveryAdapter]

_EMPTY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


class AgentToolGateway:
    """Dispatch implemented tools after resolving an Agent's immutable scope."""

    def __init__(
        self,
        registry: SQLiteRegistry,
        *,
        observation_factory: ObservationFactory | None = None,
        discovery_factory: DiscoveryFactory | None = None,
        prometheus: _PrometheusClient | None = None,
        prometheus_context: str | None = None,
    ) -> None:
        self.registry = registry
        self._observation_factory = observation_factory or (
            lambda package, context: KubernetesObservationTools(
                package,
                context=context,
            )
        )
        self._discovery_factory = discovery_factory or (
            lambda context: KubernetesDiscoveryAdapter(context=context)
        )
        self._prometheus = prometheus or PrometheusClient()
        self._prometheus_context = prometheus_context or load_settings().cluster.context

    def catalog(self, session: ToolSession) -> tuple[GatewayTool, ...]:
        if session.role == "legislative":
            return (
                GatewayTool(
                    tool_id="system_discover",
                    description=(
                        "只读发现当前所选 Kubernetes Namespace 的服务、工作负载、"
                        "依赖和 SLO, 不读取 Secret。"
                    ),
                    transport=ToolTransport.STANDARD,
                    input_schema=_EMPTY_SCHEMA,
                ),
            )
        if session.role == "judicial":
            return (
                GatewayTool(
                    tool_id="evaluation_list_reports",
                    description="列出当前集群中可见 Agent Package 的独立评测报告。",
                    transport=ToolTransport.STANDARD,
                    input_schema=_EMPTY_SCHEMA,
                ),
                GatewayTool(
                    tool_id="evaluation_get_report",
                    description="读取一份当前集群可见的独立评测报告。",
                    transport=ToolTransport.STANDARD,
                    input_schema={
                        "type": "object",
                        "properties": {
                            "report_id": {
                                "type": "string",
                                "description": "EvaluationReport 标识",
                            }
                        },
                        "required": ["report_id"],
                        "additionalProperties": False,
                    },
                ),
            )
        package = session.package
        if package is None:
            return ()
        allowed_namespaces = {
            namespace for grant in package.tools for namespace in grant.namespace_scope
        }
        if allowed_namespaces and session.namespace not in allowed_namespaces:
            return ()
        grants = {grant.name for grant in package.tools}
        tools: list[GatewayTool] = []
        if "kubernetes.read" in grants:
            tools.extend(
                [
                    self._child_observation_tool(
                        "kubernetes_inspect_workloads",
                        "读取授权服务的 Deployment 副本和可用状态。",
                        package,
                    ),
                    self._child_observation_tool(
                        "kubernetes_inspect_services",
                        "读取授权服务的 Service 和 EndpointSlice 就绪端点。",
                        package,
                    ),
                    self._child_observation_tool(
                        "kubernetes_inspect_pods",
                        "读取授权服务的 Pod 状态、就绪状态和重启次数。",
                        package,
                    ),
                    self._child_observation_tool(
                        "kubernetes_inspect_events",
                        "读取授权 Namespace 中与服务相关的近期 Kubernetes Event。",
                        package,
                    ),
                ]
            )
        if "logs.query" in grants:
            tools.append(
                GatewayTool(
                    tool_id="kubernetes_query_logs",
                    description="读取授权服务最多三个 Pod 的有界日志尾部。",
                    transport=ToolTransport.STANDARD,
                    input_schema=self._service_schema(
                        package,
                        extra={
                            "tail_lines": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 200,
                                "default": 50,
                            }
                        },
                    ),
                )
            )
        if "metrics.query" in grants:
            tools.append(
                self._child_observation_tool(
                    "kubernetes_inspect_metrics",
                    (
                        "读取授权服务的 Kubernetes Metrics API Pod CPU 与内存指标。"
                        "若 Metrics API 不可用, 必须继续调用 prometheus_query 的 "
                        "cpu 和 memory 指标作为只读兜底。"
                    ),
                    package,
                )
            )
            if session.context == self._prometheus_context:
                tools.append(
                    GatewayTool(
                        tool_id="prometheus_query",
                        description=(
                            "通过统一网关查询授权服务的 Prometheus 指标。"
                            "只能选择预定义指标, 不能提交任意 PromQL。"
                            "cpu 和 memory 可作为 Kubernetes Metrics API 不可用时的"
                            "服务范围只读兜底。"
                        ),
                        transport=ToolTransport.PROMETHEUS,
                        input_schema=self._service_schema(
                            package,
                            extra={
                                "metric": {
                                    "type": "string",
                                    "enum": [
                                        "request_rate",
                                        "error_ratio",
                                        "latency",
                                        "availability",
                                        "cpu",
                                        "memory",
                                        "restarts",
                                    ],
                                }
                            },
                            required=("metric",),
                        ),
                    ),
                )
        return tuple(tools)

    def invoke(
        self,
        session: ToolSession,
        *,
        tool_id: str,
        arguments: dict[str, Any],
        actor: ActorContext,
    ) -> ToolInvocationResult:
        descriptor = next(
            (tool for tool in self.catalog(session) if tool.tool_id == tool_id),
            None,
        )
        if descriptor is None:
            raise ToolGatewayError(f"tool {tool_id} is not granted to agent {session.agent_id}")
        try:
            if descriptor.transport is ToolTransport.PROMETHEUS:
                summary, data = self._invoke_prometheus(session, arguments)
            else:
                summary, data = self._invoke_standard(session, tool_id, arguments)
        except Exception as exc:
            self.registry.record_audit(
                actor,
                action="tool.invocation.failed",
                subject=f"{session.agent_id}:{tool_id}",
                details={
                    "context": session.context,
                    "namespace": session.namespace,
                    "error_type": type(exc).__name__,
                },
            )
            if isinstance(exc, ToolGatewayError):
                raise
            raise ToolGatewayError(str(exc)) from exc
        result = ToolInvocationResult(
            tool_id=tool_id,
            transport=descriptor.transport,
            summary=summary,
            data=data,
        )
        self.registry.record_audit(
            actor,
            action="tool.invoked",
            subject=result.invocation_id,
            details={
                "agent_id": session.agent_id,
                "context": session.context,
                "namespace": session.namespace,
                "tool_id": tool_id,
                "transport": descriptor.transport.value,
            },
        )
        return result

    def _invoke_standard(
        self,
        session: ToolSession,
        tool_id: str,
        arguments: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        if tool_id == "system_discover":
            self._assert_argument_keys(arguments, set())
            profile = self._discovery_factory(session.context).discover(
                system_id=f"{session.context}/{session.namespace}",
                environment=EnvironmentKind.LOCAL,
                namespaces=[session.namespace],
            )
            services = [
                {
                    "service_id": service.service_id,
                    "dependencies": [
                        edge.model_dump(mode="json")
                        for edge in profile.dependencies
                        if edge.source_service_id == service.service_id
                    ],
                    "objectives": [
                        objective.model_dump(mode="json")
                        for objective in profile.objectives
                        if objective.service_id == service.service_id
                    ],
                    "workloads": [
                        workload.model_dump(mode="json") for workload in service.workloads
                    ],
                }
                for service in profile.services
            ]
            return (
                f"发现 {len(services)} 个服务和 {len(profile.resources)} 个资源。",
                {
                    "system_id": profile.system_id,
                    "fingerprint": profile.fingerprint,
                    "services": services,
                    "dependency_count": len(profile.dependencies),
                    "knowledge_gaps": list(profile.knowledge_gaps),
                },
            )
        if tool_id == "evaluation_list_reports":
            self._assert_argument_keys(arguments, set())
            reports = [
                report.model_dump(mode="json")
                for report in self.registry.list_evaluations(limit=100)
                if report.package_id in session.visible_package_ids
            ][:20]
            return f"读取到 {len(reports)} 份可见评测报告。", {"reports": reports}
        if tool_id == "evaluation_get_report":
            self._assert_argument_keys(arguments, {"report_id"})
            report_id = self._required_string(arguments, "report_id")
            report = self.registry.get_evaluation(report_id)
            if report is None or report.package_id not in session.visible_package_ids:
                raise ToolGatewayError("evaluation report is outside the selected cluster scope")
            return "已读取评测报告。", {"report": report.model_dump(mode="json")}

        package = session.package
        if package is None:
            raise ToolGatewayError("child tool invocation requires an Agent Package")
        service_id = self._service_id(package, arguments)
        tools = self._observation_factory(package, session.context)
        if tool_id == "kubernetes_inspect_workloads":
            self._assert_argument_keys(arguments, {"service_id"})
            observations = tools.inspect_workloads(
                namespace=session.namespace,
                service_id=service_id,
            )
        elif tool_id == "kubernetes_inspect_services":
            self._assert_argument_keys(arguments, {"service_id"})
            observations = tools.inspect_services(
                namespace=session.namespace,
                service_id=service_id,
            )
        elif tool_id == "kubernetes_inspect_pods":
            self._assert_argument_keys(arguments, {"service_id"})
            observations = tools.inspect_pods(
                namespace=session.namespace,
                service_id=service_id,
            )
        elif tool_id == "kubernetes_inspect_events":
            self._assert_argument_keys(arguments, {"service_id"})
            observations = tools.inspect_events(
                namespace=session.namespace,
                service_id=service_id,
            )
        elif tool_id == "kubernetes_query_logs":
            self._assert_argument_keys(arguments, {"service_id", "tail_lines"})
            tail_lines = arguments.get("tail_lines", 50)
            if isinstance(tail_lines, bool) or not isinstance(tail_lines, int):
                raise ToolGatewayError("tail_lines must be an integer")
            observations = tools.inspect_logs(
                namespace=session.namespace,
                service_id=service_id,
                tail_lines=min(max(tail_lines, 1), 200),
            )
        elif tool_id == "kubernetes_inspect_metrics":
            self._assert_argument_keys(arguments, {"service_id"})
            observations = tools.inspect_metrics(
                namespace=session.namespace,
                service_id=service_id,
            )
        else:
            raise ToolGatewayError(f"standard tool {tool_id} is not implemented")
        return (
            f"{tool_id} 返回 {len(observations)} 条只读观测。",
            {
                "service_id": service_id,
                "observations": [
                    observation.model_dump(mode="json") for observation in observations
                ],
            },
        )

    def _invoke_prometheus(
        self,
        session: ToolSession,
        arguments: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        if session.context != self._prometheus_context:
            raise ToolGatewayError("no Prometheus endpoint is configured for the selected cluster")
        self._assert_argument_keys(arguments, {"metric", "service_id"})
        package = session.package
        if package is None:
            raise ToolGatewayError("Prometheus queries require a child Agent Package")
        service_id = self._service_id(package, arguments)
        metric = self._required_string(arguments, "metric")
        service_name = service_id.split("/", maxsplit=1)[-1]
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", service_name):
            raise ToolGatewayError("service name is not safe for a metric selector")
        namespace = session.namespace
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", namespace):
            raise ToolGatewayError("namespace is not safe for a metric selector")
        expressions = {
            "request_rate": (
                "sum(rate(http_requests_total"
                f'{{namespace="{namespace}",service="{service_name}"}}[1m]))'
            ),
            "error_ratio": (
                "sum(rate(http_requests_total"
                f'{{namespace="{namespace}",service="{service_name}",status=~"5.."}}[1m]))'
                " / clamp_min(sum(rate(http_requests_total"
                f'{{namespace="{namespace}",service="{service_name}"}}[1m])), 0.000000001)'
            ),
            "latency": (
                "sum(rate(http_request_duration_seconds_sum"
                f'{{namespace="{namespace}",service="{service_name}"}}[1m]))'
                " / clamp_min(sum(rate(http_request_duration_seconds_count"
                f'{{namespace="{namespace}",service="{service_name}"}}[1m])), 0.000000001)'
            ),
            "availability": (
                "kube_deployment_status_replicas_available"
                f'{{namespace="{namespace}",deployment="{service_name}"}}'
                " / clamp_min(kube_deployment_spec_replicas"
                f'{{namespace="{namespace}",deployment="{service_name}"}}'
                ", 1)"
            ),
            "cpu": (
                "sum(rate(container_cpu_usage_seconds_total"
                f'{{namespace="{namespace}",pod=~"{service_name}-.*",'
                'container!="",container!="POD"}[1m]))'
            ),
            "memory": (
                "sum(container_memory_working_set_bytes"
                f'{{namespace="{namespace}",pod=~"{service_name}-.*",'
                'container!="",container!="POD"})'
            ),
            "restarts": (
                "sum(kube_pod_container_status_restarts_total"
                f'{{namespace="{namespace}",pod=~"{service_name}-.*"}})'
            ),
        }
        expression = expressions.get(metric)
        if expression is None:
            raise ToolGatewayError(f"unsupported service metric {metric}")
        result = self._prometheus.query(expression)
        series = result.get("result")
        count = len(series) if isinstance(series, list) else 0
        return (
            f"Prometheus 返回 {service_id} 的 {metric} 指标, 共 {count} 个序列。",
            {"metric": metric, "service_id": service_id, **result},
        )

    @staticmethod
    def _child_observation_tool(
        tool_id: str,
        description: str,
        package: AgentPackage,
    ) -> GatewayTool:
        return GatewayTool(
            tool_id=tool_id,
            description=description,
            transport=ToolTransport.STANDARD,
            input_schema=AgentToolGateway._service_schema(package),
        )

    @staticmethod
    def _service_schema(
        package: AgentPackage,
        *,
        extra: dict[str, Any] | None = None,
        required: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        properties: dict[str, Any] = {
            "service_id": {
                "type": "string",
                "enum": list(package.service_ids),
                "description": "只能选择 Agent Package 授权的服务",
            }
        }
        properties.update(extra or {})
        schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if required:
            schema["required"] = list(required)
        return schema

    @staticmethod
    def _service_id(
        package: AgentPackage,
        arguments: dict[str, Any],
    ) -> str:
        value = arguments.get("service_id")
        if value is None and len(package.service_ids) == 1:
            return package.service_ids[0]
        if not isinstance(value, str) or value not in package.service_ids:
            raise ToolGatewayError("service_id is outside the Agent Package scope")
        return value

    @staticmethod
    def _required_string(arguments: dict[str, Any], name: str) -> str:
        value = arguments.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ToolGatewayError(f"{name} must be a non-empty string")
        return value.strip()

    @staticmethod
    def _assert_argument_keys(
        arguments: dict[str, Any],
        allowed: set[str],
    ) -> None:
        unknown = set(arguments) - allowed
        if unknown:
            raise ToolGatewayError(f"unsupported tool arguments: {', '.join(sorted(unknown))}")
