from types import MappingProxyType

import pytest
from pydantic import ValidationError

from sreseed.control_plane import OnboardingWorkflow
from sreseed.domain import (
    CORE_AGENT_SKILLS,
    EVALUATION_AGENT_SKILL,
    PARENT_AGENT_SKILL,
    CoreAgentSkill,
    CoreToolAccess,
    render_core_agent_skill_prompt,
)
from sreseed.evaluation import DeterministicEvaluator


def test_core_agent_skills_are_fixed_and_cluster_independent() -> None:
    assert isinstance(CORE_AGENT_SKILLS, MappingProxyType)
    assert CORE_AGENT_SKILLS == {
        "judicial": EVALUATION_AGENT_SKILL,
        "legislative": PARENT_AGENT_SKILL,
    }
    assert OnboardingWorkflow.SKILL is PARENT_AGENT_SKILL
    assert DeterministicEvaluator.SKILL is EVALUATION_AGENT_SKILL

    serialized = " ".join(
        [
            PARENT_AGENT_SKILL.model_dump_json(),
            EVALUATION_AGENT_SKILL.model_dump_json(),
        ]
    )
    assert "kind-sreseed" not in serialized
    assert "demo/payment" not in serialized

    with pytest.raises(ValidationError):
        PARENT_AGENT_SKILL.name = "replacement"


@pytest.mark.parametrize(
    "skill",
    [PARENT_AGENT_SKILL, EVALUATION_AGENT_SKILL],
)
def test_core_agent_skill_has_complete_unique_contract(skill: CoreAgentSkill) -> None:
    assert len(skill.responsibilities) >= 3
    assert len(skill.functions) >= 3
    assert len(skill.sop) >= 3
    assert len(skill.permission_boundaries) >= 3
    assert len({tool.tool_id for tool in skill.tools}) == len(skill.tools)
    assert len({step.step_id for step in skill.sop}) == len(skill.sop)


def test_parent_skill_cannot_evaluate_or_write_runtime_resources() -> None:
    assert {tool.access for tool in PARENT_AGENT_SKILL.tools}.isdisjoint(
        {
            CoreToolAccess.DECIDE,
            CoreToolAccess.GATE,
        }
    )
    assert all(tool.tool_id != "kubernetes.write" for tool in PARENT_AGENT_SKILL.tools)
    boundaries = " ".join(PARENT_AGENT_SKILL.permission_boundaries)
    assert "application workloads" in boundaries
    assert "evaluate its own package" in boundaries
    assert "production" not in {tool.tool_id for tool in PARENT_AGENT_SKILL.tools}


def test_evaluation_skill_has_no_cluster_or_production_approval_tool() -> None:
    tool_ids = {tool.tool_id for tool in EVALUATION_AGENT_SKILL.tools}
    assert all(not tool_id.startswith("kubernetes.") for tool_id in tool_ids)
    assert "production.approve" not in tool_ids
    boundaries = " ".join(EVALUATION_AGENT_SKILL.permission_boundaries)
    assert "live cluster" in boundaries
    assert "scenario truth" in boundaries
    assert "production promotion" in boundaries


@pytest.mark.parametrize(
    "skill",
    [PARENT_AGENT_SKILL, EVALUATION_AGENT_SKILL],
)
def test_core_skill_prompt_contains_full_role_contract(skill: CoreAgentSkill) -> None:
    prompt = render_core_agent_skill_prompt(skill)

    assert "Responsibilities:" in prompt
    assert "Functions:" in prompt
    assert "Available tools:" in prompt
    assert "Required SOP:" in prompt
    assert "Permission boundaries:" in prompt
    assert "Response guidelines:" in prompt
