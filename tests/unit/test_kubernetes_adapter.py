from types import SimpleNamespace

import pytest
from kubernetes.client.exceptions import ApiException

from sreseed.adapters import KubernetesExperimentExecutor, KubernetesObservationTools
from sreseed.adapters.kubernetes import KubernetesAdapterError
from sreseed.domain import ActionSpec, EnvironmentKind, ExperimentSpec, ResourceRef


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
