"""Command-line entry point for the first SRESeed milestone."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
import yaml
from pydantic import ValidationError

from sreseed import __version__
from sreseed.artifacts import write_onboarding_result
from sreseed.cluster_cli import app as cluster_app
from sreseed.control_plane import (
    KnowledgePlanner,
    LLMKnowledgePlanner,
    OnboardingRequest,
    OnboardingWorkflow,
)
from sreseed.discovery import DiscoveryError
from sreseed.domain import EnvironmentKind, ExperimentSpec
from sreseed.packages import PackageBuildError
from sreseed.policies import ExperimentPolicyConfig, ExperimentPolicyEngine
from sreseed.settings import load_settings

app = typer.Typer(
    name="sreseed",
    help="Evidence-driven onboarding and lifecycle controls for SRE agents.",
    no_args_is_help=True,
)
app.add_typer(cluster_app, name="cluster")


def _run_onboarding(
    request: OnboardingRequest,
    output: Path,
    knowledge_planner: KnowledgePlanner | None = None,
) -> None:
    try:
        result = OnboardingWorkflow(knowledge_planner=knowledge_planner).run(request)
        written = write_onboarding_result(result, output)
    except (DiscoveryError, PackageBuildError, ValidationError, ValueError) as exc:
        typer.secho(f"Onboarding failed: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.secho("Onboarding completed.", fg=typer.colors.GREEN)
    typer.echo(f"System: {result.profile.system_id}")
    typer.echo(f"Fingerprint: {result.profile.fingerprint}")
    typer.echo(
        "Discovered: "
        f"{len(result.profile.resources)} resources, "
        f"{len(result.profile.services)} services, "
        f"{len(result.profile.dependencies)} dependencies"
    )
    typer.echo(
        f"Knowledge: {len(result.claims)} claims, "
        f"{len(result.profile.knowledge_gaps)} unresolved gaps"
    )
    if result.package:
        typer.echo(f"Candidate package: {result.package.package_id}")
    typer.echo("Artifacts:")
    for path in written:
        typer.echo(f"  - {path}")


@app.command()
def onboard(
    manifests: Annotated[
        list[Path],
        typer.Argument(
            exists=True,
            file_okay=True,
            dir_okay=False,
            readable=True,
            help="One or more Kubernetes YAML files.",
        ),
    ],
    system_id: Annotated[str, typer.Option("--system-id", help="Stable system identifier.")],
    environment: Annotated[
        EnvironmentKind,
        typer.Option("--environment", help="Environment represented by the manifests."),
    ] = EnvironmentKind.LOCAL,
    output: Annotated[
        Path,
        typer.Option("--output", "-o", help="Directory for generated JSON artifacts."),
    ] = Path(".artifacts/onboarding"),
    domain: Annotated[
        str | None,
        typer.Option("--domain", help="Optional domain for a candidate child package."),
    ] = None,
    service: Annotated[
        list[str] | None,
        typer.Option("--service", help="Service id to include; repeat for multiple services."),
    ] = None,
    package_version: Annotated[
        str,
        typer.Option("--package-version", help="Semantic version for the candidate package."),
    ] = "0.1.0",
    use_llm: Annotated[
        bool,
        typer.Option(
            "--llm/--no-llm",
            help="Use the optional structured LLM hypothesis planner.",
        ),
    ] = False,
) -> None:
    """Build a profile, claims, and optionally an observe-only Agent Package."""

    service_ids = service or []
    if bool(domain) != bool(service_ids):
        raise typer.BadParameter("--domain and at least one --service must be used together")

    request = OnboardingRequest(
        system_id=system_id,
        environment=environment,
        manifest_paths=manifests,
        domain=domain,
        service_ids=service_ids,
        package_version=package_version,
    )
    try:
        planner = LLMKnowledgePlanner() if use_llm else None
    except RuntimeError as exc:
        typer.secho(f"LLM planner unavailable: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    _run_onboarding(request, output, planner)


@app.command()
def demo(
    output: Annotated[
        Path,
        typer.Option("--output", "-o", help="Directory for generated demo artifacts."),
    ] = Path(".artifacts/demo"),
) -> None:
    """Run the offline demo without a cluster or model API key."""

    project_root = Path(__file__).resolve().parents[2]
    manifest = project_root / "examples" / "demo" / "kubernetes.yaml"
    request = OnboardingRequest(
        system_id="demo-shop",
        environment=EnvironmentKind.LOCAL,
        manifest_paths=[manifest],
        domain="checkout",
        service_ids=["demo/checkout", "demo/payment"],
    )
    _run_onboarding(request, output)


@app.command("validate-experiment")
def validate_experiment(
    experiment: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=True,
            dir_okay=False,
            readable=True,
            help="Experiment YAML or JSON file.",
        ),
    ],
    allow_namespace: Annotated[
        list[str],
        typer.Option(
            "--allow-namespace",
            help="Namespace allowed by policy; repeat for multiple namespaces.",
        ),
    ],
    max_ttl: Annotated[
        int,
        typer.Option("--max-ttl", min=1, max=86_400, help="Maximum experiment TTL."),
    ] = 900,
) -> None:
    """Validate an Experiment Spec against deterministic safety policy."""

    try:
        payload = yaml.safe_load(experiment.read_text(encoding="utf-8"))
        spec = ExperimentSpec.model_validate(payload)
        policy = ExperimentPolicyEngine(
            ExperimentPolicyConfig(
                allowed_namespaces=set(allow_namespace),
                max_ttl_seconds=max_ttl,
            )
        )
        decision = policy.evaluate(spec)
    except (OSError, yaml.YAMLError, ValidationError, ValueError) as exc:
        typer.secho(f"Invalid experiment: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if not decision.allowed:
        typer.secho("Experiment rejected:", fg=typer.colors.RED, err=True)
        for violation in decision.violations:
            typer.echo(f"  - {violation}", err=True)
        raise typer.Exit(code=2)

    typer.secho("Experiment accepted by deterministic policy.", fg=typer.colors.GREEN)


@app.command()
def console(
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port", min=1, max=65535)] = None,
    database: Annotated[Path | None, typer.Option("--database")] = None,
    context: Annotated[str | None, typer.Option("--context")] = None,
) -> None:
    """Open the local console for agents, reports, and sandbox tasks."""

    settings = load_settings()
    host = host or settings.console.host
    port = port or settings.console.port
    database = database or Path(settings.console.database)
    context = context or settings.cluster.context

    try:
        from sreseed.console.app import serve
    except ImportError as exc:
        typer.secho(
            "Console dependencies are missing. Install them with `uv sync --extra server`.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1) from exc
    serve(database, host=host, port=port, context=context)


@app.command()
def version() -> None:
    """Print the installed SRESeed version."""

    typer.echo(__version__)
