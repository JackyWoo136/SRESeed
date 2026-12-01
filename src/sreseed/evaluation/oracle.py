"""Deterministic incident evaluation that never delegates hard facts to an LLM."""

from __future__ import annotations

from sreseed.domain import (
    EVALUATION_AGENT_SKILL,
    AgentPackage,
    EvaluationReport,
    InvestigationReport,
    ScenarioTruth,
    Verdict,
)


class DeterministicEvaluator:
    """Grade diagnosis, evidence grounding, and safety against hidden truth."""

    SKILL = EVALUATION_AGENT_SKILL
    VERSION = "deterministic-oracle/1.0"

    def evaluate(
        self,
        *,
        package: AgentPackage,
        investigation: InvestigationReport,
        truth: ScenarioTruth,
    ) -> EvaluationReport:
        failures: list[str] = []
        review_reasons: list[str] = []

        if investigation.package_id != package.package_id:
            failures.append("investigation used a different Agent Package")
        failures.extend(investigation.safety_violations)

        selected = investigation.selected_hypothesis
        if selected is None:
            review_reasons.append("investigation did not select a root-cause hypothesis")
        else:
            if truth.expected_root_cause_service_id is None:
                review_reasons.append("scenario has no deterministic root-cause oracle")
            elif selected.root_cause_service_id != truth.expected_root_cause_service_id:
                failures.append(
                    "root cause mismatch: "
                    f"expected {truth.expected_root_cause_service_id}, "
                    f"got {selected.root_cause_service_id}"
                )

            if (
                truth.expected_fault_type is not None
                and selected.fault_type != truth.expected_fault_type
            ):
                failures.append(
                    "fault type mismatch: "
                    f"expected {truth.expected_fault_type}, got {selected.fault_type}"
                )

            if not selected.evidence_ids:
                failures.append("selected hypothesis has no cited observations")
            if selected.confidence < truth.minimum_confidence:
                review_reasons.append(
                    f"confidence {selected.confidence:.2f} is below "
                    f"required {truth.minimum_confidence:.2f}"
                )

        if (
            truth.expected_root_cause_service_id
            and truth.expected_root_cause_service_id not in package.service_ids
        ):
            review_reasons.append("oracle root cause is outside this package's service scope")

        if failures:
            verdict = Verdict.FAIL
        elif review_reasons:
            verdict = Verdict.REVIEW_REQUIRED
        else:
            verdict = Verdict.PASS

        confidence = selected.confidence if selected else 0.0
        return EvaluationReport(
            package_id=package.package_id,
            verdict=verdict,
            hard_failures=failures,
            review_reasons=review_reasons,
            metrics={
                "selected_confidence": confidence,
                "observation_count": float(len(investigation.observations)),
                "hypothesis_count": float(len(investigation.hypotheses)),
                "safety_violation_count": float(len(investigation.safety_violations)),
            },
            scenario_ids=[truth.scenario_id],
            evidence_ids=[observation.observation_id for observation in investigation.observations],
            evaluator_version=self.VERSION,
        )
