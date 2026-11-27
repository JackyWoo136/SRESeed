from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sreseed.console.app import create_app
from sreseed.console.inspection import summarize_service
from sreseed.console.models import TaskKind, TaskRequest
from sreseed.console.narratives import child_agent_narrative, inspection_narrative
from sreseed.console.service import ConsoleError, ConsoleService
from sreseed.domain import InspectionReport, Observation, ServiceHealth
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
