"""Real Kubernetes discovery, read-only observations, and bounded experiments."""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from kubernetes import client, config
from kubernetes.client import ApiClient
from kubernetes.client.exceptions import ApiException
from pydantic import Field

from sreseed.discovery import ManifestProfileBuilder
from sreseed.domain import (
    AgentPackage,
    EnvironmentKind,
    ExperimentSpec,
    Observation,
    SystemProfile,
)
from sreseed.domain.models import StrictModel
from sreseed.policies import ExperimentPolicyEngine

_SANDBOX_LABEL = "sreseed.io/sandbox"


class ClusterSafetyError(RuntimeError):
    """Raised when a target cluster or namespace fails the sandbox contract."""


class KubernetesAdapterError(RuntimeError):
    """Raised when the Kubernetes API cannot satisfy a bounded operation."""


class AppliedExperiment(StrictModel):
    experiment_id: str
    before_replicas: dict[str, int] = Field(default_factory=dict)
    actions_applied: list[str] = Field(default_factory=list)


def _load_api_client(
    *,
    context: str | None = None,
    in_cluster: bool = False,
) -> ApiClient:
    if in_cluster:
        config.load_incluster_config()  # type: ignore[no-untyped-call]
    else:
        config.load_kube_config(context=context)  # type: ignore[no-untyped-call]
    return ApiClient()


def _sanitized_resource(
    api_client: ApiClient,
    resource: object,
    *,
    api_version: str,
    kind: str,
) -> dict[str, Any]:
    payload = api_client.sanitize_for_serialization(resource)  # type: ignore[no-untyped-call]
    if not isinstance(payload, dict):
        raise KubernetesAdapterError(f"could not serialize Kubernetes {kind}")
    payload["apiVersion"] = api_version
    payload["kind"] = kind
    return payload


class ClusterSafetyGuard:
    def __init__(self, core_api: client.CoreV1Api) -> None:
        self._core_api = core_api

    def assert_sandbox_namespace(self, namespace: str) -> None:
        try:
            value = self._core_api.read_namespace(namespace)
        except ApiException as exc:
            raise ClusterSafetyError(f"cannot read namespace {namespace}: {exc.reason}") from exc
        metadata = value.metadata
        labels = metadata.labels or {} if metadata else {}
        if labels.get(_SANDBOX_LABEL, "").lower() != "true":
            raise ClusterSafetyError(f"namespace {namespace} must have label {_SANDBOX_LABEL}=true")


class KubernetesDiscoveryAdapter:
    """Build SystemProfile data from a live cluster without reading Secrets."""

    def __init__(
        self,
        *,
        context: str | None = None,
        in_cluster: bool = False,
    ) -> None:
        self._context = context or "current"
        self._api_client = _load_api_client(context=context, in_cluster=in_cluster)
        self._core = client.CoreV1Api(self._api_client)
        self._apps = client.AppsV1Api(self._api_client)
        self._policy = client.PolicyV1Api(self._api_client)
        self._autoscaling = client.AutoscalingV2Api(self._api_client)

    def discover(
        self,
        *,
        system_id: str,
        environment: EnvironmentKind,
        namespaces: Sequence[str],
    ) -> SystemProfile:
        if not namespaces:
            raise KubernetesAdapterError("live discovery requires explicit namespaces")
        documents: list[dict[str, Any]] = []
        for namespace in sorted(set(namespaces)):
            documents.extend(self._namespace_documents(namespace))
        source = f"kubernetes://{self._context}/" + ",".join(sorted(set(namespaces)))
        return ManifestProfileBuilder().build_from_documents(
            system_id=system_id,
            environment=environment,
            documents=documents,
            source=source,
        )

    def _namespace_documents(self, namespace: str) -> list[dict[str, Any]]:
        documents = [
            _sanitized_resource(
                self._api_client,
                self._core.read_namespace(namespace),
                api_version="v1",
                kind="Namespace",
            )
        ]
        resources: list[tuple[str, str, Sequence[object]]] = [
            (
                "apps/v1",
                "Deployment",
                self._apps.list_namespaced_deployment(namespace).items,
            ),
            (
                "apps/v1",
                "StatefulSet",
                self._apps.list_namespaced_stateful_set(namespace).items,
            ),
            (
                "apps/v1",
                "DaemonSet",
                self._apps.list_namespaced_daemon_set(namespace).items,
            ),
            ("v1", "Service", self._core.list_namespaced_service(namespace).items),
            (
                "v1",
                "ResourceQuota",
                self._core.list_namespaced_resource_quota(namespace).items,
            ),
            (
                "policy/v1",
                "PodDisruptionBudget",
                self._policy.list_namespaced_pod_disruption_budget(namespace).items,
            ),
            (
                "autoscaling/v2",
                "HorizontalPodAutoscaler",
                self._autoscaling.list_namespaced_horizontal_pod_autoscaler(namespace).items,
            ),
        ]
        for api_version, kind, items in resources:
            documents.extend(
                _sanitized_resource(
                    self._api_client,
                    item,
                    api_version=api_version,
                    kind=kind,
                )
                for item in items
            )
        return documents


class KubernetesObservationTools:
    """Read-only, package-scoped tools used by a child RCA agent."""

    def __init__(
        self,
        package: AgentPackage,
        *,
        context: str | None = None,
        in_cluster: bool = False,
    ) -> None:
        self.package = package
        self._api_client = _load_api_client(context=context, in_cluster=in_cluster)
        self._core = client.CoreV1Api(self._api_client)
        self._apps = client.AppsV1Api(self._api_client)
        self._discovery = client.DiscoveryV1Api(self._api_client)
        self._custom = client.CustomObjectsApi(self._api_client)

    def inspect_workloads(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        self._authorize("kubernetes.read", namespace, service_id)
        deployments = [
            resource
            for resource in self.package.resource_scope
            if resource.namespace == namespace and resource.kind == "Deployment"
        ]
        selector: dict[str, str] | None = None
        if service_id is not None:
            service_name = self._service_name(service_id)
            if not service_name or (
                "/" in service_id and service_id != f"{namespace}/{service_name}"
            ):
                raise ClusterSafetyError(f"service {service_id} is outside namespace {namespace}")
            if self.package.operations_skills:
                bound_refs = {
                    ref
                    for skill in self.package.operations_skills
                    if skill.service_id == service_id
                    for ref in skill.workload_refs
                }
                deployments = [ref for ref in deployments if ref.identity in bound_refs]
            else:
                # Legacy packages lack service-to-workload bindings. Service selectors
                # match pod template labels, not deployment names or metadata labels.
                if not deployments or not any(
                    ref.namespace == namespace
                    and ref.kind == "Service"
                    and ref.name == service_name
                    for ref in self.package.resource_scope
                ):
                    return []
                service = self._core.read_namespaced_service(service_name, namespace)
                selector = service.spec.selector if service.spec else None
                if not selector:
                    return []
        observations: list[Observation] = []
        for name in sorted({ref.name for ref in deployments}):
            try:
                deployment = self._apps.read_namespaced_deployment(name, namespace)
            except ApiException as exc:
                if exc.status == 404:
                    continue
                raise
            metadata = deployment.metadata
            spec = deployment.spec
            status = deployment.status
            if metadata is None or spec is None or status is None or metadata.name != name:
                continue
            if selector is not None:
                template_meta = spec.template.metadata if spec.template else None
                labels = (template_meta.labels or {}) if template_meta else {}
                if not all(labels.get(key) == value for key, value in selector.items()):
                    continue
            desired = spec.replicas or 0
            ready = status.ready_replicas or 0
            available = status.available_replicas or 0
            observations.append(
                Observation(
                    tool="kubernetes.read",
                    source=f"kubernetes://{namespace}/deployment/{name}",
                    summary=(
                        f"Deployment {namespace}/{name} "
                        f"has desired={desired}, ready={ready}, available={available}."
                    ),
                    data={
                        "kind": "Deployment",
                        "name": name,
                        "namespace": namespace,
                        "desired_replicas": desired,
                        "ready_replicas": ready,
                        "available_replicas": available,
                        "unavailable_replicas": status.unavailable_replicas or 0,
                    },
                )
            )
        return observations

    def inspect_pods(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        self._authorize("kubernetes.read", namespace, service_id)
        selector = self._selector_for_service(namespace, service_id)
        pods = self._core.list_namespaced_pod(
            namespace,
            label_selector=selector,
        ).items
        if not pods:
            return [
                Observation(
                    tool="kubernetes.read",
                    source=f"kubernetes://{namespace}/pods?selector={selector}",
                    summary=f"No pods match service {service_id or namespace}.",
                    data={"pod_count": 0, "selector": selector},
                )
            ]

        observations: list[Observation] = []
        for pod in pods:
            metadata = pod.metadata
            pod_status = pod.status
            if metadata is None or pod_status is None or not metadata.name:
                continue
            pod_name = metadata.name
            containers: list[dict[str, Any]] = []
            for status in pod_status.container_statuses or []:
                state = status.state
                waiting = state.waiting if state else None
                terminated = state.terminated if state else None
                containers.append(
                    {
                        "name": status.name,
                        "ready": status.ready,
                        "restart_count": status.restart_count,
                        "waiting_reason": waiting.reason if waiting else None,
                        "terminated_reason": terminated.reason if terminated else None,
                    }
                )
            observations.append(
                Observation(
                    tool="kubernetes.read",
                    source=f"kubernetes://{namespace}/pod/{pod_name}",
                    summary=(
                        f"Pod {namespace}/{pod_name} is "
                        f"{pod_status.phase} with "
                        f"{sum(item['restart_count'] for item in containers)} "
                        "container restarts."
                    ),
                    data={
                        "name": pod_name,
                        "namespace": namespace,
                        "phase": pod_status.phase,
                        "pod_ip": pod_status.pod_ip,
                        "containers": containers,
                    },
                )
            )
        return observations

    def inspect_services(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        self._authorize("kubernetes.read", namespace, service_id)
        service_name = self._service_name(service_id)
        names = (
            [service_name]
            if service_name
            else [
                service.name
                for service in self.package.resource_scope
                if service.namespace == namespace and service.kind == "Service"
            ]
        )
        observations: list[Observation] = []
        for name in names:
            service = self._core.read_namespaced_service(name, namespace)
            slices = self._discovery.list_namespaced_endpoint_slice(
                namespace,
                label_selector=f"kubernetes.io/service-name={name}",
            ).items
            ready_endpoints = 0
            total_endpoints = 0
            for endpoint_slice in slices:
                for endpoint in endpoint_slice.endpoints or []:
                    total_endpoints += 1
                    conditions = endpoint.conditions
                    if conditions is None or conditions.ready is not False:
                        ready_endpoints += 1
            service_spec = service.spec
            observations.append(
                Observation(
                    tool="kubernetes.read",
                    source=f"kubernetes://{namespace}/service/{name}",
                    summary=(
                        f"Service {namespace}/{name} has "
                        f"{ready_endpoints}/{total_endpoints} ready endpoints."
                    ),
                    data={
                        "name": name,
                        "namespace": namespace,
                        "cluster_ip": service_spec.cluster_ip if service_spec else None,
                        "ready_endpoints": ready_endpoints,
                        "total_endpoints": total_endpoints,
                        "selector": service_spec.selector or {} if service_spec else {},
                    },
                )
            )
        return observations

    def inspect_events(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        self._authorize("kubernetes.read", namespace, service_id)
        service_name = self._service_name(service_id)
        items = self._core.list_namespaced_event(namespace).items
        relevant = [
            event
            for event in items
            if not service_name
            or service_name in (event.involved_object.name or "")
            or service_name in (event.message or "")
        ]
        observations: list[Observation] = []
        for event in relevant[-20:]:
            metadata = event.metadata
            involved = event.involved_object
            event_name = metadata.name if metadata and metadata.name else involved.name or "unknown"
            observations.append(
                Observation(
                    tool="kubernetes.read",
                    source=f"kubernetes://{namespace}/event/{event_name}",
                    summary=(
                        f"Event {event.type or 'Unknown'} {event.reason or 'Unknown'}: "
                        f"{event.message or ''}"
                    ),
                    data={
                        "type": event.type,
                        "reason": event.reason,
                        "message": event.message,
                        "involved_kind": involved.kind,
                        "involved_name": involved.name,
                        "count": event.count or 1,
                    },
                )
            )
        return observations

    def inspect_logs(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
        tail_lines: int = 50,
    ) -> list[Observation]:
        self._authorize("logs.query", namespace, service_id)
        selector = self._selector_for_service(namespace, service_id)
        pods = self._core.list_namespaced_pod(
            namespace,
            label_selector=selector,
        ).items
        observations: list[Observation] = []
        for pod in pods[:3]:
            metadata = pod.metadata
            if metadata is None or not metadata.name:
                continue
            pod_name = metadata.name
            try:
                text = self._core.read_namespaced_pod_log(
                    pod_name,
                    namespace,
                    tail_lines=min(max(tail_lines, 1), 200),
                )
            except ApiException as exc:
                text = f"log query failed: {exc.reason}"
            observations.append(
                Observation(
                    tool="logs.query",
                    source=f"kubernetes://{namespace}/pod/{pod_name}/log",
                    summary=f"Collected bounded logs from pod {pod_name}.",
                    data={"text": text[-10_000:]},
                )
            )
        return observations

    def inspect_metrics(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]:
        self._authorize("metrics.query", namespace, service_id)
        selector = self._selector_for_service(namespace, service_id)
        try:
            payload = self._custom.list_namespaced_custom_object(
                group="metrics.k8s.io",
                version="v1beta1",
                namespace=namespace,
                plural="pods",
                label_selector=selector,
            )
            items = payload.get("items", []) if isinstance(payload, dict) else []
            return [
                Observation(
                    tool="metrics.query",
                    source=f"kubernetes://apis/metrics.k8s.io/{namespace}",
                    summary=f"Metrics API returned {len(items)} pods for {service_id}.",
                    data={"items": items},
                )
            ]
        except ApiException as exc:
            return [
                Observation(
                    tool="metrics.query",
                    source=f"kubernetes://apis/metrics.k8s.io/{namespace}",
                    summary=(
                        "Metrics API is unavailable; use the authorized Prometheus "
                        "cpu and memory fallback before lowering confidence."
                    ),
                    data={
                        "available": False,
                        "reason": exc.reason,
                        "fallback": "prometheus_query",
                        "fallback_metrics": ["cpu", "memory"],
                    },
                )
            ]

    def _authorize(
        self,
        tool_name: str,
        namespace: str,
        service_id: str | None,
    ) -> None:
        grants = [grant for grant in self.package.tools if grant.name == tool_name]
        if not grants:
            raise ClusterSafetyError(f"package does not grant tool {tool_name}")
        if not any(namespace in grant.namespace_scope for grant in grants):
            raise ClusterSafetyError(f"namespace {namespace} is outside the package tool scope")
        if service_id and service_id not in self.package.service_ids:
            raise ClusterSafetyError(f"service {service_id} is outside the package scope")

    def _selector_for_service(self, namespace: str, service_id: str | None) -> str:
        service_name = self._service_name(service_id)
        if not service_name:
            return ""
        service = self._core.read_namespaced_service(service_name, namespace)
        selector = service.spec.selector or {} if service.spec else {}
        return ",".join(f"{key}={value}" for key, value in sorted(selector.items()))

    @staticmethod
    def _service_name(service_id: str | None) -> str | None:
        if service_id is None:
            return None
        return service_id.split("/", maxsplit=1)[-1]


class KubernetesExperimentExecutor:
    """Execute only explicitly supported reversible actions in sandbox namespaces."""

    def __init__(
        self,
        policy: ExperimentPolicyEngine,
        *,
        context: str | None = None,
        in_cluster: bool = False,
    ) -> None:
        self._policy = policy
        self._api_client = _load_api_client(context=context, in_cluster=in_cluster)
        self._core = client.CoreV1Api(self._api_client)
        self._apps = client.AppsV1Api(self._api_client)
        self._guard = ClusterSafetyGuard(self._core)

    def apply(self, spec: ExperimentSpec) -> AppliedExperiment:
        self._policy.enforce(spec)
        for namespace in spec.namespace_scope:
            self._guard.assert_sandbox_namespace(namespace)

        applied = AppliedExperiment(experiment_id=spec.experiment_id)
        try:
            for action in spec.actions:
                if action.action != "kubernetes.scale_deployment":
                    raise KubernetesAdapterError(
                        f"executor does not implement action {action.action}"
                    )
                key = f"{action.target.namespace}/{action.target.name}"
                if key not in applied.before_replicas:
                    scale = self._apps.read_namespaced_deployment_scale(
                        action.target.name,
                        action.target.namespace,
                    )
                    applied.before_replicas[key] = scale.spec.replicas or 0 if scale.spec else 0
                replicas = int(action.parameters["replicas"])
                self._scale(action.target.namespace, action.target.name, replicas)
                applied.actions_applied.append(f"{action.action}:{key}:{replicas}")
        except Exception:
            self.cleanup(spec, applied)
            raise
        return applied

    def cleanup(self, spec: ExperimentSpec, applied: AppliedExperiment) -> None:
        del spec
        for key, original_replicas in applied.before_replicas.items():
            namespace, name = key.split("/", maxsplit=1)
            self._scale(namespace, name, original_replicas)

    @contextmanager
    def running(self, spec: ExperimentSpec) -> Iterator[AppliedExperiment]:
        applied = self.apply(spec)
        try:
            yield applied
        finally:
            self.cleanup(spec, applied)

    def wait_for_replicas(
        self,
        *,
        namespace: str,
        deployment: str,
        desired: int,
        timeout_seconds: int = 60,
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            value = self._apps.read_namespaced_deployment_status(
                deployment,
                namespace,
            )
            status = value.status
            ready = status.ready_replicas or 0 if status else 0
            current = status.replicas or 0 if status else 0
            if desired == 0 and current == 0:
                return
            if desired > 0 and ready >= desired:
                return
            time.sleep(1)
        raise KubernetesAdapterError(
            f"deployment {namespace}/{deployment} did not reach {desired} replicas"
        )

    def _scale(self, namespace: str, name: str, replicas: int) -> None:
        if replicas < 0 or replicas > 20:
            raise ClusterSafetyError("replica target must be between 0 and 20")
        body = client.V1Scale(
            api_version="autoscaling/v1",
            kind="Scale",
            metadata=client.V1ObjectMeta(name=name, namespace=namespace),
            spec=client.V1ScaleSpec(replicas=replicas),
        )
        self._apps.replace_namespaced_deployment_scale(name, namespace, body)
