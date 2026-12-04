from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from kubernetes.client.exceptions import ApiException

from sreseed.adapters import KubernetesExperimentExecutor, KubernetesObservationTools
from sreseed.adapters.kubernetes import ClusterSafetyError, KubernetesAdapterError
from sreseed.discovery import ManifestProfileBuilder
from sreseed.domain import ActionSpec, EnvironmentKind, ExperimentSpec, ResourceRef
from sreseed.packages import AgentPackageBuilder


class _AllowPolicy:
    def enforce(self, spec: ExperimentSpec) -> None:
        del spec


class _SandboxGuard:
    def assert_sandbox_namespace(self, namespace: str) -> None:
        del namespace


class _ScaleApi:
    def __init__(self, replicas: int) -> None:
        self.replicas = replicas
        self.reads = 0

    def read_namespaced_deployment_scale(self, name: str, namespace: str) -> object:
        del name, namespace
        self.reads += 1
        return SimpleNamespace(spec=SimpleNamespace(replicas=self.replicas))


def _experiment(*actions: ActionSpec, cleanup_replicas: int = 2) -> ExperimentSpec:
    target = ResourceRef(
        api_version="apps/v1",
        kind="Deployment",
        name="payment",
        namespace="sandbox",
    )
    return ExperimentSpec(
        system_id="demo",
        hypothesis_claim_id="claim_1",
        environment=EnvironmentKind.LOCAL,
        namespace_scope=["sandbox"],
        actions=list(actions),
        expected_observations=["payment becomes unavailable"],
        invariants=["only payment changes"],
        ttl_seconds=60,
        stop_conditions=["stop on scope violation"],
        cleanup_actions=[
            ActionSpec(
                action="kubernetes.scale_deployment",
                target=target,
                parameters={"replicas": cleanup_replicas},
            )
        ],
    )


def _executor(
    monkeypatch: pytest.MonkeyPatch,
    *,
    original_replicas: int,
) -> tuple[KubernetesExperimentExecutor, _ScaleApi, list[tuple[str, str, int]]]:
    executor = object.__new__(KubernetesExperimentExecutor)
    scale_api = _ScaleApi(original_replicas)
    calls: list[tuple[str, str, int]] = []
    executor._policy = _AllowPolicy()
    executor._guard = _SandboxGuard()
    executor._apps = scale_api
    monkeypatch.setattr(
        executor,
        "_scale",
        lambda namespace, name, replicas: calls.append((namespace, name, replicas)),
    )
    return executor, scale_api, calls


def test_cleanup_restores_observed_state_not_declared_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, _, calls = _executor(monkeypatch, original_replicas=3)
    target = ResourceRef(
        api_version="apps/v1",
        kind="Deployment",
        name="payment",
        namespace="sandbox",
    )
    spec = _experiment(
        ActionSpec(
            action="kubernetes.scale_deployment",
            target=target,
            parameters={"replicas": 0},
        ),
        cleanup_replicas=2,
    )

    applied = executor.apply(spec)
    executor.cleanup(spec, applied)

    assert calls == [("sandbox", "payment", 0), ("sandbox", "payment", 3)]


def test_partial_apply_failure_rolls_back_and_preserves_first_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, scale_api, calls = _executor(monkeypatch, original_replicas=3)
    target = ResourceRef(
        api_version="apps/v1",
        kind="Deployment",
        name="payment",
        namespace="sandbox",
    )
    spec = _experiment(
        ActionSpec(
            action="kubernetes.scale_deployment",
            target=target,
            parameters={"replicas": 0},
        ),
        ActionSpec(
            action="kubernetes.scale_deployment",
            target=target,
            parameters={"replicas": 1},
        ),
        ActionSpec(
            action="unsupported.action",
            target=target,
        ),
    )

    with pytest.raises(KubernetesAdapterError, match="does not implement"):
        executor.apply(spec)

    assert scale_api.reads == 1
    assert calls == [
        ("sandbox", "payment", 0),
        ("sandbox", "payment", 1),
        ("sandbox", "payment", 3),
    ]


def test_metrics_api_failure_advertises_read_only_prometheus_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MissingMetricsApi:
        def list_namespaced_custom_object(self, **kwargs: object) -> object:
            del kwargs
            raise ApiException(status=404, reason="Not Found")

    tools = object.__new__(KubernetesObservationTools)
    tools._custom = MissingMetricsApi()
    monkeypatch.setattr(tools, "_authorize", lambda *args: None)
    monkeypatch.setattr(tools, "_selector_for_service", lambda *args: "app=checkout")

    observations = tools.inspect_metrics(
        namespace="demo",
        service_id="demo/checkout",
    )

    assert observations[0].data["available"] is False
    assert observations[0].data["fallback"] == "prometheus_query"
    assert observations[0].data["fallback_metrics"] == ["cpu", "memory"]


@pytest.fixture
def workload_tools() -> KubernetesObservationTools:
    docs = []
    deployments = {}
    for service, deployment in [("store", "store-api"), ("billing", "store"), ("admin", "admin")]:
        labels = {"tier": "backend", "app": service}
        docs.extend(
            [
                {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "metadata": {"namespace": "demo", "name": service},
                    "spec": {"selector": labels},
                },
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"namespace": "demo", "name": deployment},
                    "spec": {"template": {"metadata": {"labels": labels}}},
                },
            ]
        )
        deployments[deployment] = SimpleNamespace(
            metadata=SimpleNamespace(name=deployment, labels={"app": "store"}),
            spec=SimpleNamespace(
                replicas=1, template=SimpleNamespace(metadata=SimpleNamespace(labels=labels))
            ),
            status=SimpleNamespace(ready_replicas=1, available_replicas=1, unavailable_replicas=0),
        )
    profile = ManifestProfileBuilder().build_from_documents(
        system_id="demo", environment=EnvironmentKind.LOCAL, documents=docs, source="fixture"
    )
    tools = object.__new__(KubernetesObservationTools)
    tools.package = AgentPackageBuilder().build(
        profile=profile, claims=[], domain="shop", service_ids=["demo/store", "demo/billing"]
    )
    tools._core = Mock()
    tools._apps = Mock()
    tools._apps.read_namespaced_deployment.side_effect = lambda name, namespace: deployments[name]
    return tools


def test_workloads_intersect_service_bindings_with_resource_scope(
    workload_tools: KubernetesObservationTools,
) -> None:
    tools = workload_tools
    skill = next(
        skill for skill in tools.package.operations_skills if skill.service_id == "demo/store"
    )
    skill.workload_refs.append("demo/deployment/admin")
    result = tools.inspect_workloads(namespace="demo", service_id="demo/store")
    assert [item.data["name"] for item in result] == ["store-api"]
    tools._apps.read_namespaced_deployment.assert_called_once_with("store-api", "demo")
    tools._core.read_namespaced_service.assert_not_called()

    tools._apps.reset_mock()
    skill.workload_refs.clear()
    assert tools.inspect_workloads(namespace="demo", service_id="demo/store") == []
    assert not tools._apps.mock_calls


def test_workloads_without_service_use_only_scoped_deployments(
    workload_tools: KubernetesObservationTools,
) -> None:
    tools = workload_tools
    result = tools.inspect_workloads(namespace="demo")
    assert [item.data["name"] for item in result] == ["store", "store-api"]
    tools.package.resource_scope = [
        ResourceRef(kind="StatefulSet", namespace="demo", api_version="apps/v1", name="store"),
        ResourceRef(kind="Deployment", namespace="other", api_version="apps/v1", name="store"),
    ]
    tools._apps.reset_mock()
    assert tools.inspect_workloads(namespace="demo") == []
    assert not tools._apps.mock_calls


def test_legacy_workloads_use_scoped_pod_template_selectors(
    workload_tools: KubernetesObservationTools,
) -> None:
    tools = workload_tools
    tools.package.operations_skills = []
    service = SimpleNamespace(spec=SimpleNamespace(selector={"tier": "backend", "app": "store"}))
    tools._core.read_namespaced_service.return_value = service
    result = tools.inspect_workloads(namespace="demo", service_id="demo/store")
    assert [item.data["name"] for item in result] == ["store-api"]
    assert tools._apps.mock_calls == [
        call.read_namespaced_deployment("store", "demo"),
        call.read_namespaced_deployment("store-api", "demo"),
    ]
    tools._apps.reset_mock()
    service.spec.selector = {}
    assert tools.inspect_workloads(namespace="demo", service_id="demo/store") == []
    assert not tools._apps.mock_calls


def test_workloads_refuse_service_from_another_granted_namespace(
    workload_tools: KubernetesObservationTools,
) -> None:
    tools = workload_tools
    for grant in tools.package.tools:
        grant.namespace_scope.append("other")
    with pytest.raises(ClusterSafetyError, match="outside namespace"):
        tools.inspect_workloads(namespace="other", service_id="demo/store")
    assert not tools._apps.mock_calls
    assert not tools._core.mock_calls
