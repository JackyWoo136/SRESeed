import json
from pathlib import Path

import pytest

from sreseed.console.task_agent import INVESTIGATION_SYSTEM, PARENT_SYSTEM, parse_model_json


@pytest.fixture(autouse=True)
def offline_task_model(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Keep task agents offline unless a test replaces the responder itself."""

    if request.node.get_closest_marker("e2e"):
        return

    def respond(self: object, *, system_prompt: str, messages: list[dict[str, object]]) -> str:
        del self
        content = messages[-1]["content"]
        if system_prompt == INVESTIGATION_SYSTEM:
            payload = parse_model_json(str(content))
            completed = payload["completed_steps"]
            action = ("inspect_workloads", "inspect_services", "finish")[min(len(completed), 2)]
            return json.dumps(
                {
                    "action": action,
                    "namespace": payload["namespaces"][0],
                    "service_id": payload["alert"].get("service_id"),
                    "rationale": "根据已有观测选择下一步。",
                },
                ensure_ascii=False,
            )
        if system_prompt == PARENT_SYSTEM:
            payload = parse_model_json(str(content))
            return json.dumps(
                {
                    "services": payload["candidates"],
                    "rationale": "这些服务需要独立的只读子 Agent。",
                },
                ensure_ascii=False,
            )
        return "已根据实时观测完成判断。"

    monkeypatch.setattr("sreseed.console.chat.DeepSeekChatResponder.respond", respond)


@pytest.fixture
def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture
def demo_manifest(project_root: Path) -> Path:
    return project_root / "examples" / "demo" / "kubernetes.yaml"
