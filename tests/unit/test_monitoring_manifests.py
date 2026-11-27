import json
from pathlib import Path

import yaml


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
    assert "/metrics" in config_map["data"]["checkout.py"]
    assert "/metrics" in config_map["data"]["payment.py"]
    assert "http_requests_total" in config_map["data"]["metrics.py"]

    scraped = [
        item
        for item in documents
        if item["kind"] == "Deployment" and item["metadata"]["name"] in {"checkout", "payment"}
    ]
    assert len(scraped) == 2
    for deployment in scraped:
        annotations = deployment["spec"]["template"]["metadata"]["annotations"]
        assert annotations["prometheus.io/scrape"] == "true"
        assert annotations["prometheus.io/path"] == "/metrics"
        assert annotations["prometheus.io/port"] == "8080"


def test_prometheus_records_cluster_and_service_series(project_root: Path) -> None:
    documents = _documents(project_root / "deploy" / "monitoring" / "prometheus.yaml")
    config_map = next(item for item in documents if item["kind"] == "ConfigMap")
    rules = yaml.safe_load(config_map["data"]["rules.yml"])
    recorded = {rule["record"] for group in rules["groups"] for rule in group["rules"]}
    assert "sreseed:http_requests:rate1m" in recorded
    assert "sreseed:deployment_available:ratio" in recorded
    assert "sreseed:container_cpu:cores" in recorded
    assert "kubernetes-cadvisor" in config_map["data"]["prometheus.yml"]
    assert "sreseed-demo" in config_map["data"]["prometheus.yml"]


def test_grafana_dashboard_is_valid(project_root: Path) -> None:
    dashboard = json.loads(
        (project_root / "deploy" / "monitoring" / "grafana-dashboard.json").read_text(
            encoding="utf-8"
        )
    )
    expressions = [target["expr"] for panel in dashboard["panels"] for target in panel["targets"]]
    assert dashboard["uid"] == "sreseed-cluster"
    assert any("sreseed:http_requests:rate1m" in expression for expression in expressions)
    assert any("sreseed:container_cpu:cores" in expression for expression in expressions)
    assert all(panel["datasource"]["uid"] == "prometheus" for panel in dashboard["panels"])
