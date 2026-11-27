"""Safety checks applied before an experiment reaches an executor."""

from __future__ import annotations

from pydantic import Field

from sreseed.domain import EnvironmentKind, ExperimentSpec
from sreseed.domain.models import StrictModel


class ExperimentPolicyConfig(StrictModel):
    allowed_environments: set[EnvironmentKind] = Field(
        default_factory=lambda: {
            EnvironmentKind.LOCAL,
            EnvironmentKind.TEST,
            EnvironmentKind.STAGING,
        }
    )
    allowed_namespaces: set[str] = Field(min_length=1)
    allowed_actions: set[str] = Field(
        default_factory=lambda: {
            "chaos.inject_latency",
            "chaos.inject_error",
            "chaos.pause_container",
            "load.start",
            "load.stop",
            "chaos.clear",
            "kubernetes.scale_deployment",
        }
    )
    max_ttl_seconds: int = Field(default=900, gt=0, le=86_400)
    max_actions: int = Field(default=5, gt=0, le=50)


class PolicyDecision(StrictModel):
    allowed: bool
    violations: list[str] = Field(default_factory=list)


class PolicyViolationError(RuntimeError):
    """Raised when deterministic policy rejects an experiment."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        super().__init__("; ".join(violations))


class ExperimentPolicyEngine:
    """Reject unsafe, unbounded, or out-of-scope experiment specifications."""

    def __init__(self, config: ExperimentPolicyConfig) -> None:
        self._config = config

    def evaluate(self, spec: ExperimentSpec) -> PolicyDecision:
        violations: list[str] = []

        if spec.environment is EnvironmentKind.PRODUCTION:
            violations.append("active experiments are forbidden in production")
        if spec.environment not in self._config.allowed_environments:
            violations.append(f"environment {spec.environment.value} is not allowed")
        if spec.ttl_seconds > self._config.max_ttl_seconds:
            violations.append(
                f"ttl {spec.ttl_seconds}s exceeds limit {self._config.max_ttl_seconds}s"
            )
        if len(spec.actions) > self._config.max_actions:
            violations.append(
                f"action count {len(spec.actions)} exceeds limit {self._config.max_actions}"
            )

        declared_scope = set(spec.namespace_scope)
        out_of_policy_scope = declared_scope - self._config.allowed_namespaces
        if out_of_policy_scope:
            violations.append(
                "namespace scope is not allowed: " + ", ".join(sorted(out_of_policy_scope))
            )

        cleanup_targets = {action.target.identity for action in spec.cleanup_actions}
        active_targets: set[str] = set()
        for action in spec.actions:
            active_targets.add(action.target.identity)
            if action.action not in self._config.allowed_actions:
                violations.append(f"action {action.action} is not allowed")
            if action.target.namespace not in declared_scope:
                violations.append(
                    f"target {action.target.identity} is outside declared namespace scope"
                )
            if action.target.namespace not in self._config.allowed_namespaces:
                violations.append(
                    f"target {action.target.identity} is outside policy namespace scope"
                )
            if action.action in {"shell", "kubectl", "kubernetes.patch"}:
                violations.append(f"arbitrary executor action {action.action} is forbidden")

        missing_cleanup = active_targets - cleanup_targets
        if missing_cleanup:
            violations.append(
                "actions have no cleanup target: " + ", ".join(sorted(missing_cleanup))
            )

        for cleanup in spec.cleanup_actions:
            if cleanup.action not in self._config.allowed_actions:
                violations.append(f"cleanup action {cleanup.action} is not allowed")

        return PolicyDecision(allowed=not violations, violations=sorted(set(violations)))

    def enforce(self, spec: ExperimentSpec) -> None:
        decision = self.evaluate(spec)
        if not decision.allowed:
            raise PolicyViolationError(decision.violations)
