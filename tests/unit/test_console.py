import json
import sqlite3
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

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
    InvestigationAction,
    InvestigationReport,
    Observation,
    OperationsSkill,
    OperationsSOPStep,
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
    assert "定时感知服务" in page.text
    assert "定时巡检" in page.text
    assert "定时评测" in page.text
    assert 'id="schedule-dialog"' in page.text
    assert 'id="report-dialog"' in page.text
    assert 'id="report-body"' in page.text
    assert 'id="task-list"' in page.text
    assert 'id="chat-input"' in page.text
    assert 'id="chat-send"' in page.text
    assert 'id="new-conversation"' in page.text
    assert 'id="history-toggle"' in page.text
    assert 'id="conversation-history"' in page.text
    assert 'class="conversation-rail"' in page.text
    assert 'class="chat-workspace"' in page.text
    assert page.text.index('class="conversation-rail"') < page.text.index('class="chat-workspace"')
    assert "function conversationGroupLabel" in page.text
    assert "state.conversations[0]?.conversation_id" not in page.text
    assert "function renderMarkdown" in page.text
    assert "function renderExecutionTrace" in page.text
    assert "function openTaskReport" in page.text
    assert "async function refreshServices" in page.text
    assert 'agent?.role === "legislative" && creatableCount > 0' in page.text
    assert "data-report-task-id" in page.text
    assert "function streamApi" in page.text
    assert 'class="execution-trace' in page.text
    assert 'class="bubble markdown-body"' in page.text
    assert 'addEventListener("compositionstart"' in page.text
    assert "event.isComposing" in page.text
    assert 'data-schedule-mode="hourly"' in page.text
    assert 'data-schedule-mode="cron"' in page.text
    assert 'id="schedule-timezone"' in page.text
    for kind in ("inspection", "drill", "child_agent", "evaluation"):
        assert f'data-action="{kind}"' in page.text
    agents = overview.json()["agents"]
    roles = {agent["role"] for agent in agents}
    assert roles == {"legislative", "judicial"}
    assert {agent["skill_ids"][0] for agent in agents} == {
        "core.evaluator.deterministic",
        "core.parent.onboarding",
    }
    assert clusters.json()["default_context"] == "kind-sreseed"


def test_task_validation_does_not_touch_the_cluster(tmp_path: Path) -> None:
    with TestClient(create_app(_service(tmp_path))) as client:
        response = client.post("/api/tasks", json={"kind": TaskKind.INSPECTION.value})

        assert response.status_code == 200
        task = response.json()
        assert task["status"] == "running"
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and task["status"] == "running":
            time.sleep(0.02)
            task = client.get("/api/tasks").json()[0]
        assert task["status"] == "failed"
        assert "child agent" in task["error"]


def test_started_task_stays_visible_until_the_agent_finishes(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    started, release = Event(), Event()

    def dispatch(request: TaskRequest, context: str) -> dict[str, str]:
        del request, context
        started.set()
        assert release.wait(3)
        return {"ok": True}

    monkeypatch.setattr(service, "_dispatch", dispatch)
    record = service.start_task(TaskRequest(kind=TaskKind.INSPECTION, package_id="pkg"))
    assert started.wait(1)
    assert service.list_tasks()[0]["status"] == "running"
    release.set()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and service.list_tasks()[0]["status"] == "running":
        time.sleep(0.02)
    finished = service.list_tasks()[0]
    assert finished["task_id"] == record.task_id
    assert finished["status"] == "succeeded"
    assert finished["result"] == {"ok": True}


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


def test_child_agent_chat_uses_its_skill_and_persists_messages(tmp_path: Path) -> None:
    class StubChatResponder:
        def __init__(self) -> None:
            self.system_prompt = ""
            self.messages: list[dict[str, str]] = []

        def respond(
            self,
            *,
            system_prompt: str,
            messages: Sequence[dict[str, str]],
        ) -> str:
            self.system_prompt = system_prompt
            self.messages = list(messages)
            return "先按 payment 的只读 SOP 检查工作负载, 再检查服务端点。"

    responder = StubChatResponder()
    service = ConsoleService(
        SQLiteRegistry(tmp_path / "console.db"),
        chat_responder=responder,
    )
    fingerprint = "a" * 64
    skill = OperationsSkill(
        skill_id="skill_payment",
        service_id="demo/payment",
        name="payment operations",
        profile_fingerprint=fingerprint,
        purpose="Investigate payment availability without changing resources.",
        sop=[
            OperationsSOPStep(
                step_id="workloads",
                action=InvestigationAction.INSPECT_WORKLOADS,
                instruction="Inspect desired and ready replicas.",
                required_evidence=["desired replicas", "ready replicas"],
            )
        ],
        completion_criteria=["Workload health is supported by evidence."],
        escalation_conditions=["The evidence is incomplete."],
        safety_constraints=["Read-only investigation only."],
    )
    package = AgentPackage(
        package_id="pkg_chat_payment",
        system_id="demo-shop",
        domain="payment",
        version="0.1.0",
        profile_fingerprint=fingerprint,
        service_ids=["demo/payment"],
        prompt_template="Follow the payment SOP and cite evidence.",
        skills=["evidence-grounded-rca"],
        operations_skills=[skill],
    )
    service.registry.save_candidate(service._legislative, package)

    with TestClient(create_app(service)) as client:
        response = client.post(
            f"/api/agents/{package.package_id}/chat",
            json={"content": "payment 现在不可用, 应该先看什么?"},
        )
        history = client.get(f"/api/agents/{package.package_id}/chat")
        child_prompt = responder.system_prompt
        parent_response = client.post(
            "/api/agents/legislative/chat",
            json={"content": "你负责什么?"},
        )
        parent_prompt = responder.system_prompt
        evaluator_response = client.post(
            "/api/agents/judicial/chat",
            json={"content": "你负责什么?"},
        )
        evaluator_prompt = responder.system_prompt

    assert response.status_code == 200
    assert parent_response.status_code == 200
    assert evaluator_response.status_code == 200
    assert response.json()["sender"] == "agent"
    assert history.status_code == 200
    assert [item["sender"] for item in history.json()] == ["operator", "agent"]
    assert "demo/payment" in child_prompt
    assert "INSPECT_WORKLOADS".lower() in child_prompt.lower()
    assert "只读" in child_prompt
    assert "不得虚构本控制台存在" in child_prompt
    assert "core.parent.onboarding" in parent_prompt
    assert "系统发现" in parent_prompt
    assert "May not evaluate its own package" in parent_prompt
    assert "core.evaluator.deterministic" in evaluator_prompt
    assert "deterministic Oracle" in evaluator_prompt
    assert "隐藏场景真值不会注入聊天" in evaluator_prompt


def test_chat_supports_multiple_isolated_conversations(tmp_path: Path) -> None:
    class StubChatResponder:
        def __init__(self) -> None:
            self.requests: list[list[dict[str, str]]] = []

        def respond(
            self,
            *,
            system_prompt: str,
            messages: Sequence[dict[str, str]],
        ) -> str:
            del system_prompt
            self.requests.append(list(messages))
            return f"收到: {messages[-1]['content']}"

    responder = StubChatResponder()
    service = ConsoleService(
        SQLiteRegistry(tmp_path / "console.db"),
        chat_responder=responder,
    )

    with TestClient(create_app(service)) as client:
        first_response = client.post(
            "/api/agents/legislative/chat",
            json={"content": "第一个会话的问题"},
        )
        first_conversation_id = first_response.json()["conversation_id"]

        created = client.post(
            "/api/agents/legislative/conversations",
            json={"title": "新对话"},
        )
        second_conversation_id = created.json()["conversation_id"]
        second_response = client.post(
            "/api/agents/legislative/chat",
            json={
                "conversation_id": second_conversation_id,
                "content": "第二个会话的问题",
            },
        )

        conversations = client.get("/api/agents/legislative/conversations").json()
        first_history = client.get(
            "/api/agents/legislative/chat",
            params={"conversation_id": first_conversation_id},
        ).json()
        second_history = client.get(
            "/api/agents/legislative/chat",
            params={"conversation_id": second_conversation_id},
        ).json()
        rejected = client.get(
            "/api/agents/judicial/chat",
            params={"conversation_id": second_conversation_id},
        )

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert [item["title"] for item in conversations] == [
        "第二个会话的问题",
        "第一个会话的问题",
    ]
    assert [item["message_count"] for item in conversations] == [2, 2]
    assert {item["conversation_id"] for item in first_history} == {first_conversation_id}
    assert {item["conversation_id"] for item in second_history} == {second_conversation_id}
    assert [item["content"] for item in first_history] == [
        "第一个会话的问题",
        "收到: 第一个会话的问题",
    ]
    assert [item["content"] for item in second_history] == [
        "第二个会话的问题",
        "收到: 第二个会话的问题",
    ]
    assert [len(request) for request in responder.requests] == [1, 1]
    assert rejected.status_code == 400
    assert "does not belong" in rejected.json()["detail"]


def test_registry_migrates_existing_chat_history_to_a_conversation(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy.db"
    message = {
        "message_id": "chat_legacy",
        "context": "kind-legacy",
        "agent_id": "legislative",
        "sender": "operator",
        "content": "已有消息",
        "created_at": datetime.now(UTC).isoformat(),
    }
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE chat_messages (
                message_id TEXT PRIMARY KEY,
                context TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO chat_messages
                (message_id, context, agent_id, sender, created_at, payload)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                message["message_id"],
                message["context"],
                message["agent_id"],
                message["sender"],
                message["created_at"],
                json.dumps(message, ensure_ascii=False),
            ),
        )

    registry = SQLiteRegistry(database)
    conversations = registry.list_chat_conversations(
        context="kind-legacy",
        agent_id="legislative",
    )
    migrated = conversations[0]
    history = registry.list_chat_messages(
        context="kind-legacy",
        agent_id="legislative",
        conversation_id=migrated["conversation_id"],
    )

    assert migrated["title"] == "历史对话"
    assert migrated["message_count"] == 1
    assert history[0]["content"] == "已有消息"
    assert history[0]["conversation_id"] == migrated["conversation_id"]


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
        parent_schedule = client.get(
            "/api/agent-schedule",
            params={"context": "kind-test", "agent_id": "legislative"},
        )
        assert parent_schedule.status_code == 200
        assert parent_schedule.json()["task_kind"] == "service_discovery"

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


def test_parent_schedule_runs_service_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(
        service,
        "_sense_services",
        lambda request, context: {
            "services": ["demo/catalog", "demo/payment"],
            "new_services": ["demo/catalog"],
            "packages": [],
        },
    )
    schedule = service.set_agent_schedule(
        EvaluationScheduleRequest(
            context=service.context,
            agent_id="legislative",
            namespace="demo",
            schedule_mode=EvaluationScheduleMode.CRON,
            timezone="Asia/Shanghai",
            cron_expression="*/5 * * * *",
            enabled=True,
        )
    )
    assert schedule.task_kind.value == "service_discovery"
    stored = schedule.model_copy(update={"next_run_at": datetime.now(UTC) - timedelta(minutes=1)})
    service.registry.save_agent_schedule(stored.model_dump(mode="json"))

    assert service.run_due_schedules() == ["succeeded"]
    task = service.list_tasks(limit=10, context=service.context)[0]
    assert task["kind"] == "service_discovery"
    assert task["title"] == "定时感知服务"
    assert task["request"]["scheduled"] is True


def test_child_schedule_runs_read_only_inspection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    package = AgentPackage(
        package_id="pkg_scheduled_payment",
        system_id="demo-shop",
        domain="payment",
        version="0.1.0",
        profile_fingerprint="a" * 64,
        service_ids=["demo/payment"],
        prompt_template="Follow the SOP.",
    )
    service.registry.save_candidate(service._legislative, package)
    monkeypatch.setattr(
        service,
        "_inspect",
        lambda request, context: {"report": {"report_id": "inspection_scheduled"}},
    )
    schedule = service.set_agent_schedule(
        EvaluationScheduleRequest(
            context=service.context,
            agent_id=package.package_id,
            namespace="demo",
            schedule_mode=EvaluationScheduleMode.CRON,
            timezone="Asia/Shanghai",
            cron_expression="*/5 * * * *",
            enabled=True,
        )
    )
    assert schedule.task_kind.value == "inspection"
    service.registry.save_agent_schedule(
        schedule.model_copy(
            update={"next_run_at": datetime.now(UTC) - timedelta(minutes=1)}
        ).model_dump(mode="json")
    )

    assert service.run_due_schedules() == ["succeeded"]
    task = service.list_tasks(limit=10, context=service.context)[0]
    assert task["kind"] == "inspection"
    assert task["title"] == "定时巡检"
    assert task["request"]["package_id"] == package.package_id
    assert task["request"]["scheduled"] is True


def test_due_evaluation_replays_latest_scaled_drill(tmp_path: Path, monkeypatch) -> None:
    calls = []

    def model_review(self, *, system_prompt, content):
        calls.append(json.loads(content)["report_id"])
        return (
            '{"assessment":"supported","explanation":"obs_scale supports zero replicas."}',
            "test",
            "reply-test",
        )

    monkeypatch.setattr("sreseed.console.chat.DeepSeekChatResponder.respond_json", model_review)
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
    assert calls == [report.report_id]
    assert tasks[0]["result"]["evaluation"]["model_review"]["completion_id"] == "reply-test"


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
