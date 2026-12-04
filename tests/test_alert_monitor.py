from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sreseed import cluster_cli
from sreseed.console import service as module
from sreseed.console.alert_monitor import AVAILABILITY, HealthSnapshot, classify_availability
from sreseed.console.models import ChatRequest, TaskKind, TaskRequest
from sreseed.console.service import ConsoleError, ConsoleService
from sreseed.discovery import ManifestProfileBuilder
from sreseed.domain import EnvironmentKind, Observation
from sreseed.packages import AgentPackageBuilder
from sreseed.storage import SQLiteRegistry

SERVICE = "demo/payment"
BROKEN = HealthSnapshot({SERVICE}, {SERVICE: "Service demo/payment has no ready endpoints."})
HEALTHY = HealthSnapshot({SERVICE}, {})


def test_snapshot_matches_service_selectors_not_resource_names() -> None:
    obj = SimpleNamespace
    services = [
        obj(metadata=obj(name=name), spec=obj(selector=selector, type=service_type))
        for name, selector, service_type in [
            ("payment", {"app": "payments", "tier": "api"}, "ClusterIP"),
            ("catalog", {"app": "catalog"}, "ClusterIP"),
            ("external", None, "ExternalName"),
        ]
    ]
    deployment = obj(
        metadata=obj(name="backend-v2"),
        spec=obj(replicas=2, template=obj(metadata=obj(labels={"app": "payments", "tier": "api"}))),
        status=obj(available_replicas=1),
    )
    slices = [
        obj(
            metadata=obj(labels={"kubernetes.io/service-name": name}),
            endpoints=[obj(conditions=obj(ready=ready))],
        )
        for name, ready in [("catalog", None), ("payment", False)]
    ]
    snapshot = classify_availability("demo", services, [deployment], slices)
    assert snapshot.observed_services == {SERVICE, "demo/catalog"}
    assert set(snapshot.symptoms) == {SERVICE}
    assert "backend-v2" in snapshot.symptoms[SERVICE]
    assert "1/2" in snapshot.symptoms[SERVICE]
    assert "no ready endpoints" in snapshot.symptoms[SERVICE]


@pytest.fixture
def console(tmp_path, demo_manifest, monkeypatch):
    service = ConsoleService(SQLiteRegistry(tmp_path / "alerts.db"), context="kind-local")
    profile = ManifestProfileBuilder().build(
        system_id="demo", environment=EnvironmentKind.LOCAL, manifest_paths=[Path(demo_manifest)]
    )
    package = AgentPackageBuilder().build(
        profile=profile, claims=[], domain="payment", service_ids=[SERVICE]
    )
    service.registry.save_candidate(service._legislative, package)
    tools = MagicMock()
    tools.inspect_workloads.return_value = [
        Observation(
            tool="kubernetes.read",
            source="kubernetes://demo/deployment/payment",
            summary="No replicas",
            data={"kind": "Deployment", "name": "payment", "desired_replicas": 0},
        )
    ]
    tools.inspect_services.return_value = [
        Observation(
            tool="kubernetes.read",
            source="kubernetes://demo/service/payment",
            summary="No endpoints",
            data={"name": "payment", "ready_endpoints": 0},
        )
    ]
    monkeypatch.setattr(module, "KubernetesObservationTools", lambda *a, **k: tools)
    return service, package, tools


def test_evaluator_can_see_registered_children_without_reports(console, monkeypatch):
    service, package, _ = console
    responder = MagicMock(spec=["respond"])
    responder.respond.return_value = "已读取注册表。"
    monkeypatch.setattr(service, "_chat_responder", responder)
    for context, namespace, visible in [
        ("kind-local", "demo", True),
        ("kind-local", "other", False),
        ("other", "demo", False),
    ]:
        service.chat(
            "judicial", ChatRequest(content="有哪些子 Agent?", context=context, namespace=namespace)
        )
        prompt = responder.respond.call_args.kwargs["system_prompt"]
        assert (f"{SERVICE}: {package.package_id}" in prompt) == visible


def exercise(monkeypatch, package):
    executor = MagicMock()
    executor.running.return_value.__enter__.return_value = SimpleNamespace(
        before_replicas={SERVICE: 2}
    )
    monkeypatch.setattr(module, "KubernetesExperimentExecutor", lambda *a, **k: executor)
    return executor, TaskRequest(
        kind=TaskKind.DRILL,
        context="kind-local",
        namespace="demo",
        deployment="payment",
        package_id=package.package_id,
        replicas=0,
    )


def test_drill_reuses_live_incident_and_runtime_sop(console, monkeypatch):
    service, package, tools = console
    executor, request = exercise(monkeypatch, package)
    monkeypatch.setattr(
        module, "read_availability", MagicMock(side_effect=[BROKEN, BROKEN, HEALTHY])
    )
    service.monitor_alerts("kind-local", "demo")
    live = service.registry.list_reports()[0][1]
    result = service.run_task(request).result
    assert result["alert_id"] == live.alert_id
    assert result["investigation"]["report_id"] == live.report_id
    assert live.sop_steps_completed
    assert result["preexisting_alert"]
    assert "evaluation" not in result
    assert service._latest_replayable_drill("kind-local", "demo") is None
    assert result["restored_replicas"] == 2
    executor.running.return_value.__exit__.assert_called_once()
    assert [call.kwargs["desired"] for call in executor.wait_for_replicas.call_args_list] == [0, 2]
    assert len(service.registry.list_reports()) == 1
    tools.inspect_workloads.assert_called_once_with(namespace="demo", service_id=SERVICE)
    # Recovery closes the old episode; a fresh outage needs fresh evidence.
    monkeypatch.setattr(module, "read_availability", lambda *args: BROKEN)
    service.monitor_alerts("kind-local", "demo")
    assert len(service.registry.list_reports()) == 2


def test_failed_read_is_not_recovery_or_a_new_investigation(console, monkeypatch):
    service, _, tools = console
    monkeypatch.setattr(
        module,
        "read_availability",
        MagicMock(
            side_effect=[
                BROKEN,
                OSError("no connection"),
                HealthSnapshot(set(), {}),
                BROKEN,
            ]
        ),
    )
    service.monitor_alerts("kind-local", "demo")
    with pytest.raises(OSError, match="no connection"):
        service.monitor_alerts("kind-local", "demo")
    service.monitor_alerts("kind-local", "demo")
    service.monitor_alerts("kind-local", "demo")
    assert tools.inspect_workloads.call_count == 1
    report = service.registry.list_reports()[0][1]
    # Handler replay after a crash between report save and dispatch acknowledgement.
    result = service._investigate_alert({"alert_id": report.alert_id})
    assert result["report_id"] == report.report_id
    assert tools.inspect_workloads.call_count == 1


def test_no_cross_context_route(console):
    service, _, tools = console
    result = service._investigate_alert(
        {
            "context": "different",
            "namespace": "demo",
            "service": SERVICE,
            "alert_id": "unrouted",
            "kind": AVAILABILITY,
            "summary": "No ready endpoints",
        }
    )
    assert result is None
    tools.inspect_workloads.assert_not_called()


def test_drill_restores_after_signal_failure(console, monkeypatch):
    service, package, _ = console
    executor, request = exercise(monkeypatch, package)
    monkeypatch.setattr(module, "read_availability", MagicMock(side_effect=OSError("read failed")))
    with pytest.raises(ConsoleError, match="read failed"):
        service.run_task(request)
    executor.running.return_value.__exit__.assert_called_once()
    assert executor.wait_for_replicas.call_args.kwargs["desired"] == 2
    assert not service.registry.list_evaluations()
    assert not service.list_agent_messages(package.package_id)
    assert "read failed" in service.list_agent_messages("legislative")[-1].body


def test_healthy_nonzero_scale_restores_without_an_alert(console, monkeypatch):
    service, package, tools = console
    executor, request = exercise(monkeypatch, package)
    monkeypatch.setattr(module, "read_availability", MagicMock(side_effect=[HEALTHY, HEALTHY]))
    observe = MagicMock(wraps=service.alert_center.observe)
    monkeypatch.setattr(service.alert_center, "observe", observe)
    task = service.run_task(request.model_copy(update={"replicas": 3}))
    assert task.result["restored_replicas"] == 2
    assert not {"alert_id", "investigation", "evaluation"}.intersection(task.result)
    observe.assert_not_called()
    tools.inspect_workloads.assert_not_called()
    assert [call.kwargs["desired"] for call in executor.wait_for_replicas.call_args_list] == [3, 2]
    executor.running.return_value.__exit__.assert_called_once()
    assert not service.list_agent_messages(package.package_id)
    parent = service.list_agent_messages("legislative")
    assert "3 个副本" in parent[0].body
    assert "未触发告警调查" in parent[-1].body


def test_nonzero_scale_with_an_observed_outage_still_investigates(console, monkeypatch):
    service, package, _ = console
    _, request = exercise(monkeypatch, package)
    monkeypatch.setattr(module, "read_availability", MagicMock(side_effect=[BROKEN, HEALTHY]))
    task = service.run_task(request.model_copy(update={"replicas": 3}))
    assert task.result["investigation"]["alert_id"] == task.result["alert_id"]
    assert "evaluation" not in task.result


def test_missing_observation_is_not_a_healthy_nonzero_scale(console, monkeypatch):
    service, package, _ = console
    executor, request = exercise(monkeypatch, package)
    monkeypatch.setattr(module, "read_availability", lambda *args: HealthSnapshot(set(), {}))
    with pytest.raises(ConsoleError, match="no availability observation"):
        service.run_task(request.model_copy(update={"replicas": 3}))
    executor.running.return_value.__exit__.assert_called_once()
    assert executor.wait_for_replicas.call_args.kwargs["desired"] == 2


def test_drill_signal_contains_only_observed_symptoms(console, monkeypatch):
    service, package, _ = console
    _, request = exercise(monkeypatch, package)
    monkeypatch.setattr(
        module, "read_availability", MagicMock(side_effect=[BROKEN, OSError("RBAC denied")])
    )
    run = module.RCAAgent.run
    alerts = []

    def capture(agent, *, alert, package):
        alerts.append(alert)
        return run(agent, alert=alert, package=package)

    monkeypatch.setattr(module.RCAAgent, "run", capture)
    result = service.run_task(request).result
    assert result["evaluation"]["verdict"] == "pass"
    assert result["recovery_observation_error"] == "RBAC denied"
    assert len(alerts) == 1
    assert alerts[0].service_id == SERVICE
    assert alerts[0].description == BROKEN.symptoms[SERVICE]
    assert alerts[0].labels == {}
    assert "drill" not in alerts[0].model_dump_json().lower()
    child = service.list_agent_messages(package.package_id)
    assert [message.report_id for message in child] == [result["investigation"]["report_id"]]
    assert not child[0].task_id
    assert "演练" not in child[0].model_dump_json()
    assert any("故障演练" in m.body for m in service.list_agent_messages("legislative"))
    assert (
        service.list_agent_messages("judicial")[-1].report_id == result["evaluation"]["report_id"]
    )
    assert service.list_tasks()[0]["result"]["experiment_id"] == result["experiment_id"]
    responder = MagicMock(spec=["respond"])
    responder.respond.return_value = "请提供观测。"
    monkeypatch.setattr(service, "_chat_responder", responder)
    service.chat(package.package_id, ChatRequest(content="服务状态如何?"))
    chat_input = responder.respond.call_args.kwargs
    assert chat_input["messages"] == [{"role": "user", "content": "服务状态如何?"}]
    assert result["experiment_id"] not in chat_input["system_prompt"]
    assert "console-drill" not in chat_input["system_prompt"]


def test_cli_exercise_passes_observed_symptoms_not_harness_context(
    console, demo_manifest, tmp_path, monkeypatch
):
    _, _, tools = console
    for read in (tools.inspect_workloads, tools.inspect_services):
        readings = {SERVICE: read.return_value}
        read.side_effect = lambda *, service_id, namespace, data=readings: data.get(service_id, [])
    profile = ManifestProfileBuilder().build(
        system_id="demo-shop", environment=EnvironmentKind.LOCAL, manifest_paths=[demo_manifest]
    )
    discovery = MagicMock()
    discovery.discover.return_value = profile
    executor = MagicMock()
    executor.running.return_value.__enter__.return_value = SimpleNamespace(actions_applied=[])
    monkeypatch.setattr(cluster_cli, "KubernetesDiscoveryAdapter", lambda **kw: discovery)
    monkeypatch.setattr(cluster_cli, "KubernetesExperimentExecutor", lambda *a, **k: executor)
    monkeypatch.setattr(cluster_cli, "KubernetesObservationTools", lambda *a, **k: tools)
    monkeypatch.setattr(cluster_cli, "read_availability", lambda *a: BROKEN)
    run = cluster_cli.RCAAgent.run
    alerts = []

    def capture(agent, *, alert, package):
        assert "e2e" not in package.version
        alerts.append(alert)
        return run(agent, alert=alert, package=package)

    monkeypatch.setattr(cluster_cli.RCAAgent, "run", capture)
    cluster_cli.sandbox_e2e(
        context="kind-local", namespace="demo", database=tmp_path / "cli.db", output_dir=tmp_path
    )
    executor.running.return_value.__exit__.assert_called_once()
    assert len(alerts) == 1
    assert alerts[0].service_id == SERVICE
    assert alerts[0].description == BROKEN.symptoms[SERVICE]
    assert alerts[0].labels == {}
    assert (tmp_path / "evaluation.json").exists()
