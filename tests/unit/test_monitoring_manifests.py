import json
from pathlib import Path

import yaml

DEMO_SERVICES = {"catalog", "checkout", "inventory", "payment", "shipping"}


def _documents(path: Path) -> list[dict]:
    return [
        document
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8"))
        if isinstance(document, dict)
    ]


def test_demo_services_expose_prometheus_metrics(project_root: Path) -> None:
    documents = _documents(project_root / "deploy" / "demo" / "shop.yaml")
    config_map = next(
        item
        for item in documents
        if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "demo-app"
    )
    for filename, source in config_map["data"].items():
        if filename.endswith(".py"):
            compile(source, filename, "exec")

    assert {f"{service}.py" for service in DEMO_SERVICES} <= config_map["data"].keys()
    assert "http_requests_total" in config_map["data"]["metrics.py"]
    assert "outbound_requests_total" in config_map["data"]["metrics.py"]

    scraped = [
        item
        for item in documents
        if item["kind"] == "Deployment" and item["metadata"]["name"] in DEMO_SERVICES
    ]
    assert {item["metadata"]["name"] for item in scraped} == DEMO_SERVICES
    for deployment in scraped:
        annotations = deployment["spec"]["template"]["metadata"]["annotations"]
        assert annotations["prometheus.io/scrape"] == "true"
        assert annotations["prometheus.io/path"] == "/metrics"
        assert annotations["prometheus.io/port"] == "8080"


def test_demo_generates_mixed_bursty_traffic_across_service_graph(project_root: Path) -> None:
    documents = _documents(project_root / "deploy" / "demo" / "shop.yaml")
    config_map = next(item for item in documents if item["kind"] == "ConfigMap")
    loadgen = config_map["data"]["loadgen.py"]
    assert "ThreadPoolExecutor" in loadgen
    assert "random.expovariate" in loadgen
    assert "traffic_wave" in loadgen
    assert '"browse"' in loadgen
    assert '"product"' in loadgen
    assert '"checkout"' in loadgen

    services = {
        item["metadata"]["name"]: item
        for item in documents
        if item["kind"] == "Service"
    }
    assert set(services) == DEMO_SERVICES
    dependencies = set(
        services["checkout"]["metadata"]["annotations"]["sreseed.io/depends-on"].split(",")
    )
    assert dependencies == {"catalog", "inventory", "shipping", "payment"}

    loadgen_deployment = next(
        item
        for item in documents
        if item["kind"] == "Deployment" and item["metadata"]["name"] == "loadgen"
    )
    env = {
        item["name"]: item["value"]
        for item in loadgen_deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["BASE_RPS"] == "4"
    assert env["MAX_IN_FLIGHT"] == "16"


def test_prometheus_records_cluster_and_service_series(project_root: Path) -> None:
    documents = _documents(project_root / "deploy" / "monitoring" / "prometheus.yaml")
    config_map = next(item for item in documents if item["kind"] == "ConfigMap")
    rules = yaml.safe_load(config_map["data"]["rules.yml"])
    recorded = {rule["record"] for group in rules["groups"] for rule in group["rules"]}
    assert "sreseed:http_requests:rate1m" in recorded
    assert "sreseed:dependency_requests:rate1m" in recorded
    assert "sreseed:dependency_request_duration:avg1m" in recorded
    assert "sreseed:deployment_available:ratio" in recorded
    assert "sreseed:container_cpu:cores" in recorded
    assert "kubernetes-cadvisor" in config_map["data"]["prometheus.yml"]
    assert "sreseed-demo" in config_map["data"]["prometheus.yml"]


def test_metrics_server_is_installed_for_kind_by_default(project_root: Path) -> None:
    documents = _documents(project_root / "deploy" / "monitoring" / "metrics-server.yaml")
    deployment = next(item for item in documents if item["kind"] == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "registry.k8s.io/metrics-server/metrics-server:v0.9.1"
    assert "--kubelet-insecure-tls" in container["args"]
    assert "--metric-resolution=15s" in container["args"]
    assert container["securityContext"]["runAsNonRoot"] is True

    api_services = {
        item["metadata"]["name"]
        for item in documents
        if item["kind"] == "APIService"
    }
    assert api_services == {"v1beta1.metrics.k8s.io"}

    for script_name in ("up.sh", "kind-up.sh"):
        script = (project_root / "scripts" / script_name).read_text(encoding="utf-8")
        assert "deploy/monitoring/metrics-server.yaml" in script
        assert "apiservice/v1beta1.metrics.k8s.io" in script


def test_grafana_dashboard_is_valid(project_root: Path) -> None:
    dashboard = json.loads(
        (project_root / "deploy" / "monitoring" / "grafana-dashboard.json").read_text(
            encoding="utf-8"
        )
    )
    expressions = [target["expr"] for panel in dashboard["panels"] for target in panel["targets"]]
    assert dashboard["uid"] == "sreseed-cluster"
    assert any("sreseed:http_requests:rate1m" in expression for expression in expressions)
    assert any(
        "sreseed:dependency_request_duration:avg1m" in expression
        for expression in expressions
    )
    assert any("sreseed:container_cpu:cores" in expression for expression in expressions)
    assert all(panel["datasource"]["uid"] == "prometheus" for panel in dashboard["panels"])
