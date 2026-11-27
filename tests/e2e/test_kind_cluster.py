import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sreseed.cli import app

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.getenv("SRESEED_RUN_E2E") != "1",
        reason="set SRESEED_RUN_E2E=1 after starting the kind sandbox",
    ),
]


def test_real_cluster_lifecycle(tmp_path: Path) -> None:
    output = tmp_path / "artifacts"
    database = tmp_path / "state.db"

    result = CliRunner().invoke(
        app,
        [
            "cluster",
            "e2e",
            "--context",
            "kind-sreseed",
            "--namespace",
            "sreseed-demo",
            "--database",
            str(database),
            "--output",
            str(output),
            "--approved-by",
            "e2e-test",
        ],
    )

    assert result.exit_code == 0, result.output
    evaluation = json.loads((output / "evaluation.json").read_text(encoding="utf-8"))
    package = json.loads((output / "agent-package.json").read_text(encoding="utf-8"))
    investigation = json.loads((output / "investigation.json").read_text(encoding="utf-8"))

    assert evaluation["verdict"] == "pass"
    assert package["stage"] == "production"
    selected_id = investigation["selected_hypothesis_id"]
    selected = next(
        item for item in investigation["hypotheses"] if item["hypothesis_id"] == selected_id
    )
    assert selected["root_cause_service_id"] == "sreseed-demo/payment"
