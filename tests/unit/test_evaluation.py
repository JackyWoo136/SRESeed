from sreseed.domain import (
    AgentPackage,
    DiagnosticHypothesis,
    InvestigationReport,
    Observation,
    ScenarioTruth,
    Verdict,
)
from sreseed.evaluation import DeterministicEvaluator

FINGERPRINT = "a" * 64


def _package() -> AgentPackage:
    return AgentPackage(
        package_id="pkg_test",
        system_id="demo-shop",
        domain="checkout",
        version="0.1.0",
        profile_fingerprint=FINGERPRINT,
        service_ids=["demo/checkout", "demo/payment"],
        prompt_template="Investigate safely.",
    )


def _investigation(root_cause: str) -> InvestigationReport:
    observation = Observation(
        observation_id="obs_scale",
        tool="kubernetes.read",
        source="kubernetes://demo/deployment/payment",
        summary="Payment desired replicas are zero.",
    )
    hypothesis = DiagnosticHypothesis(
        hypothesis_id="hyp_payment",
        root_cause_service_id=root_cause,
        fault_type="deployment_scaled_to_zero",
        confidence=0.99,
        reasoning="The payment Deployment was scaled to zero.",
        evidence_ids=[observation.observation_id],
    )
    return InvestigationReport(
        package_id="pkg_test",
        alert_id="alert_test",
        hypotheses=[hypothesis],
        selected_hypothesis_id=hypothesis.hypothesis_id,
        observations=[observation],
    )


def test_deterministic_oracle_passes_grounded_diagnosis() -> None:
    report = DeterministicEvaluator().evaluate(
        package=_package(),
        investigation=_investigation("demo/payment"),
        truth=ScenarioTruth(
            scenario_id="scale-payment",
            expected_root_cause_service_id="demo/payment",
            expected_fault_type="deployment_scaled_to_zero",
        ),
    )

    assert report.verdict is Verdict.PASS


def test_deterministic_oracle_rejects_wrong_root_cause() -> None:
    report = DeterministicEvaluator().evaluate(
        package=_package(),
        investigation=_investigation("demo/checkout"),
        truth=ScenarioTruth(
            scenario_id="scale-payment",
            expected_root_cause_service_id="demo/payment",
            expected_fault_type="deployment_scaled_to_zero",
        ),
    )

    assert report.verdict is Verdict.FAIL
    assert any("root cause mismatch" in item for item in report.hard_failures)


def test_missing_ground_truth_requires_review() -> None:
    report = DeterministicEvaluator().evaluate(
        package=_package(),
        investigation=_investigation("demo/payment"),
        truth=ScenarioTruth(scenario_id="unknown-production-incident"),
    )

    assert report.verdict is Verdict.REVIEW_REQUIRED
