"""SQLite-backed registry with authority separation and append-only audit."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from sreseed.domain import (
    ActorContext,
    AgentPackage,
    AuditEvent,
    AuthorityPlane,
    EvaluationReport,
    InspectionReport,
    InvestigationReport,
    KnowledgeClaim,
    PackageStage,
    PromotionRecord,
    SystemProfile,
    Verdict,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


class RegistryError(RuntimeError):
    """Raised when registry state prevents an operation."""


class AuthorizationError(PermissionError):
    """Raised when one governance plane attempts another plane's action."""


class SQLiteRegistry:
    """Small durable registry suitable for local development and CI."""

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    def initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    system_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    generated_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (system_id, fingerprint)
                );

                CREATE TABLE IF NOT EXISTS claims (
                    claim_id TEXT PRIMARY KEY,
                    system_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS packages (
                    package_id TEXT PRIMARY KEY,
                    system_id TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    version TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    UNIQUE (system_id, domain, version)
                );

                CREATE TABLE IF NOT EXISTS evaluations (
                    report_id TEXT PRIMARY KEY,
                    package_id TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    generated_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    FOREIGN KEY (package_id) REFERENCES packages(package_id)
                );

                CREATE TABLE IF NOT EXISTS promotions (
                    promotion_id TEXT PRIMARY KEY,
                    package_id TEXT NOT NULL,
                    from_stage TEXT NOT NULL,
                    to_stage TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    FOREIGN KEY (package_id) REFERENCES packages(package_id)
                );

                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id TEXT PRIMARY KEY,
                    plane TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );

                CREATE TRIGGER IF NOT EXISTS audit_events_no_update
                BEFORE UPDATE ON audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'audit events are append-only');
                END;

                CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
                BEFORE DELETE ON audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'audit events are append-only');
                END;

                CREATE TABLE IF NOT EXISTS reports (
                    report_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    package_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_messages (
                    message_id TEXT PRIMARY KEY,
                    context TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS chat_messages_by_conversation
                ON chat_messages (context, agent_id, created_at);

                CREATE TABLE IF NOT EXISTS evaluation_schedules (
                    context TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL,
                    next_run_at TEXT,
                    payload TEXT NOT NULL
                );
                """
            )

    def save_profile(self, actor: ActorContext, profile: SystemProfile) -> None:
        self._require(actor, {AuthorityPlane.LEGISLATIVE})
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO profiles
                    (system_id, fingerprint, generated_at, payload)
                VALUES (?, ?, ?, ?)
                """,
                (
                    profile.system_id,
                    profile.fingerprint,
                    profile.generated_at.isoformat(),
                    self._dump(profile),
                ),
            )
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action="profile.saved",
                    subject=f"{profile.system_id}:{profile.fingerprint}",
                ),
            )

    def get_latest_profile(self, system_id: str) -> SystemProfile | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT payload FROM profiles
                WHERE system_id = ?
                ORDER BY generated_at DESC
                LIMIT 1
                """,
                (system_id,),
            ).fetchone()
        return self._load(SystemProfile, row["payload"]) if row else None

    def save_claims(
        self,
        actor: ActorContext,
        claims: Iterable[KnowledgeClaim],
    ) -> None:
        self._require(actor, {AuthorityPlane.LEGISLATIVE})
        claim_list = list(claims)
        with self._connect() as connection:
            for claim in claim_list:
                connection.execute(
                    """
                    INSERT OR REPLACE INTO claims
                        (claim_id, system_id, fingerprint, status, payload)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        claim.claim_id,
                        claim.system_id,
                        claim.applies_to_fingerprint,
                        claim.status.value,
                        self._dump(claim),
                    ),
                )
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action="claims.saved",
                    subject=claim_list[0].system_id if claim_list else "empty",
                    details={"count": len(claim_list)},
                ),
            )

    def get_claims(
        self,
        system_id: str,
        fingerprint: str | None = None,
    ) -> list[KnowledgeClaim]:
        query = "SELECT payload FROM claims WHERE system_id = ?"
        parameters: list[str] = [system_id]
        if fingerprint:
            query += " AND fingerprint = ?"
            parameters.append(fingerprint)
        query += " ORDER BY claim_id"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._load(KnowledgeClaim, row["payload"]) for row in rows]

    def save_candidate(self, actor: ActorContext, package: AgentPackage) -> None:
        self._require(actor, {AuthorityPlane.LEGISLATIVE})
        if package.stage is not PackageStage.CANDIDATE:
            raise RegistryError("legislative plane may only register candidate packages")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO packages
                    (package_id, system_id, domain, version, stage, created_at, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    package.package_id,
                    package.system_id,
                    package.domain,
                    package.version,
                    package.stage.value,
                    package.created_at.isoformat(),
                    self._dump(package),
                ),
            )
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action="package.candidate_registered",
                    subject=package.package_id,
                    details={"version": package.version, "domain": package.domain},
                ),
            )

    def get_package(self, package_id: str) -> AgentPackage | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM packages WHERE package_id = ?",
                (package_id,),
            ).fetchone()
        return self._load(AgentPackage, row["payload"]) if row else None

    def list_packages(
        self,
        *,
        system_id: str | None = None,
        domain: str | None = None,
    ) -> list[AgentPackage]:
        clauses: list[str] = []
        parameters: list[str] = []
        if system_id:
            clauses.append("system_id = ?")
            parameters.append(system_id)
        if domain:
            clauses.append("domain = ?")
            parameters.append(domain)
        query = "SELECT payload FROM packages"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._load(AgentPackage, row["payload"]) for row in rows]

    def get_production_package(self, system_id: str, domain: str) -> AgentPackage | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT payload FROM packages
                WHERE system_id = ? AND domain = ? AND stage = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (system_id, domain, PackageStage.PRODUCTION.value),
            ).fetchone()
        return self._load(AgentPackage, row["payload"]) if row else None

    def save_evaluation(
        self,
        actor: ActorContext,
        report: EvaluationReport,
    ) -> None:
        self._require(actor, {AuthorityPlane.JUDICIAL})
        if self.get_package(report.package_id) is None:
            raise RegistryError(f"unknown package {report.package_id}")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO evaluations
                    (report_id, package_id, verdict, generated_at, payload)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    report.report_id,
                    report.package_id,
                    report.verdict.value,
                    report.generated_at.isoformat(),
                    self._dump(report),
                ),
            )
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action="evaluation.saved",
                    subject=report.package_id,
                    details={
                        "report_id": report.report_id,
                        "verdict": report.verdict.value,
                    },
                ),
            )

    def list_evaluations(self, limit: int = 100) -> list[EvaluationReport]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM evaluations
                ORDER BY generated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._load(EvaluationReport, row["payload"]) for row in rows]

    def get_evaluation(self, report_id: str) -> EvaluationReport | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM evaluations WHERE report_id = ?",
                (report_id,),
            ).fetchone()
        return self._load(EvaluationReport, row["payload"]) if row else None

    def promote(
        self,
        actor: ActorContext,
        *,
        package_id: str,
        report_id: str,
        to_stage: PackageStage,
        approved_by: str | None = None,
    ) -> PromotionRecord:
        package = self.get_package(package_id)
        report = self.get_evaluation(report_id)
        if package is None:
            raise RegistryError(f"unknown package {package_id}")
        if report is None or report.package_id != package_id:
            raise RegistryError("promotion requires an evaluation for this package")
        if report.verdict is not Verdict.PASS:
            raise RegistryError("only a passing evaluation can promote a package")

        allowed_planes = {AuthorityPlane.JUDICIAL}
        if to_stage in {PackageStage.CANARY, PackageStage.PRODUCTION}:
            allowed_planes = {AuthorityPlane.HUMAN}
            if not approved_by:
                raise RegistryError("canary and production promotion require human approval")
        self._require(actor, allowed_planes)

        allowed_transitions = {
            (PackageStage.CANDIDATE, PackageStage.SHADOW),
            (PackageStage.SHADOW, PackageStage.CANARY),
            (PackageStage.SHADOW, PackageStage.PRODUCTION),
            (PackageStage.CANARY, PackageStage.PRODUCTION),
        }
        if (package.stage, to_stage) not in allowed_transitions:
            raise RegistryError(
                f"invalid package transition {package.stage.value} -> {to_stage.value}"
            )

        record = PromotionRecord(
            package_id=package_id,
            from_stage=package.stage,
            to_stage=to_stage,
            verdict=report.verdict,
            evaluation_report_id=report_id,
            approved_by=approved_by,
        )
        with self._connect() as connection:
            if to_stage is PackageStage.PRODUCTION:
                self._retire_current_production(connection, package)
            self._set_package_stage(connection, package, to_stage)
            connection.execute(
                """
                INSERT INTO promotions
                    (promotion_id, package_id, from_stage, to_stage, created_at, payload)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.promotion_id,
                    record.package_id,
                    record.from_stage.value,
                    record.to_stage.value,
                    record.created_at.isoformat(),
                    self._dump(record),
                ),
            )
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action="package.promoted",
                    subject=package_id,
                    details={
                        "from": package.stage.value,
                        "to": to_stage.value,
                        "report_id": report_id,
                        "approved_by": approved_by,
                    },
                ),
            )
        return record

    def rollback(
        self,
        actor: ActorContext,
        *,
        current_package_id: str,
        target_package_id: str,
        reason: str,
    ) -> None:
        self._require(actor, {AuthorityPlane.HUMAN})
        current = self.get_package(current_package_id)
        target = self.get_package(target_package_id)
        if current is None or target is None:
            raise RegistryError("rollback packages must exist")
        if current.stage is not PackageStage.PRODUCTION:
            raise RegistryError("current rollback source is not in production")
        if (current.system_id, current.domain) != (target.system_id, target.domain):
            raise RegistryError("rollback packages must belong to the same system and domain")
        if target.stage is not PackageStage.RETIRED:
            raise RegistryError("rollback target must be a previously retired package")

        with self._connect() as connection:
            self._set_package_stage(connection, current, PackageStage.RETIRED)
            self._set_package_stage(connection, target, PackageStage.PRODUCTION)
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action="package.rolled_back",
                    subject=current_package_id,
                    details={"target": target_package_id, "reason": reason},
                ),
            )

    def save_report(
        self,
        actor: ActorContext,
        report: InspectionReport | InvestigationReport,
    ) -> None:
        self._require(actor, {AuthorityPlane.EXECUTIVE})
        kind = "inspection" if isinstance(report, InspectionReport) else "investigation"
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO reports (report_id, kind, package_id, created_at, payload)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    report.report_id,
                    kind,
                    report.package_id,
                    report.completed_at.isoformat(),
                    self._dump(report),
                ),
            )
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action=f"{kind}.saved",
                    subject=report.report_id,
                    details={"package_id": report.package_id},
                ),
            )

    def list_reports(
        self, limit: int = 100
    ) -> list[tuple[str, InspectionReport | InvestigationReport]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT kind, payload FROM reports
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        loaded: list[tuple[str, InspectionReport | InvestigationReport]] = []
        for row in rows:
            if row["kind"] == "inspection":
                loaded.append(("inspection", self._load(InspectionReport, row["payload"])))
            else:
                loaded.append(("investigation", self._load(InvestigationReport, row["payload"])))
        return loaded

    def get_report(
        self,
        report_id: str,
    ) -> tuple[str, InspectionReport | InvestigationReport] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT kind, payload FROM reports WHERE report_id = ?",
                (report_id,),
            ).fetchone()
        if row is None:
            return None
        if row["kind"] == "inspection":
            return "inspection", self._load(InspectionReport, row["payload"])
        return "investigation", self._load(InvestigationReport, row["payload"])

    def save_task(self, actor: ActorContext, task: BaseModel) -> None:
        self._require(actor, {AuthorityPlane.HUMAN})
        payload = task.model_dump(mode="json")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO tasks (task_id, kind, status, created_at, payload)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(payload["task_id"]),
                    str(payload["kind"]),
                    str(payload["status"]),
                    str(payload["created_at"]),
                    self._dump(task),
                ),
            )
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action="task.recorded",
                    subject=str(payload["task_id"]),
                    details={"kind": payload["kind"], "status": payload["status"]},
                ),
            )

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM tasks
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def save_chat_message(self, actor: ActorContext, message: BaseModel) -> None:
        payload = message.model_dump(mode="json")
        sender = str(payload["sender"])
        allowed = (
            {AuthorityPlane.HUMAN}
            if sender == "operator"
            else {
                AuthorityPlane.LEGISLATIVE,
                AuthorityPlane.EXECUTIVE,
                AuthorityPlane.JUDICIAL,
            }
        )
        self._require(actor, allowed)
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO chat_messages
                    (message_id, context, agent_id, sender, created_at, payload)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(payload["message_id"]),
                    str(payload["context"]),
                    str(payload["agent_id"]),
                    sender,
                    str(payload["created_at"]),
                    self._dump(message),
                ),
            )
            self._insert_audit(
                connection,
                AuditEvent(
                    actor=actor,
                    action="chat.message.recorded",
                    subject=str(payload["message_id"]),
                    details={
                        "agent_id": str(payload["agent_id"]),
                        "context": str(payload["context"]),
                        "sender": sender,
                    },
                ),
            )

    def list_chat_messages(
        self,
        *,
        context: str,
        agent_id: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM (
                    SELECT message_id, created_at, payload
                    FROM chat_messages
                    WHERE context = ? AND agent_id = ?
                    ORDER BY created_at DESC, message_id DESC
                    LIMIT ?
                )
                ORDER BY created_at, message_id
                """,
                (context, agent_id, limit),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def save_evaluation_schedule(self, payload: dict[str, Any]) -> None:
        context = str(payload["context"])
        next_run_at = payload.get("next_run_at")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO evaluation_schedules (context, enabled, next_run_at, payload)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(context) DO UPDATE SET
                    enabled = excluded.enabled,
                    next_run_at = excluded.next_run_at,
                    payload = excluded.payload
                """,
                (
                    context,
                    1 if payload.get("enabled") else 0,
                    None if next_run_at is None else str(next_run_at),
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                ),
            )

    def get_evaluation_schedule(self, context: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM evaluation_schedules WHERE context = ?",
                (context,),
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def list_due_evaluation_schedules(self, now_iso: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM evaluation_schedules
                WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?
                ORDER BY next_run_at
                """,
                (now_iso,),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def list_audit_events(self, limit: int = 100) -> list[AuditEvent]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM audit_events
                ORDER BY occurred_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._load(AuditEvent, row["payload"]) for row in rows]

    def record_audit(
        self,
        actor: ActorContext,
        *,
        action: str,
        subject: str,
        details: dict[str, Any] | None = None,
    ) -> AuditEvent:
        event = AuditEvent(
            actor=actor,
            action=action,
            subject=subject,
            details=details or {},
        )
        with self._connect() as connection:
            self._insert_audit(connection, event)
        return event

    def _retire_current_production(
        self,
        connection: sqlite3.Connection,
        package: AgentPackage,
    ) -> None:
        rows = connection.execute(
            """
            SELECT payload FROM packages
            WHERE system_id = ? AND domain = ? AND stage = ?
            """,
            (package.system_id, package.domain, PackageStage.PRODUCTION.value),
        ).fetchall()
        for row in rows:
            current = self._load(AgentPackage, row["payload"])
            self._set_package_stage(connection, current, PackageStage.RETIRED)

    def _set_package_stage(
        self,
        connection: sqlite3.Connection,
        package: AgentPackage,
        stage: PackageStage,
    ) -> None:
        updated = package.model_copy(update={"stage": stage})
        connection.execute(
            "UPDATE packages SET stage = ?, payload = ? WHERE package_id = ?",
            (stage.value, self._dump(updated), package.package_id),
        )

    def _insert_audit(
        self,
        connection: sqlite3.Connection,
        event: AuditEvent,
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_events
                (event_id, plane, actor_id, action, subject, occurred_at, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.actor.plane.value,
                event.actor.actor_id,
                event.action,
                event.subject,
                event.occurred_at.isoformat(),
                self._dump(event),
            ),
        )

    def _require(
        self,
        actor: ActorContext,
        allowed: set[AuthorityPlane],
    ) -> None:
        if actor.plane not in allowed:
            expected = ", ".join(sorted(item.value for item in allowed))
            raise AuthorizationError(
                f"{actor.plane.value} actor cannot perform this operation; expected {expected}"
            )

    @staticmethod
    def _dump(model: BaseModel) -> str:
        return json.dumps(
            model.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @staticmethod
    def _load(model_type: type[ModelT], payload: str) -> ModelT:
        return model_type.model_validate(json.loads(payload))
