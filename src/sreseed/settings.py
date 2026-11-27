"""Load local SRESeed settings from conf/config.yaml."""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

from pydantic import Field

from sreseed.domain.models import StrictModel


class ClusterSettings(StrictModel):
    name: str = "sreseed"
    context: str = "kind-sreseed"
    demo_namespace: str = "sreseed-demo"
    monitoring_namespace: str = "sreseed-monitoring"
    sandbox_label: str = "sreseed.io/sandbox"


class ConsoleSettings(StrictModel):
    host: str = "127.0.0.1"
    port: int = 8787
    database: str = ".sreseed/console.db"


class MonitoringSettings(StrictModel):
    grafana_local_port: int = 3000
    prometheus_local_port: int = 9090
    grafana_admin_user: str = "admin"
    grafana_admin_password: str = "sreseed"


class LlmSettings(StrictModel):
    model: str = "deepseek-flash"
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""


class RuntimeSettings(StrictModel):
    docker_config: str = "deploy/kind/docker"
    colima_cpu: int = 4
    colima_memory_gib: int = 6
    colima_disk_gib: int = 30


class StorageSettings(StrictModel):
    cluster_database: str = ".sreseed/state.db"
    e2e_database: str = ".sreseed/e2e.db"
    investigation_output: str = ".artifacts/investigation.json"
    e2e_output: str = ".artifacts/kind-e2e"


class AppSettings(StrictModel):
    cluster: ClusterSettings = Field(default_factory=ClusterSettings)
    console: ConsoleSettings = Field(default_factory=ConsoleSettings)
    monitoring: MonitoringSettings = Field(default_factory=MonitoringSettings)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)


_ENV_OVERRIDES = {
    ("cluster", "name"): "SRESEED_CLUSTER_NAME",
    ("cluster", "context"): "SRESEED_CONTEXT",
    ("cluster", "demo_namespace"): "SRESEED_NAMESPACE",
    ("cluster", "monitoring_namespace"): "SRESEED_MONITORING_NAMESPACE",
    ("console", "host"): "SRESEED_CONSOLE_HOST",
    ("console", "port"): "SRESEED_CONSOLE_PORT",
    ("console", "database"): "SRESEED_DATABASE",
    ("monitoring", "grafana_local_port"): "SRESEED_GRAFANA_PORT",
    ("monitoring", "prometheus_local_port"): "SRESEED_PROMETHEUS_PORT",
    ("monitoring", "grafana_admin_user"): "SRESEED_GRAFANA_ADMIN_USER",
    ("monitoring", "grafana_admin_password"): "SRESEED_GRAFANA_ADMIN_PASSWORD",
    ("llm", "model"): "SRESEED_MODEL",
    ("llm", "base_url"): "OPENAI_BASE_URL",
    ("storage", "cluster_database"): "SRESEED_CLUSTER_DATABASE",
    ("storage", "e2e_database"): "SRESEED_E2E_DATABASE",
}


def find_config_file() -> Path | None:
    """Find conf/config.yaml from SRESEED_CONFIG, the working directory, or the repo."""

    override = os.getenv("SRESEED_CONFIG")
    if override:
        path = Path(override)
        return path if path.is_file() else None
    starts = [Path.cwd(), Path(__file__).resolve().parent]
    seen: set[Path] = set()
    for start in starts:
        for parent in (start, *start.parents):
            candidate = (parent / "conf" / "config.yaml").resolve()
            if candidate in seen:
                continue
            seen.add(candidate)
            if candidate.is_file():
                return candidate
    return None


def _parse_simple_yaml(text: str) -> dict[str, dict[str, str]]:
    """Parse the two-level scalar maps used by conf/config.yaml."""

    current: str | None = None
    data: dict[str, dict[str, str]] = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")) and line.endswith(":"):
            current = line[:-1].strip()
            data[current] = {}
            continue
        if current is None or ":" not in line:
            continue
        key, value = line.strip().split(":", 1)
        data[current][key.strip()] = value.strip().strip("'\"")
    return data


def load_settings() -> AppSettings:
    """Load conf/config.yaml, then apply environment overrides."""

    payload: dict[str, dict[str, str]] = {}
    path = find_config_file()
    if path is not None:
        payload = _parse_simple_yaml(path.read_text(encoding="utf-8"))
    merged: dict[str, dict[str, object]] = {
        section: dict(values) for section, values in payload.items()
    }
    for (section, key), env_name in _ENV_OVERRIDES.items():
        env_value = os.getenv(env_name)
        if env_value:
            merged.setdefault(section, {})[key] = env_value
    return AppSettings.model_validate(merged)


def resolve_llm_api_key(explicit: str | None = None) -> str:
    """Resolve the model key from an argument, then the environment, then conf/config.yaml."""

    if explicit:
        return explicit
    for name in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        env_value = os.getenv(name)
        if env_value:
            return env_value
    return load_settings().llm.api_key


def shell_exports(settings: AppSettings | None = None) -> str:
    """Export non-secret settings for shell scripts. The Grafana password stays in the file."""

    resolved = settings or load_settings()
    values = {
        "SRESEED_CLUSTER_NAME": resolved.cluster.name,
        "SRESEED_CONTEXT": resolved.cluster.context,
        "SRESEED_NAMESPACE": resolved.cluster.demo_namespace,
        "SRESEED_MONITORING_NAMESPACE": resolved.cluster.monitoring_namespace,
        "SRESEED_CONSOLE_HOST": resolved.console.host,
        "SRESEED_CONSOLE_PORT": str(resolved.console.port),
        "SRESEED_DATABASE": resolved.console.database,
        "SRESEED_GRAFANA_PORT": str(resolved.monitoring.grafana_local_port),
        "SRESEED_PROMETHEUS_PORT": str(resolved.monitoring.prometheus_local_port),
        "SRESEED_GRAFANA_ADMIN_USER": resolved.monitoring.grafana_admin_user,
        "SRESEED_MODEL": resolved.llm.model,
        "SRESEED_DOCKER_CONFIG": resolved.runtime.docker_config,
        "SRESEED_COLIMA_CPU": str(resolved.runtime.colima_cpu),
        "SRESEED_COLIMA_MEMORY": str(resolved.runtime.colima_memory_gib),
        "SRESEED_COLIMA_DISK": str(resolved.runtime.colima_disk_gib),
    }
    if resolved.llm.base_url:
        values["OPENAI_BASE_URL"] = resolved.llm.base_url
    return "\n".join(f"export {key}={shlex.quote(value)}" for key, value in values.items())


def render_manifest(text: str, settings: AppSettings | None = None) -> str:
    """Substitute Grafana admin placeholders from the local config."""

    resolved = settings or load_settings()
    user = json.dumps(resolved.monitoring.grafana_admin_user)
    password = json.dumps(resolved.monitoring.grafana_admin_password)
    return text.replace("__GRAFANA_ADMIN_USER__", user).replace(
        "__GRAFANA_ADMIN_PASSWORD__", password
    )


def main(argv: list[str] | None = None) -> int:
    """Print shell exports or render one manifest."""

    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--shell"]:
        sys.stdout.write(shell_exports() + "\n")
        return 0
    if len(args) == 2 and args[0] == "--render":
        sys.stdout.write(render_manifest(Path(args[1]).read_text(encoding="utf-8")))
        return 0
    sys.stderr.write("usage: python -m sreseed.settings --shell | --render FILE\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
