import json
from pathlib import Path

from typer.testing import CliRunner

from sreseed.cli import app

runner = CliRunner()


def test_demo_command_writes_versioned_artifacts(tmp_path: Path) -> None:
    output = tmp_path / "demo"

    result = runner.invoke(app, ["demo", "--output", str(output)])

    assert result.exit_code == 0, result.output
    assert (output / "system-profile.json").is_file()
    assert (output / "knowledge-claims.json").is_file()
    assert (output / "agent-package.json").is_file()
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    assert summary["services"] == 3
    assert summary["package_id"].startswith("pkg_")


def test_validate_experiment_accepts_demo(project_root: Path) -> None:
    experiment = project_root / "examples" / "demo" / "experiment.yaml"

    result = runner.invoke(
        app,
        [
            "validate-experiment",
            str(experiment),
            "--allow-namespace",
            "demo",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "accepted" in result.output
