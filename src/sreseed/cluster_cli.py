"""Commands that exercise SRESeed against a real Kubernetes cluster."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from sreseed.adapters import (
    KubernetesDiscoveryAdapter,
    KubernetesExperimentExecutor,
    KubernetesObservationTools,
)
from sreseed.artifacts import write_json_artifact
from sreseed.console.alert_monitor import AVAILABILITY, read_availability
from sreseed.control_plane import (
    KnowledgePlanner,
    LLMKnowledgePlanner,
    validate_knowledge_proposals,
)
from sreseed.domain import (
    ActionSpec,
    ActorContext,
    AgentPackage,
    Alert,
    AuthorityPlane,
    EnvironmentKind,
    ExperimentSpec,
    KnowledgeClaim,
    PackageStage,
    ResourceRef,
    ScenarioTruth,
    Severity,
    SystemProfile,
    Verdict,
)
from sreseed.evaluation import DeterministicEvaluator
from sreseed.knowledge import derive_baseline_claims
from sreseed.packages import AgentPackageBuilder
from sreseed.policies import ExperimentPolicyConfig, ExperimentPolicyEngine
from sreseed.runtime import LLMInvestigationPlanner, RCAAgent
from sreseed.settings import load_settings
from sreseed.storage import SQLiteRegistry

app = typer.Typer(help="Operate SRESeed against a live, explicitly scoped cluster.")


def _actors() -> tuple[ActorContext, ActorContext, ActorContext]:
    return (
        ActorContext(actor_id="sreseed-builder", plane=AuthorityPlane.LEGISLATIVE),
        ActorContext(actor_id="sreseed-runtime", plane=AuthorityPlane.EXECUTIVE),
        ActorContext(actor_id="sreseed-evaluator", plane=AuthorityPlane.JUDICIAL),
    )


def _onboard_live(
    *,
    context: str,
    namespace: str,
    system_id: str,
    domain: str,
    service_ids: list[str],
    package_version: str,
    registry: SQLiteRegistry,
    knowledge_planner: KnowledgePlanner | None = None,
) -> tuple[SystemProfile, list[KnowledgeClaim], AgentPackage]:
    legislative, _, _ = _actors()
    profile = KubernetesDiscoveryAdapter(context=context).discover(
        system_id=system_id,
        environment=EnvironmentKind.LOCAL,
        namespaces=[namespace],
    )
    baseline_claims = derive_baseline_claims(profile)
    proposals = (
        knowledge_planner.propose(
            profile=profile,
            baseline_claims=baseline_claims,
        )
        if knowledge_planner
        else []
    )
    validate_knowledge_proposals(profile, baseline_claims, proposals)
    claims = [*baseline_claims, *proposals]
    package = AgentPackageBuilder().build(
        profile=profile,
        claims=claims,
        domain=domain,
        service_ids=service_ids,
        version=package_version,
    )
    registry.save_profile(legislative, profile)
    registry.save_claims(legislative, claims)
    registry.save_candidate(legislative, package)
    return profile, claims, package


@app.command("onboard")
def onboard_cluster(
    system_id: Annotated[str, typer.Option("--system-id")],
    namespace: Annotated[str, typer.Option("--namespace")],
    domain: Annotated[str, typer.Option("--domain")],
    service: Annotated[
        list[str],
        typer.Option("--service", help="Repeat for every service in the child package."),
    ],
    context: Annotated[str | None, typer.Option("--context")] = None,
    package_version: Annotated[str, typer.Option("--package-version")] = "0.1.0",
    database: Annotated[
        Path | None,
        typer.Option("--database", help="SQLite registry path."),
    ] = None,
    use_llm: Annotated[
        bool,
        typer.Option("--llm/--no-llm", help="Use the optional LLM hypothesis planner."),
    ] = False,
) -> None:
    """Discover a live namespace and register a candidate child package."""

    settings = load_settings()
    context = context or settings.cluster.context
    database = database or Path(settings.storage.cluster_database)
    try:
        planner = LLMKnowledgePlanner() if use_llm else None
        profile, claims, package = _onboard_live(
            context=context,
            namespace=namespace,
            system_id=system_id,
            domain=domain,
            service_ids=service,
            package_version=package_version,
            registry=SQLiteRegistry(database),
            knowledge_planner=planner,
        )
    except Exception as exc:
        typer.secho(f"Cluster onboarding failed: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc

    typer.secho("Live cluster onboarding completed.", fg=typer.colors.GREEN)
    typer.echo(f"Profile: {profile.fingerprint}")
    typer.echo(f"Services: {len(profile.services)}")
    typer.echo(f"Claims: {len(claims)}")
    typer.echo(f"Candidate package: {package.package_id}")


@app.command("investigate")
def investigate(
    package_id: Annotated[str, typer.Option("--package-id")],
    alert_service: Annotated[str, typer.Option("--alert-service")],
    namespace: Annotated[str, typer.Option("--namespace")],
    context: Annotated[str | None, typer.Option("--context")] = None,
    database: Annotated[Path | None, typer.Option("--database")] = None,
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    use_llm: Annotated[
        bool,
        typer.Option("--llm/--no-llm", help="Use the optional LLM investigation planner."),
    ] = False,
) -> None:
    """Run a bounded read-only RCA child agent against a live cluster."""

    settings = load_settings()
    context = context or settings.cluster.context
    database = database or Path(settings.storage.cluster_database)
    output = output or Path(settings.storage.investigation_output)
    registry = SQLiteRegistry(database)
    package = registry.get_package(package_id)
    if package is None:
        raise typer.BadParameter(f"unknown package {package_id}")

    alert = Alert(
        title=f"Service alert for {alert_service}",
        description="Service availability degraded in the scoped Kubernetes namespace.",
        severity=Severity.CRITICAL,
        namespace=namespace,
        service_id=alert_service,
    )
    tools = KubernetesObservationTools(package, context=context)
    planner = LLMInvestigationPlanner() if use_llm else None
    report = RCAAgent(tools=tools, planner=planner).run(package=package, alert=alert)
    _, executive, _ = _actors()
    registry.record_audit(
        executive,
        action="incident.investigated",
        subject=report.report_id,
        details={"package_id": package.package_id, "alert_id": alert.alert_id},
    )
    path = write_json_artifact(output, report.model_dump(mode="json"))
    selected = report.selected_hypothesis
    typer.secho("Investigation completed.", fg=typer.colors.GREEN)
    typer.echo(
        "Selected root cause: "
        + (
            selected.root_cause_service_id
            if selected and selected.root_cause_service_id
            else "undetermined"
        )
    )
    typer.echo(f"Report: {path}")


@app.command("e2e")
def sandbox_e2e(
    context: Annotated[str | None, typer.Option("--context")] = None,
    namespace: Annotated[str | None, typer.Option("--namespace")] = None,
    database: Annotated[Path | None, typer.Option("--database")] = None,
    output_dir: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    approved_by: Annotated[str, typer.Option("--approved-by")] = "local-operator",
    use_llm: Annotated[
        bool,
        typer.Option(
            "--llm/--no-llm",
            help="Use optional LLM knowledge and investigation planners.",
        ),
    ] = False,
) -> None:
    """Run onboarding, real fault injection, RCA, evaluation, and promotion."""

    settings = load_settings()
    context = context or settings.cluster.context
    namespace = namespace or settings.cluster.demo_namespace
    database = database or Path(settings.storage.e2e_database)
    output_dir = output_dir or Path(settings.storage.e2e_output)
    version = "0.1.0-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    registry = SQLiteRegistry(database)
    legislative, executive, judicial = _actors()
    human = ActorContext(actor_id=approved_by, plane=AuthorityPlane.HUMAN)

    try:
        profile, claims, package = _onboard_live(
            context=context,
            namespace=namespace,
            system_id="demo-shop",
            domain="checkout",
            service_ids=[f"{namespace}/checkout", f"{namespace}/payment"],
            package_version=version,
            registry=registry,
            knowledge_planner=LLMKnowledgePlanner() if use_llm else None,
        )

        target = ResourceRef(
            api_version="apps/v1",
            kind="Deployment",
            name="payment",
            namespace=namespace,
        )
        experiment = ExperimentSpec(
            experiment_id=f"exp_payment_zero_{datetime.now(UTC).strftime('%H%M%S')}",
            system_id=profile.system_id,
            hypothesis_claim_id=next(
                (
                    claim.claim_id
                    for claim in claims
                    if "checkout" in claim.statement and "payment" in claim.statement
                ),
                "hidden_scenario_truth",
            ),
            environment=EnvironmentKind.LOCAL,
            namespace_scope=[namespace],
            actions=[
                ActionSpec(
                    action="kubernetes.scale_deployment",
                    target=target,
                    parameters={"replicas": 0},
                )
            ],
            expected_observations=[
                "Payment desired replicas become zero.",
                "Payment Service loses ready endpoints.",
            ],
            invariants=["Only the sandbox payment Deployment may be changed."],
            ttl_seconds=180,
            stop_conditions=["Stop if any non-sandbox namespace changes."],
            cleanup_actions=[
                ActionSpec(
                    action="kubernetes.scale_deployment",
                    target=target,
                    parameters={"replicas": 2},
                )
            ],
        )
        policy = ExperimentPolicyEngine(
            ExperimentPolicyConfig(
                allowed_namespaces={namespace},
                allowed_actions={"kubernetes.scale_deployment"},
                max_ttl_seconds=300,
            )
        )
        executor = KubernetesExperimentExecutor(policy, context=context)
        registry.record_audit(
            legislative,
            action="experiment.proposed",
            subject=experiment.experiment_id,
            details={"namespace": namespace},
        )

        with executor.running(experiment) as applied:
            executor.wait_for_replicas(
                namespace=namespace,
                deployment="payment",
                desired=0,
            )
            registry.record_audit(
                executive,
                action="experiment.applied",
                subject=experiment.experiment_id,
                details={"actions": applied.actions_applied},
            )
            snapshot = read_availability(context, namespace)
            service_id = f"{namespace}/payment"
            symptom = snapshot.symptoms.get(service_id)
            if symptom is None:
                raise RuntimeError(f"No availability anomaly observed for {service_id}")
            alert = Alert(
                title=f"{service_id}: {AVAILABILITY}",
                description=symptom,
                severity=Severity.WARNING,
                namespace=namespace,
                service_id=service_id,
            )
            tools = KubernetesObservationTools(package, context=context)
            investigation = RCAAgent(
                tools=tools,
                planner=LLMInvestigationPlanner() if use_llm else None,
            ).run(
                package=package,
                alert=alert,
            )

        executor.wait_for_replicas(
            namespace=namespace,
            deployment="payment",
            desired=2,
        )
        registry.record_audit(
            executive,
            action="experiment.cleaned",
            subject=experiment.experiment_id,
        )

        truth = ScenarioTruth(
            scenario_id="payment-deployment-scaled-to-zero",
            expected_root_cause_service_id=f"{namespace}/payment",
            expected_fault_type="deployment_scaled_to_zero",
            minimum_confidence=0.8,
        )
        evaluation = DeterministicEvaluator().evaluate(
            package=package,
            investigation=investigation,
            truth=truth,
        )
        registry.save_evaluation(judicial, evaluation)

        if evaluation.verdict is Verdict.PASS:
            registry.promote(
                judicial,
                package_id=package.package_id,
                report_id=evaluation.report_id,
                to_stage=PackageStage.SHADOW,
            )
            registry.promote(
                human,
                package_id=package.package_id,
                report_id=evaluation.report_id,
                to_stage=PackageStage.PRODUCTION,
                approved_by=approved_by,
            )

        output_dir.mkdir(parents=True, exist_ok=True)
        write_json_artifact(
            output_dir / "system-profile.json",
            profile.model_dump(mode="json"),
        )
        stored_package = registry.get_package(package.package_id)
        if stored_package is None:
            raise RuntimeError("package disappeared from the registry")
        write_json_artifact(
            output_dir / "agent-package.json",
            stored_package.model_dump(mode="json"),
        )
        write_json_artifact(
            output_dir / "investigation.json",
            investigation.model_dump(mode="json"),
        )
        write_json_artifact(
            output_dir / "evaluation.json",
            evaluation.model_dump(mode="json"),
        )
        write_json_artifact(
            output_dir / "audit.json",
            [item.model_dump(mode="json") for item in registry.list_audit_events()],
        )
    except Exception as exc:
        typer.secho(f"End-to-end run failed: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc

    color = typer.colors.GREEN if evaluation.verdict is Verdict.PASS else typer.colors.RED
    typer.secho(f"E2E verdict: {evaluation.verdict.value}", fg=color)
    selected = investigation.selected_hypothesis
    typer.echo(
        "Root cause: "
        + (
            selected.root_cause_service_id
            if selected and selected.root_cause_service_id
            else "undetermined"
        )
    )
    final_package = registry.get_package(package.package_id)
    if final_package is None:
        raise RuntimeError("package disappeared from the registry")
    typer.echo(f"Package stage: {final_package.stage.value}")
    typer.echo(f"Artifacts: {output_dir.resolve()}")


@app.command("packages")
def list_packages(
    database: Annotated[Path | None, typer.Option("--database")] = None,
) -> None:
    """List versioned Agent Packages in the local registry."""

    database = database or Path(load_settings().storage.cluster_database)
    packages = SQLiteRegistry(database).list_packages()
    if not packages:
        typer.echo("No packages registered.")
        return
    for package in packages:
        typer.echo(
            f"{package.package_id}  {package.system_id}/{package.domain}  "
            f"{package.version}  {package.stage.value}"
        )


@app.command("audit")
def audit(
    database: Annotated[Path | None, typer.Option("--database")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, max=1000)] = 100,
) -> None:
    """Print append-only governance events."""

    database = database or Path(load_settings().storage.cluster_database)
    for event in SQLiteRegistry(database).list_audit_events(limit=limit):
        typer.echo(
            f"{event.occurred_at.isoformat()}  {event.actor.plane.value}  "
            f"{event.action}  {event.subject}"
        )
