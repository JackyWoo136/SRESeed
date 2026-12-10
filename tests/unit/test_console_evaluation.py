import json
import time
from io import BytesIO
from urllib.error import URLError

import pytest
from fastapi.testclient import TestClient

from sreseed.console.app import create_app
from sreseed.console.service import ConsoleService
from sreseed.domain import AgentPackage, DiagnosticHypothesis, InvestigationReport, Observation
from sreseed.storage import SQLiteRegistry


@pytest.mark.parametrize(
    ("assessment", "expected_cause", "expected"),
    [
        ("supported", "demo/pay", "pass"),
        ("needs_review", "demo/pay", "review_required"),
        ("supported", "demo/cart", "fail"),
        ("invalid JSON", "demo/pay", None),
        ("unreachable", "demo/pay", None),
    ],
)
def test_evaluate_button_posts_to_model_and_waits_for_valid_response(
    tmp_path, monkeypatch, assessment, expected_cause, expected
):
    service = ConsoleService(SQLiteRegistry(tmp_path / "console.db"))
    package = AgentPackage(
        system_id="demo",
        domain="pay",
        version="1.0.0",
        profile_fingerprint="a" * 64,
        service_ids=["demo/pay"],
        prompt_template="Investigate.",
    )
    obs = Observation(
        tool="kubernetes.read",
        source="kubernetes://demo/pay",
        summary="Zero desired replicas.",
        data={"logs": "private-raw-log"},
    )
    hypothesis = DiagnosticHypothesis(
        root_cause_service_id="demo/pay",
        fault_type="scale",
        confidence=0.99,
        reasoning="No desired replicas.",
        evidence_ids=[obs.observation_id],
    )
    report = InvestigationReport(
        package_id=package.package_id,
        alert_id="alert",
        hypotheses=[hypothesis],
        observations=[obs],
        selected_hypothesis_id=hypothesis.hypothesis_id,
    )
    service.registry.save_candidate(service._legislative, package)
    service.registry.save_report(service._executive, report)
    requests = []

    def endpoint(request, *, timeout):
        requests.append(request)
        if assessment == "unreachable":
            raise URLError("unavailable")
        content = json.dumps({"assessment": assessment, "explanation": "Checked replica counts."})
        if assessment == "invalid JSON":
            content = "not valid json"
        return BytesIO(
            json.dumps(
                {
                    "id": "completion-1",
                    "model": "actual-model",
                    "choices": [{"message": {"content": content}}],
                }
            ).encode()
        )

    monkeypatch.setattr("sreseed.console.chat.resolve_llm_api_key", lambda: "test-key")
    monkeypatch.setattr("sreseed.console.chat.urlopen", endpoint)
    client = TestClient(create_app(service))
    response = client.post(
        "/api/tasks",
        json={
            "kind": "evaluation",
            "package_id": package.package_id,
            "report_id": report.report_id,
            "expected_root_cause_service_id": expected_cause,
            "expected_fault_type": "scale",
        },
    )
    assert response.status_code == 200
    task = response.json()
    assert task["status"] == "running"
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and task["status"] == "running":
        time.sleep(0.02)
        task = next(
            item for item in client.get("/api/tasks").json() if item["task_id"] == task["task_id"]
        )
    assert len(requests) == 1
    assert requests[0].method == "POST"
    payload = json.loads(requests[0].data)
    assert payload["response_format"] == {"type": "json_object"}
    prompt = payload["messages"][-1]["content"]
    assert obs.observation_id in prompt and "private-raw-log" not in prompt
    if expected is None:
        assert task["status"] == "failed"
        assert not service.registry.list_evaluations()
    else:
        result = task["result"]["evaluation"]
        assert result["verdict"] == expected
        assert result["model_review"]["completion_id"] == "completion-1"
        stored = client.get("/api/reports/" + result["report_id"]).json()
        assert "actual-model" in stored["natural_language"]
        assert stored["payload"]["model_review"] == result["model_review"]
