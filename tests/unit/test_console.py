from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sreseed.console.app import create_app
from sreseed.console.inspection import summarize_service
from sreseed.console.models import (
    EvaluationScheduleMode,
    EvaluationScheduleRequest,
    TaskKind,
    TaskRecord,
    TaskRequest,
    TaskStatus,
)
from sreseed.console.narratives import child_agent_narrative, inspection_narrative
from sreseed.console.scheduling import (
    ScheduleValidationError,
    canonical_cron_expression,
    next_cron_run,
)
from sreseed.console.service import ConsoleError, ConsoleService
from sreseed.domain import (
    AgentPackage,
    DiagnosticHypothesis,
    InspectionReport,
    InvestigationReport,
    Observation,
    ServiceHealth,
)
from sreseed.storage import SQLiteRegistry


def _service(tmp_path: Path) -> ConsoleService:
    return ConsoleService(SQLiteRegistry(tmp_path / "console.db"))


def test_console_pages_expose_task_controls(tmp_path: Path) -> None:
    with TestClient(create_app(_service(tmp_path))) as client:
        page = client.get("/")
        overview = client.get("/api/overview")
        clusters = client.get("/api/clusters")

    assert page.status_code == 200
    assert "选择集群" in page.text
    assert "一键巡检" in page.text
    assert "一键故障演练" in page.text
    assert "创建子 Agent" in page.text
    assert "立即评测" in page.text
    assert "启动定时评测" in page.text
    assert 'id="schedule-dialog"' in page.text
    assert 'data-schedule-mode="hourly"' in page.text
    assert 'data-schedule-mode="cron"' in page.text
    assert 'id="schedule-timezone"' in page.text
    for kind in ("inspection", "drill", "child_agent", "evaluation"):
        assert f'data-action="{kind}"' in page.text
    roles = {agent["role"] for agent in overview.json()["agents"]}
    assert roles == {"legislative", "judicial"}
    assert clusters.json()["default_context"] == "kind-sreseed"


def test_task_validation_does_not_touch_the_cluster(tmp_path: Path) -> None:
    with TestClient(create_app(_service(tmp_path))) as client:
        response = client.post("/api/tasks", json={"kind": TaskKind.INSPECTION.value})

        assert response.status_code == 400
        assert "child agent" in response.json()["detail"]
        tasks = client.get("/api/tasks").json()
        assert tasks[0]["status"] == "failed"


def test_report_round_trip_and_service_summary(tmp_path: Path) -> None:
    service = _service(tmp_path)
    finding = summarize_service(
        "demo/payment",
        [
            Observation(
                tool="kubernetes.read",
                source="kubernetes://demo/deployment/payment",
                summary="scaled to zero",
                data={"kind": "Deployment", "name": "payment", "desired_replicas": 0},
            )
        ],
    )
    assert finding.status is ServiceHealth.DEGRADED
    narrative = inspection_narrative(
        InspectionReport(
            package_id="pkg_demo",
            namespace="demo",
            findings=[finding],
            summary="inspection found a degraded service",
        )
    )
    assert "1 个服务存在异常" in narrative
    assert "当前状态异常" in narrative

    with pytest.raises(ConsoleError, match="at least one service"):
        service.run_task(TaskRequest(kind=TaskKind.CHILD_AGENT, domain="payment"))
    messages = service.list_agent_messages("legislative")
    assert [message.sender for message in messages] == ["operator", "agent"]
    assert "任务没有执行成功" in messages[-1].body


def test_child_agent_narrative_explains_service_sop() -> None:
    narrative = child_agent_narrative(
        {
            "result": {
                "package": {
                    "domain": "payment",
                    "service_ids": ["demo/payment"],
                    "stage": "candidate",
                    "operations_skills": [
                        {
                            "service_id": "demo/payment",
                            "sop": [
                                {"action": "inspect_workloads"},
                                {"action": "inspect_services"},
                            ],
                        }
                    ],
                }
            }
        }
    )

    assert "payment 子 Agent 已创建" in narrative
    assert "运维 SOP 为 工作负载 → 服务端点" in narrative


def test_evaluation_schedule_supports_cron_and_timezone(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with TestClient(create_app(service)) as client:
        started = client.put(
            "/api/evaluation-schedule",
            json={
                "context": "kind-test",
                "namespace": "demo",
                "schedule_mode": "daily",
                "timezone": "Asia/Shanghai",
                "hour": 9,
                "minute": 30,
                "enabled": True,
            },
        )
        assert started.status_code == 200
        body = started.json()
        assert body["enabled"] is True
        assert body["schedule_mode"] == "daily"
        assert body["cron_expression"] == "30 9 * * *"
        assert body["timezone"] == "Asia/Shanghai"
        assert body["next_run_at"]

        current = client.get("/api/evaluation-schedule", params={"context": "kind-test"})
        assert current.json()["cron_expression"] == "30 9 * * *"
        timezones = client.get("/api/timezones")
        assert "Asia/Shanghai" in timezones.json()["timezones"]

        rejected = client.put(
            "/api/evaluation-schedule",
            json={
                "context": "kind-test",
                "schedule_mode": "cron",
                "timezone": "Asia/Shanghai",
                "cron_expression": "not a cron",
                "enabled": True,
            },
        )
        assert rejected.status_code == 422

        stopped = client.put(
            "/api/evaluation-schedule",
            json={
                "context": "kind-test",
                "schedule_mode": "daily",
                "timezone": "Asia/Shanghai",
                "hour": 9,
                "minute": 30,
                "enabled": False,
            },
        )
        assert stopped.json()["enabled"] is False
        assert service.run_due_evaluations() == []

    service.set_evaluation_schedule(
        EvaluationScheduleRequest(
            context="kind-test",
            namespace="demo",
            schedule_mode=EvaluationScheduleMode.CRON,
            timezone="Asia/Shanghai",
            cron_expression="*/15 * * * *",
            enabled=True,
        )
    )
    stored = service.registry.get_evaluation_schedule("kind-test")
    assert stored is not None
    stored["next_run_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    service.registry.save_evaluation_schedule(stored)
    assert service.run_due_evaluations() == ["skipped"]
    skipped = service.get_evaluation_schedule("kind-test")
    assert skipped.last_status == "skipped"
    assert skipped.last_error == "没有可复评的故障演练报告"
    assert skipped.enabled is True


def test_due_evaluation_replays_latest_scaled_drill(tmp_path: Path) -> None:
    service = _service(tmp_path)
    package = AgentPackage(
        package_id="pkg_payment",
        system_id="demo-shop",
        domain="payment",
        version="0.1.0",
        profile_fingerprint="a" * 64,
        service_ids=["demo/payment"],
        prompt_template="Follow the SOP.",
    )
    observation = Observation(
        observation_id="obs_scale",
        tool="kubernetes.read",
        source="kubernetes://demo/deployment/payment",
        summary="Payment desired replicas are zero.",
    )
    hypothesis = DiagnosticHypothesis(
        hypothesis_id="hyp_payment",
        root_cause_service_id="demo/payment",
        fault_type="deployment_scaled_to_zero",
        confidence=0.99,
        reasoning="The payment Deployment was scaled to zero.",
        evidence_ids=[observation.observation_id],
    )
    report = InvestigationReport(
        report_id="investigation_payment",
        package_id=package.package_id,
        alert_id="alert_payment",
        hypotheses=[hypothesis],
        selected_hypothesis_id=hypothesis.hypothesis_id,
        observations=[observation],
    )
    service.registry.save_candidate(service._legislative, package)
    service.registry.save_report(service._executive, report)
    service.registry.save_task(
        service._human,
        TaskRecord(
            kind=TaskKind.DRILL,
            status=TaskStatus.SUCCEEDED,
            title="故障演练",
            request={
                "namespace": "demo",
                "context": "kind-test",
                "package_id": package.package_id,
                "deployment": "payment",
                "replicas": 0,
            },
            result={"investigation": {"report_id": report.report_id}},
        ),
    )
    service.set_evaluation_schedule(
        EvaluationScheduleRequest(
            context="kind-test",
            namespace="demo",
            schedule_mode=EvaluationScheduleMode.CRON,
            timezone="Asia/Shanghai",
            cron_expression="*/5 * * * *",
            enabled=True,
        )
    )
    stored = service.registry.get_evaluation_schedule("kind-test")
    assert stored is not None
    stored["next_run_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    service.registry.save_evaluation_schedule(stored)

    assert service.run_due_evaluations() == ["succeeded"]
    completed = service.get_evaluation_schedule("kind-test")
    assert completed.last_status == "succeeded"
    assert completed.enabled is True
    tasks = service.list_tasks(limit=10, context="kind-test")
    assert tasks[0]["title"] == "定时评测"
    assert tasks[0]["status"] == "succeeded"


def test_schedule_modes_compute_timezone_aware_next_runs() -> None:
    assert (
        canonical_cron_expression(
            "weekly",
            minute=15,
            hour=10,
            day_of_week=1,
            day_of_month=1,
            custom_expression="",
        )
        == "15 10 * * 1"
    )
    after = datetime(2026, 12, 1, 0, 30, tzinfo=UTC)
    assert next_cron_run("0 9 * * *", "Asia/Shanghai", after) == datetime(
        2026,
        12,
        1,
        1,
        0,
        tzinfo=UTC,
    )
    assert next_cron_run("0 9 * * MON-FRI", "Asia/Shanghai", after) == datetime(
        2026,
        12,
        1,
        1,
        0,
        tzinfo=UTC,
    )
    assert next_cron_run("0 0 */2 * *", "UTC", after) == datetime(
        2026,
        12,
        3,
        0,
        0,
        tzinfo=UTC,
    )
    with pytest.raises(ScheduleValidationError, match="exactly five"):
        next_cron_run("0 9 * *", "Asia/Shanghai", after)
