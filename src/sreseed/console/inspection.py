"""Pure inspection summaries over already collected observations."""

from __future__ import annotations

from sreseed.domain import InspectionFinding, Observation, ServiceHealth


def summarize_service(
    service_id: str,
    observations: list[Observation],
) -> InspectionFinding:
    """Classify one service from workload and endpoint observations."""

    deployments = [item for item in observations if item.data.get("kind") == "Deployment"]
    endpoints = [item for item in observations if "ready_endpoints" in item.data]
    if not deployments and not endpoints:
        return InspectionFinding(
            service_id=service_id,
            status=ServiceHealth.UNKNOWN,
            summary=f"{service_id} has no workload or endpoint evidence.",
        )

    problems: list[str] = []
    for item in deployments:
        desired = int(item.data.get("desired_replicas") or 0)
        available = int(item.data.get("available_replicas") or 0)
        name = item.data.get("name", service_id)
        if desired == 0:
            problems.append(f"{name} desired replicas are 0")
        elif available < desired:
            problems.append(f"{name} has {available}/{desired} available replicas")
    for item in endpoints:
        ready = int(item.data.get("ready_endpoints") or 0)
        name = item.data.get("name", service_id)
        if ready == 0:
            problems.append(f"{name} has no ready endpoints")

    if problems:
        return InspectionFinding(
            service_id=service_id,
            status=ServiceHealth.DEGRADED,
            summary="; ".join(problems),
        )
    return InspectionFinding(
        service_id=service_id,
        status=ServiceHealth.HEALTHY,
        summary=f"{service_id} has the expected ready workload and endpoints.",
    )
