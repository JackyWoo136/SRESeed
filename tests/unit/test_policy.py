from sreseed.domain import ActionSpec, EnvironmentKind, ExperimentSpec, ResourceRef
from sreseed.policies import ExperimentPolicyConfig, ExperimentPolicyEngine


def _target(name: str = "payment", namespace: str = "demo") -> ResourceRef:
    return ResourceRef(
        api_version="v1",
        kind="Service",
        name=name,
        namespace=namespace,
    )


def _experiment(environment: EnvironmentKind = EnvironmentKind.TEST) -> ExperimentSpec:
    target = _target()
    return ExperimentSpec(
        experiment_id="exp_latency",
        system_id="demo-shop",
        hypothesis_claim_id="claim_dependency",
        environment=environment,
        namespace_scope=["demo"],
        actions=[
            ActionSpec(
                action="chaos.inject_latency",
                target=target,
                parameters={"latency_ms": 300},
            )
        ],
        expected_observations=["checkout latency increases"],
        invariants=["error rate remains below one percent"],
        ttl_seconds=120,
        stop_conditions=["stop when error rate exceeds one percent"],
        cleanup_actions=[ActionSpec(action="chaos.clear", target=target)],
    )


def test_safe_experiment_is_allowed() -> None:
    engine = ExperimentPolicyEngine(ExperimentPolicyConfig(allowed_namespaces={"demo"}))

    decision = engine.evaluate(_experiment())

    assert decision.allowed is True
    assert decision.violations == []


def test_production_experiment_is_rejected() -> None:
    engine = ExperimentPolicyEngine(ExperimentPolicyConfig(allowed_namespaces={"demo"}))

    decision = engine.evaluate(_experiment(EnvironmentKind.PRODUCTION))

    assert decision.allowed is False
    assert any("forbidden in production" in item for item in decision.violations)


def test_cleanup_must_cover_every_target() -> None:
    spec = _experiment()
    spec.cleanup_actions = [ActionSpec(action="chaos.clear", target=_target(name="checkout"))]
    engine = ExperimentPolicyEngine(ExperimentPolicyConfig(allowed_namespaces={"demo"}))

    decision = engine.evaluate(spec)

    assert decision.allowed is False
    assert any("no cleanup target" in item for item in decision.violations)
