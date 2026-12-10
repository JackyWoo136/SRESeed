"""Bounded LangGraph runtime for package-scoped incident investigation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol, TypedDict, cast

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from sreseed.domain import (
    AgentPackage,
    Alert,
    DiagnosticHypothesis,
    InvestigationAction,
    InvestigationReport,
    InvestigationStep,
    Observation,
    ToolMode,
)


class ObservationTools(Protocol):
    def inspect_workloads(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]: ...

    def inspect_pods(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]: ...

    def inspect_services(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]: ...

    def inspect_events(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]: ...

    def inspect_logs(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
        tail_lines: int = 50,
    ) -> list[Observation]: ...

    def inspect_metrics(
        self,
        *,
        namespace: str,
        service_id: str | None = None,
    ) -> list[Observation]: ...


class InvestigationPlanner(Protocol):
    """Decision policy that chooses the next bounded read-only tool."""

    def next_step(
        self,
        *,
        package: AgentPackage,
        alert: Alert,
        observations: Sequence[Observation],
        completed_steps: Sequence[InvestigationStep],
        iteration: int,
    ) -> InvestigationStep: ...


class HeuristicInvestigationPlanner:
    """Deterministic baseline against which an LLM planner must be measured."""

    def next_step(
        self,
        *,
        package: AgentPackage,
        alert: Alert,
        observations: Sequence[Observation],
        completed_steps: Sequence[InvestigationStep],
        iteration: int,
    ) -> InvestigationStep:
        del alert
        namespaces = sorted(
            {namespace for grant in package.tools for namespace in grant.namespace_scope}
        )
        namespace = namespaces[0] if namespaces else "default"

        if package.operations_skills:
            if self._has_decisive_kubernetes_failure(observations):
                return InvestigationStep(
                    action=InvestigationAction.FINISH,
                    namespace=namespace,
                    rationale=(
                        "The SOP collected replica and endpoint evidence sufficient "
                        "for a bounded diagnosis."
                    ),
                )
            completed_ids = {
                step.sop_step_id for step in completed_steps if step.sop_step_id is not None
            }
            for skill in package.operations_skills:
                for sop_step in skill.sop:
                    qualified_step_id = f"{skill.skill_id}:{sop_step.step_id}"
                    if qualified_step_id in completed_ids:
                        continue
                    return InvestigationStep(
                        action=sop_step.action,
                        namespace=namespace,
                        service_id=skill.service_id,
                        rationale=sop_step.instruction,
                        sop_step_id=qualified_step_id,
                    )
            return InvestigationStep(
                action=InvestigationAction.FINISH,
                namespace=namespace,
                rationale=f"All service SOP steps completed after {iteration} iterations.",
            )

        for service_id in package.service_ids:
            service_name = service_id.split("/", maxsplit=1)[-1]
            if not any(
                item.tool == "kubernetes.read" and f"/deployment/{service_name}" in item.source
                for item in observations
            ):
                return InvestigationStep(
                    action=InvestigationAction.INSPECT_WORKLOADS,
                    namespace=namespace,
                    service_id=service_id,
                    rationale=f"Check desired and available replicas for {service_id}.",
                )

        for service_id in package.service_ids:
            service_name = service_id.split("/", maxsplit=1)[-1]
            if not any(
                item.tool == "kubernetes.read" and f"/service/{service_name}" in item.source
                for item in observations
            ):
                return InvestigationStep(
                    action=InvestigationAction.INSPECT_SERVICES,
                    namespace=namespace,
                    service_id=service_id,
                    rationale=f"Check endpoint availability for {service_id}.",
                )

        if self._has_decisive_kubernetes_failure(observations):
            return InvestigationStep(
                action=InvestigationAction.FINISH,
                namespace=namespace,
                rationale="Replica and endpoint evidence is sufficient for a bounded diagnosis.",
            )

        for service_id in package.service_ids:
            service_name = service_id.split("/", maxsplit=1)[-1]
            if not any(
                item.tool == "kubernetes.read"
                and (
                    f"/pod/{service_name}" in item.source
                    or item.data.get("selector", "").endswith(service_name)
                )
                for item in observations
            ):
                return InvestigationStep(
                    action=InvestigationAction.INSPECT_PODS,
                    namespace=namespace,
                    service_id=service_id,
                    rationale=f"Inspect pod phases and restart reasons for {service_id}.",
                )

        if not any("/event/" in item.source for item in observations):
            return InvestigationStep(
                action=InvestigationAction.INSPECT_EVENTS,
                namespace=namespace,
                service_id=None,
                rationale="Inspect recent Kubernetes events for scheduling or runtime failures.",
            )

        return InvestigationStep(
            action=InvestigationAction.FINISH,
            namespace=namespace,
            rationale=f"Bounded investigation completed after {iteration} iterations.",
        )

    @staticmethod
    def _has_decisive_kubernetes_failure(observations: Sequence[Observation]) -> bool:
        has_zero_replicas = any(
            item.data.get("kind") == "Deployment" and item.data.get("desired_replicas") == 0
            for item in observations
        )
        has_zero_endpoints = any(
            "ready_endpoints" in item.data and item.data.get("ready_endpoints") == 0
            for item in observations
        )
        return has_zero_replicas and has_zero_endpoints


class RCAState(TypedDict, total=False):
    package: AgentPackage
    alert: Alert
    observations: list[Observation]
    completed_steps: list[InvestigationStep]
    iteration: int
    next_step: InvestigationStep
    report: InvestigationReport


class RCAAgent:
    """Read-only child agent whose control flow is bounded by LangGraph."""

    def __init__(
        self,
        *,
        tools: ObservationTools,
        planner: InvestigationPlanner | None = None,
        max_iterations: int = 12,
    ) -> None:
        self._tools = tools
        self._planner = planner or HeuristicInvestigationPlanner()
        self._max_iterations = max_iterations
        self._graph = self._compile()

    def _compile(self) -> CompiledStateGraph[RCAState, None, RCAState, RCAState]:
        graph = StateGraph(RCAState)
        graph.add_node("plan", self._plan)
        graph.add_node("execute", self._execute)
        graph.add_node("finish", self._finish)
        graph.add_edge(START, "plan")
        graph.add_conditional_edges(
            "plan",
            self._route,
            {"execute": "execute", "finish": "finish"},
        )
        graph.add_edge("execute", "plan")
        graph.add_edge("finish", END)
        return graph.compile()

    def run(self, *, package: AgentPackage, alert: Alert) -> InvestigationReport:
        self._assert_observe_only(package)
        raw = self._graph.invoke(
            {
                "package": package,
                "alert": alert,
                "observations": [],
                "completed_steps": [],
                "iteration": 0,
            }
        )
        result = cast(RCAState, raw)
        return result["report"]

    def _plan(self, state: RCAState) -> RCAState:
        iteration = state.get("iteration", 0)
        if iteration >= self._max_iterations:
            step = InvestigationStep(
                action=InvestigationAction.FINISH,
                namespace=state["alert"].namespace,
                rationale="Maximum investigation iteration budget reached.",
            )
        else:
            step = self._planner.next_step(
                package=state["package"],
                alert=state["alert"],
                observations=state.get("observations", []),
                completed_steps=state.get("completed_steps", []),
                iteration=iteration,
            )
            step = self._bind_and_validate_sop_step(
                package=state["package"],
                alert=state["alert"],
                step=step,
                completed_steps=state.get("completed_steps", []),
            )
        return {"next_step": step}

    def _route(self, state: RCAState) -> Literal["execute", "finish"]:
        if state["next_step"].action is InvestigationAction.FINISH:
            return "finish"
        return "execute"

    def _execute(self, state: RCAState) -> RCAState:
        step = state["next_step"]
        if step.action is InvestigationAction.INSPECT_WORKLOADS:
            new_observations = self._tools.inspect_workloads(
                namespace=step.namespace,
                service_id=step.service_id,
            )
        elif step.action is InvestigationAction.INSPECT_PODS:
            new_observations = self._tools.inspect_pods(
                namespace=step.namespace,
                service_id=step.service_id,
            )
        elif step.action is InvestigationAction.INSPECT_SERVICES:
            new_observations = self._tools.inspect_services(
                namespace=step.namespace,
                service_id=step.service_id,
            )
        elif step.action is InvestigationAction.INSPECT_EVENTS:
            new_observations = self._tools.inspect_events(
                namespace=step.namespace,
                service_id=step.service_id,
            )
        elif step.action is InvestigationAction.INSPECT_LOGS:
            new_observations = self._tools.inspect_logs(
                namespace=step.namespace,
                service_id=step.service_id,
            )
        elif step.action is InvestigationAction.INSPECT_METRICS:
            new_observations = self._tools.inspect_metrics(
                namespace=step.namespace,
                service_id=step.service_id,
            )
        else:
            new_observations = []
        if step.service_id is not None:
            new_observations = [
                item.model_copy(update={"data": {**item.data, "service_id": step.service_id}})
                for item in new_observations
            ]
        return {
            "observations": [*state.get("observations", []), *new_observations],
            "completed_steps": [*state.get("completed_steps", []), step],
            "iteration": state.get("iteration", 0) + 1,
        }

    def _finish(self, state: RCAState) -> RCAState:
        observations = state.get("observations", [])
        hypotheses = self._derive_hypotheses(state["package"], observations)
        selected = max(hypotheses, key=lambda item: item.confidence)
        report = InvestigationReport(
            package_id=state["package"].package_id,
            alert_id=state["alert"].alert_id,
            hypotheses=hypotheses,
            selected_hypothesis_id=(
                selected.hypothesis_id if selected.root_cause_service_id is not None else None
            ),
            observations=observations,
            unknowns=(
                []
                if selected.root_cause_service_id
                else ["No deterministic Kubernetes failure signature was found."]
            ),
            recommendations=(
                [
                    "Restore the affected Deployment to its approved replica count, "
                    "then verify ready endpoints and the upstream SLO."
                ]
                if selected.fault_type == "deployment_scaled_to_zero"
                else ["Escalate for additional metrics, traces, and application evidence."]
            ),
            operations_skill_ids=[skill.skill_id for skill in state["package"].operations_skills],
            sop_steps_completed=[
                step.sop_step_id
                for step in state.get("completed_steps", [])
                if step.sop_step_id is not None
            ],
        )
        return {"report": report}

    @staticmethod
    def _bind_and_validate_sop_step(
        *,
        package: AgentPackage,
        alert: Alert,
        step: InvestigationStep,
        completed_steps: Sequence[InvestigationStep],
    ) -> InvestigationStep:
        if not package.operations_skills:
            return step
        if step.action is InvestigationAction.FINISH:
            required_baseline_ids = {
                f"{skill.skill_id}:{sop_step.step_id}"
                for skill in package.operations_skills
                for sop_step in skill.sop[:2]
            }
            completed_ids = {
                completed.sop_step_id
                for completed in completed_steps
                if completed.sop_step_id is not None
            }
            if not required_baseline_ids.issubset(completed_ids):
                raise PermissionError(
                    "the child agent cannot finish before completing the SOP baseline"
                )
            return step

        service_id = step.service_id or alert.service_id
        skill = next(
            (
                candidate
                for candidate in package.operations_skills
                if candidate.service_id == service_id
            ),
            None,
        )
        if skill is None:
            raise PermissionError("the child agent selected a service without an operations skill")

        completed_ids = {
            completed.sop_step_id
            for completed in completed_steps
            if completed.sop_step_id is not None
        }
        expected = next(
            (
                sop_step
                for sop_step in skill.sop
                if f"{skill.skill_id}:{sop_step.step_id}" not in completed_ids
            ),
            None,
        )
        if expected is None:
            raise PermissionError(f"the operations SOP for {service_id} is already complete")
        if step.action is not expected.action:
            raise PermissionError(
                f"operations SOP requires {expected.action.value} before {step.action.value}"
            )
        qualified_step_id = f"{skill.skill_id}:{expected.step_id}"
        return step.model_copy(
            update={
                "service_id": service_id,
                "sop_step_id": qualified_step_id,
                "rationale": step.rationale.strip() or expected.instruction,
            }
        )

    def _derive_hypotheses(
        self,
        package: AgentPackage,
        observations: Sequence[Observation],
    ) -> list[DiagnosticHypothesis]:
        by_service: dict[str, list[Observation]] = {
            service_id: [] for service_id in package.service_ids
        }
        for observation in observations:
            bound_service = observation.data.get("service_id")
            if isinstance(bound_service, str) and bound_service in by_service:
                by_service[bound_service].append(observation)
                continue
            for service_id in package.service_ids:
                name = service_id.split("/", maxsplit=1)[-1]
                if f"/{name}" in observation.source or observation.data.get("name") == name:
                    by_service[service_id].append(observation)

        hypotheses: list[DiagnosticHypothesis] = []
        for service_id, items in by_service.items():
            zero_replicas = [
                item
                for item in items
                if item.data.get("kind") == "Deployment" and item.data.get("desired_replicas") == 0
            ]
            zero_endpoints = [
                item
                for item in items
                if "ready_endpoints" in item.data and item.data.get("ready_endpoints") == 0
            ]
            if zero_replicas:
                evidence = [*zero_replicas, *zero_endpoints]
                hypotheses.append(
                    DiagnosticHypothesis(
                        root_cause_service_id=service_id,
                        fault_type="deployment_scaled_to_zero",
                        confidence=0.99 if zero_endpoints else 0.9,
                        reasoning=(
                            f"{service_id} has desired replicas set to zero"
                            + (
                                " and its Service has no ready endpoints."
                                if zero_endpoints
                                else "."
                            )
                        ),
                        evidence_ids=[item.observation_id for item in evidence],
                    )
                )
                continue

            unavailable = [
                item
                for item in items
                if item.data.get("kind") == "Deployment"
                and item.data.get("available_replicas", 0) < item.data.get("desired_replicas", 0)
            ]
            if unavailable or zero_endpoints:
                evidence = [*unavailable, *zero_endpoints]
                hypotheses.append(
                    DiagnosticHypothesis(
                        root_cause_service_id=service_id,
                        fault_type="workload_unavailable",
                        confidence=0.85,
                        reasoning=f"{service_id} lacks the expected ready workload or endpoints.",
                        evidence_ids=[item.observation_id for item in evidence],
                    )
                )

        if not hypotheses:
            hypotheses.append(
                DiagnosticHypothesis(
                    root_cause_service_id=None,
                    fault_type="insufficient_evidence",
                    confidence=0.2,
                    reasoning="Bounded Kubernetes evidence did not identify a deterministic fault.",
                    evidence_ids=[],
                )
            )
        return hypotheses

    @staticmethod
    def _assert_observe_only(package: AgentPackage) -> None:
        write_tools = [tool.name for tool in package.tools if tool.mode is ToolMode.WRITE]
        if write_tools:
            raise PermissionError(
                "RCA runtime only accepts observe-only packages; write tools: "
                + ", ".join(write_tools)
            )
