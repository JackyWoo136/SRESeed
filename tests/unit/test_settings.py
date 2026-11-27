from pathlib import Path

import pytest

from sreseed.settings import (
    find_config_file,
    load_settings,
    render_manifest,
    resolve_llm_api_key,
    shell_exports,
)

_OVERRIDE_ENV = (
    "SRESEED_CONFIG",
    "SRESEED_CLUSTER_NAME",
    "SRESEED_CONTEXT",
    "SRESEED_NAMESPACE",
    "SRESEED_MONITORING_NAMESPACE",
    "SRESEED_CONSOLE_HOST",
    "SRESEED_CONSOLE_PORT",
    "SRESEED_DATABASE",
    "SRESEED_GRAFANA_PORT",
    "SRESEED_PROMETHEUS_PORT",
    "SRESEED_GRAFANA_ADMIN_USER",
    "SRESEED_GRAFANA_ADMIN_PASSWORD",
    "SRESEED_MODEL",
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "SRESEED_CLUSTER_DATABASE",
    "SRESEED_E2E_DATABASE",
)


@pytest.fixture(autouse=True)
def _clear_config_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _OVERRIDE_ENV:
        monkeypatch.delenv(name, raising=False)


def test_local_config_keeps_sandbox_defaults(project_root: Path) -> None:
    config = find_config_file()
    assert config == project_root / "conf" / "config.yaml"
    settings = load_settings()
    assert settings.cluster.context == "kind-sreseed"
    assert settings.cluster.demo_namespace == "sreseed-demo"
    assert settings.console.port == 8787
    assert settings.monitoring.grafana_admin_user == "admin"


def test_example_config_is_sanitized(project_root: Path, monkeypatch) -> None:
    example = project_root / "conf" / "config.example.yaml"
    text = example.read_text(encoding="utf-8")
    assert "kind-sreseed" not in text
    assert "sreseed-demo" not in text
    assert "sreseed-monitoring" not in text
    assert "/Users/" not in text
    assert "sk-" not in text

    monkeypatch.setenv("SRESEED_CONFIG", str(example))
    loaded = load_settings()
    assert loaded.cluster.name == "example"
    assert loaded.cluster.context == "kind-example"
    assert loaded.cluster.demo_namespace == "example-demo"
    assert loaded.monitoring.grafana_admin_password == "change-me"
    assert loaded.llm.model == "deepseek-flash"
    assert loaded.llm.base_url == "https://api.deepseek.com"
    assert loaded.llm.api_key == "your-api-key"
    assert loaded.console.database == ".data/console.db"


def test_environment_overrides_config(monkeypatch) -> None:
    monkeypatch.setenv("SRESEED_CONTEXT", "kind-override")
    monkeypatch.setenv("SRESEED_CONSOLE_PORT", "9898")
    settings = load_settings()
    assert settings.cluster.context == "kind-override"
    assert settings.console.port == 9898


def test_api_key_prefers_environment_over_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "from-environment")
    assert resolve_llm_api_key() == "from-environment"
    assert resolve_llm_api_key("explicit-key") == "explicit-key"


def test_shell_export_omits_secrets() -> None:
    settings = load_settings().model_copy(deep=True)
    settings.llm.api_key = "sk-example"
    text = shell_exports(settings)
    assert "sk-example" not in text
    assert "DEEPSEEK_API_KEY" not in text
    assert "SRESEED_GRAFANA_ADMIN_PASSWORD" not in text


def test_shell_export_omits_grafana_password() -> None:
    text = shell_exports()
    assert "SRESEED_GRAFANA_ADMIN_PASSWORD" not in text
    assert "SRESEED_CONTEXT=" in text


def test_grafana_manifest_uses_placeholders(project_root: Path) -> None:
    manifest = (project_root / "deploy" / "monitoring" / "grafana.yaml").read_text(encoding="utf-8")
    assert "__GRAFANA_ADMIN_USER__" in manifest
    assert "__GRAFANA_ADMIN_PASSWORD__" in manifest
    assert "value: sreseed" not in manifest
    rendered = render_manifest(manifest)
    assert "__GRAFANA_ADMIN_" not in rendered
    assert 'value: "admin"' in rendered
    assert 'value: "sreseed"' in rendered
