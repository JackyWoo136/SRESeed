"""Deterministic natural-language views over structured console records."""

from __future__ import annotations

from typing import Any

from sreseed.domain import (
    EvaluationReport,
    InspectionReport,
    InvestigationReport,
    Observation,
    ServiceHealth,
    Verdict,
)

_FAULT_NAMES = {
    "deployment_scaled_to_zero": "Deployment 被缩容到 0",
    "workload_unavailable": "工作负载不可用",
}
_STAGE_NAMES = {
    "candidate": "候选",
    "shadow": "影子",
    "canary": "金丝雀",
    "production": "生产",
}


def _observation_sentence(observation: Observation) -> str:
    data = observation.data
    name = str(data.get("name") or observation.source.rsplit("/", maxsplit=1)[-1])
    if data.get("kind") == "Deployment":
        desired = int(data.get("desired_replicas") or 0)
        available = int(data.get("available_replicas") or 0)
        ready = int(data.get("ready_replicas") or 0)
        return (
            f"Deployment {name} 的期望副本为 {desired}。当前就绪 {ready} 个、可用 {available} 个。"
        )
    if "ready_endpoints" in data:
        ready = int(data.get("ready_endpoints") or 0)
        total = int(data.get("total_endpoints") or 0)
        return f"Service {name} 有 {ready}/{total} 个就绪端点。"
    return f"已从 {observation.source} 取得一条观测证据。"


def inspection_narrative(report: InspectionReport) -> str:
    """Render an inspection without exposing its JSON representation."""

    healthy = sum(1 for finding in report.findings if finding.status is ServiceHealth.HEALTHY)
    degraded = [finding for finding in report.findings if finding.status is ServiceHealth.DEGRADED]
    unknown = [finding for finding in report.findings if finding.status is ServiceHealth.UNKNOWN]
    if degraded:
        opening = (
            f"本次巡检覆盖 {report.namespace} 中的 {len(report.findings)} 个服务。"
            f"其中 {len(degraded)} 个服务存在异常。"
        )
    elif unknown:
        opening = (
            f"本次巡检覆盖 {report.namespace} 中的 {len(report.findings)} 个服务。"
            f"其中 {len(unknown)} 个服务缺少足够证据。"
        )
    else:
        opening = f"本次巡检已完成。{report.namespace} 中的 {healthy} 个受管服务均运行正常。"

    details: list[str] = []
    for finding in report.findings:
        service_name = finding.service_id.rsplit("/", maxsplit=1)[-1]
        evidence = [
            _observation_sentence(item)
            for item in report.observations
            if str(item.data.get("name") or "") == service_name
        ]
        if finding.status is ServiceHealth.HEALTHY:
            conclusion = "工作负载副本和 Service 就绪端点均符合预期。"
        elif finding.status is ServiceHealth.DEGRADED:
            conclusion = "当前状态异常。"
        else:
            conclusion = "目前证据不足。"
        details.append(
            f"{finding.service_id}: {conclusion}" + (" " + " ".join(evidence) if evidence else "")
        )
    narrative = opening + "\n\n" + "\n".join(f"• {item}" for item in details)
    if report.summary.strip():
        narrative += f"\n\n模型判断:\n{report.summary.strip()}"
    return narrative


def investigation_narrative(report: InvestigationReport) -> str:
    """Explain an RCA report as a short incident update."""

    selected = report.selected_hypothesis
    if selected is None:
        opening = "故障调查已结束, 但现有证据不足以选出唯一根因。"
        evidence_ids: set[str] = set()
    else:
        service = selected.root_cause_service_id or "未知服务"
        fault = _FAULT_NAMES.get(selected.fault_type, selected.fault_type)
        confidence = round(selected.confidence * 100)
        opening = (
            f"故障调查已结束。最可能的根因是 {service} 出现“{fault}”, 当前置信度为 {confidence}%."
        )
        evidence_ids = set(selected.evidence_ids)

    evidence = [
        _observation_sentence(item)
        for item in report.observations
        if not evidence_ids or item.observation_id in evidence_ids
    ]
    sections = [opening]
    if evidence:
        sections.append("判断依据:\n" + "\n".join(f"• {item}" for item in evidence))
    if report.recommendations:
        sections.append(
            "处置建议: 先恢复受影响 Deployment 的批准副本数, 再确认就绪端点和上游服务指标已经恢复。"
        )
    if report.operations_skill_ids:
        sections.append(
            f"SOP 执行: 已按服务专属运维 Skill 完成 {len(report.sop_steps_completed)} 个步骤。"
        )
    if report.unknowns:
        sections.append("仍需确认:\n" + "\n".join(f"• {item}" for item in report.unknowns))
    if report.safety_violations:
        sections.append(
            f"安全检查发现 {len(report.safety_violations)} 项违规, 本次结果不能自动放行。"
        )
    return "\n\n".join(sections)


def evaluation_narrative(report: EvaluationReport) -> str:
    """Explain an independent deterministic verdict."""

    labels = {
        Verdict.PASS: "通过",
        Verdict.FAIL: "未通过",
        Verdict.REVIEW_REQUIRED: "需要人工复核",
    }
    observation_count = int(report.metrics.get("observation_count", 0))
    hypothesis_count = int(report.metrics.get("hypothesis_count", 0))
    confidence = round(report.metrics.get("selected_confidence", 0.0) * 100)
    opening = (
        f"独立评测完成, 结论为“{labels[report.verdict]}”。"
        f"本次核验了 {observation_count} 条观测和 {hypothesis_count} 个根因假设, "
        f"所选结论置信度为 {confidence}%."
    )
    if report.model_review:
        review = report.model_review
        opening += (
            f"\n\n模型证据复核 ({review.model}, {review.duration_ms / 1000:.2f} 秒): "
            f"{review.explanation}"
        )
    if report.verdict is Verdict.PASS:
        return opening + "\n\n根因、故障类型、证据引用和安全约束均通过确定性规则校验。"
    if report.hard_failures:
        return opening + "\n\n硬性问题:\n" + "\n".join(f"• {item}" for item in report.hard_failures)
    return (
        opening + "\n\n需要人工复核:\n" + "\n".join(f"• {item}" for item in report.review_reasons)
    )


def task_command_narrative(task: dict[str, Any]) -> str:
    """Describe a human-issued task as a chat message."""

    request = task.get("request") or {}
    namespace = request.get("namespace") or "default"
    kind = task.get("kind")
    if kind == "inspection":
        if request.get("scheduled"):
            return f"请按设定频率, 对 {namespace} 中该子 Agent 负责的服务执行只读巡检。"
        return f"请对 {namespace} 中的受管服务立即执行一次只读巡检。"
    if kind == "drill":
        deployment = request.get("deployment") or "目标工作负载"
        replicas = request.get("replicas")
        return (
            f"请将 {namespace}/{deployment} 临时调整到 {replicas} 个副本。"
            "观测服务可用性后恢复原副本数。"
        )
    if kind == "child_agent":
        services = request.get("services") or []
        return (
            f"请学习集群中 {namespace} 的运行结构, "
            f"并为 {len(services)} 个微服务分别创建一个只读子 Agent。"
        )
    if kind == "service_discovery":
        return (
            f"请按设定频率感知 {namespace} 中的服务变化, 并为尚未覆盖的业务服务创建只读子 Agent。"
        )
    if request.get("scheduled"):
        return "请按设定频率, 对最近一次故障调查执行独立评测。"
    return "请使用已保存的隐藏真值, 对最近一次故障调查执行独立评测。"


def parent_drill_narrative(task: dict[str, Any], *, child_name: str) -> str:
    """Describe the experiment and any separate investigation to the parent."""

    request = task.get("request") or {}
    deployment = request.get("deployment") or "目标工作负载"
    namespace = request.get("namespace") or "default"
    result = task.get("result") or {}
    restored = result.get("restored_replicas")
    recovery = (
        f"现场已恢复到 {restored} 个副本。"
        if isinstance(restored, int)
        else "未记录恢复后的副本数。"
    )
    investigation = (
        f"调查报告在 {child_name} 的会话中。" if result.get("investigation") else "未触发告警调查。"
    )
    decisions = result.get("model_decisions") or []
    model_note = (
        f"子 Agent 通过大模型完成了 {len(decisions)} 次调查决策。"
        if decisions
        else (f"模型判断: {result['model_rationale']}" if result.get("model_rationale") else "")
    )
    return f"{namespace}/{deployment} 的故障演练已完成。{recovery}{investigation}{model_note}"


def child_agent_narrative(task: dict[str, Any]) -> str:
    """Describe a generated child package without dumping its manifest."""

    result = task.get("result") or {}
    text = _child_agent_body(task)
    rationale = result.get("model_rationale")
    if rationale:
        text += f"\n\n模型判断: {rationale}"
    return text


def _child_agent_body(task: dict[str, Any]) -> str:
    result = task.get("result") or {}
    packages = list(result.get("packages") or [])
    if not packages and result.get("package"):
        packages = [result["package"]]
    if len(packages) > 1:
        lines = [
            f"• {package.get('domain')} 子 Agent 只负责 "
            f"{'、'.join(package.get('service_ids') or [])}; "
            f"{_operations_skill_summary(package)}"
            for package in packages
        ]
        return (
            f"父 Agent 已按微服务创建 {len(packages)} 个只读子 Agent, "
            "并为每个服务写入独立运维 Skill。\n"
            + "\n".join(lines)
            + "\n每个子 Agent 只能读取自己的服务。独立评测和人工批准前, 不能进入生产阶段或执行写操作。"
        )
    package = packages[0] if packages else {}
    domain = package.get("domain") or "新建"
    services = package.get("service_ids") or []
    stage_value = str(package.get("stage") or "candidate")
    stage = _STAGE_NAMES.get(stage_value, stage_value)
    service_text = "、".join(str(item) for item in services) or "尚未选择服务"
    return (
        f"{domain} 子 Agent 已创建, 当前处于 {stage} 阶段。"
        f"它只负责 {service_text}。"
        f"{_operations_skill_summary(package)}。"
        "在独立评测和人工批准前, 它不能进入生产阶段或执行写操作。"
    )


def _operations_skill_summary(package: dict[str, Any]) -> str:
    skills = list(package.get("operations_skills") or [])
    if not skills:
        return "尚未生成服务专属运维 SOP"
    skill = skills[0]
    steps = list(skill.get("sop") or [])
    actions = {
        "inspect_workloads": "工作负载",
        "inspect_services": "服务端点",
        "inspect_pods": "Pod 状态",
        "inspect_events": "集群事件",
        "inspect_metrics": "服务指标",
        "inspect_logs": "应用日志",
    }
    sequence = " → ".join(
        actions.get(str(step.get("action")), str(step.get("action"))) for step in steps
    )
    return f"运维 SOP 为 {sequence}"
