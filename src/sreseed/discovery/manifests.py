"""Build a safe, deterministic system profile from Kubernetes manifests."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from sreseed.domain import (
    DependencyEdge,
    EnvironmentKind,
    ResourceRef,
    ServiceNode,
    ServiceObjective,
    SystemProfile,
)

Manifest = dict[str, Any]
_WORKLOAD_KINDS = {"Deployment", "StatefulSet", "DaemonSet"}
_OWNER_KEYS = ("sreseed.io/owner", "app.kubernetes.io/owner")


class DiscoveryError(ValueError):
    """Raised when an input manifest cannot be safely interpreted."""


@dataclass(frozen=True, slots=True)
class LoadedManifest:
    body: Manifest
    source: str


def _as_string_map(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): str(item) for key, item in value.items()}


def _metadata(document: Manifest) -> Mapping[str, Any]:
    value = document.get("metadata", {})
    return value if isinstance(value, Mapping) else {}


def _namespace(document: Manifest) -> str:
    kind = str(document.get("kind", ""))
    metadata = _metadata(document)
    if kind == "Namespace":
        return "_cluster"
    return str(metadata.get("namespace") or "default")


def _name(document: Manifest) -> str:
    return str(_metadata(document).get("name") or "")


def _labels(document: Manifest) -> dict[str, str]:
    return _as_string_map(_metadata(document).get("labels", {}))


def _annotations(document: Manifest) -> dict[str, str]:
    return _as_string_map(_metadata(document).get("annotations", {}))


def _template_labels(document: Manifest) -> dict[str, str]:
    spec = document.get("spec", {})
    if not isinstance(spec, Mapping):
        return {}
    template = spec.get("template", {})
    if not isinstance(template, Mapping):
        return {}
    metadata = template.get("metadata", {})
    if not isinstance(metadata, Mapping):
        return {}
    return _as_string_map(metadata.get("labels", {}))


def _selector(document: Manifest) -> dict[str, str]:
    spec = document.get("spec", {})
    if not isinstance(spec, Mapping):
        return {}
    selector = spec.get("selector", {})
    if not isinstance(selector, Mapping):
        return {}
    match_labels = selector.get("matchLabels")
    if isinstance(match_labels, Mapping):
        return _as_string_map(match_labels)
    return _as_string_map(selector)


def _matches(selector: Mapping[str, str], labels: Mapping[str, str]) -> bool:
    return bool(selector) and all(labels.get(key) == value for key, value in selector.items())


def _resource_ref(document: Manifest) -> ResourceRef:
    name = _name(document)
    kind = str(document.get("kind") or "")
    api_version = str(document.get("apiVersion") or "")
    if not name or not kind or not api_version:
        raise DiscoveryError("every manifest requires apiVersion, kind, and metadata.name")
    return ResourceRef(
        api_version=api_version,
        kind=kind,
        name=name,
        namespace=_namespace(document),
    )


def _flatten_document(document: object, source: str) -> list[LoadedManifest]:
    if document is None:
        return []
    if not isinstance(document, dict):
        raise DiscoveryError(f"{source}: each YAML document must be an object")

    if document.get("kind") == "List":
        items = document.get("items", [])
        if not isinstance(items, list):
            raise DiscoveryError(f"{source}: List.items must be an array")
        flattened: list[LoadedManifest] = []
        for item in items:
            flattened.extend(_flatten_document(item, source))
        return flattened

    _resource_ref(document)
    return [LoadedManifest(body=document, source=source)]


def load_manifest_documents(paths: Iterable[Path]) -> list[LoadedManifest]:
    """Load and validate multi-document Kubernetes YAML files."""

    loaded: list[LoadedManifest] = []
    for path in paths:
        resolved = path.expanduser().resolve()
        if not resolved.is_file():
            raise DiscoveryError(f"manifest file does not exist: {path}")
        try:
            with resolved.open(encoding="utf-8") as stream:
                for document in yaml.safe_load_all(stream):
                    loaded.extend(_flatten_document(document, str(resolved)))
        except yaml.YAMLError as exc:
            raise DiscoveryError(f"invalid YAML in {path}: {exc}") from exc

    if not loaded:
        raise DiscoveryError("at least one Kubernetes manifest is required")
    return loaded


def _sanitized_for_fingerprint(document: Manifest) -> Manifest:
    """Remove mutable or sensitive values before computing the profile identity."""

    sanitized = {
        key: value for key, value in document.items() if key not in {"status", "data", "stringData"}
    }
    metadata = sanitized.get("metadata")
    if isinstance(metadata, dict):
        sanitized["metadata"] = {
            key: value
            for key, value in metadata.items()
            if key not in {"creationTimestamp", "generation", "resourceVersion", "uid"}
        }
    return sanitized


def _fingerprint(documents: Iterable[LoadedManifest]) -> str:
    payload = [
        _sanitized_for_fingerprint(item.body)
        for item in sorted(
            documents,
            key=lambda item: (
                str(item.body.get("kind")),
                _namespace(item.body),
                _name(item.body),
            ),
        )
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _owner(document: Manifest) -> str | None:
    metadata = {**_labels(document), **_annotations(document)}
    for key in _OWNER_KEYS:
        if value := metadata.get(key):
            return value
    return None


def _parse_dependency(value: str, default_namespace: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise DiscoveryError("dependency annotation contains an empty service")
    if "/" in cleaned:
        namespace, name = cleaned.split("/", maxsplit=1)
        return f"{namespace}/{name}"
    return f"{default_namespace}/{cleaned}"


class ManifestProfileBuilder:
    """Create a SystemProfile without requiring cluster credentials."""

    def build(
        self,
        *,
        system_id: str,
        environment: EnvironmentKind,
        manifest_paths: Iterable[Path],
    ) -> SystemProfile:
        documents = load_manifest_documents(manifest_paths)
        return self._build_profile(
            system_id=system_id,
            environment=environment,
            documents=documents,
        )

    def build_from_documents(
        self,
        *,
        system_id: str,
        environment: EnvironmentKind,
        documents: Iterable[Manifest],
        source: str,
    ) -> SystemProfile:
        """Build a profile from already sanitized Kubernetes API objects."""

        loaded: list[LoadedManifest] = []
        for document in documents:
            loaded.extend(_flatten_document(document, source))
        if not loaded:
            raise DiscoveryError("at least one Kubernetes object is required")
        return self._build_profile(
            system_id=system_id,
            environment=environment,
            documents=loaded,
        )

    def _build_profile(
        self,
        *,
        system_id: str,
        environment: EnvironmentKind,
        documents: list[LoadedManifest],
    ) -> SystemProfile:
        resources = [_resource_ref(item.body) for item in documents]
        source_files = sorted({item.source for item in documents})

        workload_documents = [
            item for item in documents if item.body.get("kind") in _WORKLOAD_KINDS
        ]
        service_documents = [item for item in documents if item.body.get("kind") == "Service"]

        services, uncovered_workloads = self._build_services(
            service_documents=service_documents,
            workload_documents=workload_documents,
        )
        service_documents_by_id = {
            f"{_namespace(item.body)}/{_name(item.body)}": item.body for item in service_documents
        }

        dependencies, dependency_gaps = self._build_dependencies(
            services=services,
            service_documents=service_documents_by_id,
            workload_documents=workload_documents,
        )
        objectives, objective_gaps = self._build_objectives(
            services=services,
            service_documents=service_documents_by_id,
        )

        gaps: list[str] = []
        if not services:
            gaps.append("No services were discovered from the supplied manifests.")
        for service in services:
            if not service.owner:
                gaps.append(f"Service {service.service_id} has no declared owner.")
        for workload in uncovered_workloads:
            gaps.append(f"Workload {workload.identity} is not selected by a Service.")
        gaps.extend(dependency_gaps)
        gaps.extend(objective_gaps)

        declared_namespaces = {
            _name(item.body) for item in documents if item.body.get("kind") == "Namespace"
        }
        resource_namespaces = {
            resource.namespace for resource in resources if resource.namespace != "_cluster"
        }

        return SystemProfile(
            system_id=system_id,
            environment=environment,
            fingerprint=_fingerprint(documents),
            namespaces=sorted(declared_namespaces | resource_namespaces),
            resources=sorted(resources, key=lambda resource: resource.identity),
            services=sorted(services, key=lambda service: service.service_id),
            dependencies=sorted(
                dependencies,
                key=lambda edge: (edge.source_service_id, edge.target_service_id),
            ),
            objectives=sorted(objectives, key=lambda objective: objective.service_id),
            knowledge_gaps=sorted(set(gaps)),
            source_files=source_files,
        )

    def _build_services(
        self,
        *,
        service_documents: list[LoadedManifest],
        workload_documents: list[LoadedManifest],
    ) -> tuple[list[ServiceNode], list[ResourceRef]]:
        services: list[ServiceNode] = []
        selected_workloads: set[str] = set()

        for item in service_documents:
            document = item.body
            namespace = _namespace(document)
            selector = _selector(document)
            workloads: list[ResourceRef] = []
            for workload in workload_documents:
                if _namespace(workload.body) != namespace:
                    continue
                if _matches(selector, _template_labels(workload.body)):
                    reference = _resource_ref(workload.body)
                    workloads.append(reference)
                    selected_workloads.add(reference.identity)

            service_name = _name(document)
            services.append(
                ServiceNode(
                    service_id=f"{namespace}/{service_name}",
                    name=service_name,
                    namespace=namespace,
                    workloads=sorted(workloads, key=lambda workload: workload.identity),
                    labels=_labels(document),
                    owner=_owner(document)
                    or next(
                        (
                            _owner(workload.body)
                            for workload in workload_documents
                            if _resource_ref(workload.body).identity
                            in {reference.identity for reference in workloads}
                        ),
                        None,
                    ),
                )
            )

        uncovered = [
            _resource_ref(item.body)
            for item in workload_documents
            if _resource_ref(item.body).identity not in selected_workloads
        ]
        return services, uncovered

    def _build_dependencies(
        self,
        *,
        services: list[ServiceNode],
        service_documents: Mapping[str, Manifest],
        workload_documents: list[LoadedManifest],
    ) -> tuple[list[DependencyEdge], list[str]]:
        known_services = {service.service_id for service in services}
        edges: dict[tuple[str, str], DependencyEdge] = {}
        gaps: list[str] = []

        workload_by_identity = {
            _resource_ref(item.body).identity: item.body for item in workload_documents
        }

        for service in services:
            documents: list[Manifest] = []
            if document := service_documents.get(service.service_id):
                documents.append(document)
            documents.extend(
                workload_by_identity[workload.identity]
                for workload in service.workloads
                if workload.identity in workload_by_identity
            )

            raw_dependencies: set[str] = set()
            for document in documents:
                annotation = _annotations(document).get("sreseed.io/depends-on", "")
                raw_dependencies.update(value for value in annotation.split(",") if value.strip())

            for raw_dependency in raw_dependencies:
                target = _parse_dependency(raw_dependency, service.namespace)
                if target not in known_services:
                    gaps.append(
                        f"Service {service.service_id} declares unknown dependency {target}."
                    )
                    continue
                key = (service.service_id, target)
                edges[key] = DependencyEdge(
                    source_service_id=service.service_id,
                    target_service_id=target,
                    protocol=None,
                    confidence=1.0,
                )
        return list(edges.values()), gaps

    def _build_objectives(
        self,
        *,
        services: list[ServiceNode],
        service_documents: Mapping[str, Manifest],
    ) -> tuple[list[ServiceObjective], list[str]]:
        objectives: list[ServiceObjective] = []
        gaps: list[str] = []

        for service in services:
            document = service_documents.get(service.service_id)
            annotations = _annotations(document) if document else {}
            availability = annotations.get("sreseed.io/slo-availability")
            latency = annotations.get("sreseed.io/slo-latency-ms")
            if availability is None and latency is None:
                gaps.append(f"Service {service.service_id} has no declared SLO.")
                continue

            try:
                objectives.append(
                    ServiceObjective(
                        service_id=service.service_id,
                        availability_target=float(availability) if availability else None,
                        latency_ms_target=float(latency) if latency else None,
                        window=annotations.get("sreseed.io/slo-window", "30d"),
                        source=f"kubernetes-service:{service.service_id}",
                    )
                )
            except ValueError as exc:
                gaps.append(f"Service {service.service_id} has an invalid SLO: {exc}.")

        return objectives, gaps
