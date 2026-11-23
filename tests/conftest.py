from pathlib import Path

import pytest


@pytest.fixture
def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture
def demo_manifest(project_root: Path) -> Path:
    return project_root / "examples" / "demo" / "kubernetes.yaml"
