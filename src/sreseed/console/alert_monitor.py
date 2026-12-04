"""Namespace-scoped read-only Kubernetes availability signal producer."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from kubernetes import client, config

AVAILABILITY = "service_availability"


@dataclass(frozen=True)
class HealthSnapshot:
    observed_services: set[str]
    # One signal per Service, even when both replicas and endpoints are affected.
    symptoms: dict[str, str]


def classify_availability(
    namespace: str,
    services: Sequence[client.V1Service],
    deployments: Sequence[client.V1Deployment],
    slices: Sequence[client.V1EndpointSlice],
) -> HealthSnapshot:
    ready: dict[str, int] = defaultdict(int)
    for endpoint_slice in slices:
        labels = (endpoint_slice.metadata.labels or {}) if endpoint_slice.metadata else {}
        name = labels.get("kubernetes.io/service-name")
        if name:
            ready[name] += sum(
                endpoint.conditions is None or endpoint.conditions.ready is not False
                for endpoint in endpoint_slice.endpoints or []
            )

    observed: set[str] = set()
    symptoms: dict[str, str] = {}
    for service in services:
        if service.metadata is None or service.spec is None:
            continue
        name = service.metadata.name
        selector = service.spec.selector
        # Selectorless/ExternalName Services are not backed by managed Pods.
        if not name or not selector or service.spec.type == "ExternalName":
            continue
        service_id = f"{namespace}/{name}"
        observed.add(service_id)
        problems = []
        if not ready[name]:
            problems.append(f"Service {service_id} has no ready endpoints.")
        for workload in deployments:
            template = workload.spec.template.metadata
            labels = (template.labels or {}) if template else {}
            if not all(labels.get(key) == value for key, value in selector.items()):
                continue
            desired = workload.spec.replicas
            available = (workload.status.available_replicas or 0) if workload.status else 0
            if desired == 0 or (desired is not None and available < desired):
                problems.append(
                    f"Deployment {workload.metadata.name if workload.metadata else '(unnamed)'} "
                    f"has {available}/{desired} "
                    "available replicas."
                )
        if problems:
            symptoms[service_id] = " ".join(sorted(problems))
    return HealthSnapshot(observed, symptoms)


def read_availability(context: str, namespace: str) -> HealthSnapshot:
    """Fetch a complete snapshot or raise; failed reads are not recoveries."""
    with config.new_client_from_config(context=context) as api:  # type: ignore[no-untyped-call]
        services = client.CoreV1Api(api).list_namespaced_service(namespace, _request_timeout=5)
        workloads = client.AppsV1Api(api).list_namespaced_deployment(namespace, _request_timeout=5)
        slices = client.DiscoveryV1Api(api).list_namespaced_endpoint_slice(
            namespace, _request_timeout=5
        )
        return classify_availability(namespace, services.items, workloads.items, slices.items)
