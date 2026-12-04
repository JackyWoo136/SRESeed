"""Durable availability episodes and their independently tracked SOP dispatch."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sreseed.storage import SQLiteRegistry


class AlertCenter:
    def __init__(self, registry: SQLiteRegistry) -> None:
        self.path = registry.path
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS console_alerts (
                    alert_id TEXT PRIMARY KEY, context TEXT NOT NULL, namespace TEXT NOT NULL,
                    service TEXT NOT NULL, kind TEXT NOT NULL, summary TEXT NOT NULL,
                    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, resolved_at TEXT,
                    status TEXT NOT NULL DEFAULT 'firing',
                    dispatch_status TEXT NOT NULL DEFAULT 'pending',
                    claimed_at TEXT, result TEXT, error TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS console_alert_episode
                    ON console_alerts(context, namespace, service, kind) WHERE status = 'firing';
                CREATE INDEX IF NOT EXISTS console_alert_history
                    ON console_alerts(context, namespace, last_seen DESC);
            """)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        record.pop("claimed_at")
        if record["result"]:
            record["result"] = json.loads(record["result"])
        return record

    def observe(
        self, context: str, namespace: str, service: str, kind: str, summary: str
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._connection() as db:
            row = db.execute(
                """INSERT INTO console_alerts
                   (alert_id, context, namespace, service, kind, summary, first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(context, namespace, service, kind) WHERE status='firing'
                   DO UPDATE SET last_seen=excluded.last_seen, summary=excluded.summary
                   RETURNING *""",
                (f"alert_{uuid4().hex}", context, namespace, service, kind, summary, now, now),
            ).fetchone()
            return self._decode(row)

    def resolve_missing(
        self,
        context: str,
        namespace: str,
        active: set[tuple[str, str]],
        observed_services: set[str],
    ) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT alert_id, service, kind FROM console_alerts
                   WHERE context=? AND namespace=? AND status='firing'""",
                (context, namespace),
            )
            now = datetime.now(UTC).isoformat()
            db.executemany(
                "UPDATE console_alerts SET status='resolved', resolved_at=? WHERE alert_id=?",
                [
                    (now, row["alert_id"])
                    for row in rows
                    if row["service"] in observed_services
                    and (row["service"], row["kind"]) not in active
                ],
            )

    def list_alerts(self, context: str, namespace: str) -> list[dict[str, Any]]:
        with self._connection() as db:
            return [
                self._decode(row)
                for row in db.execute(
                    """SELECT * FROM console_alerts WHERE context=? AND namespace=?
                       ORDER BY status, last_seen DESC LIMIT 200""",
                    (context, namespace),
                )
            ]

    def dispatch_pending(
        self, context: str, handler: Callable[[dict[str, Any]], dict[str, Any] | None]
    ) -> None:
        # Claim in a short transaction, not while the child is reading Kubernetes.
        eligible = """status='firing' AND
            (dispatch_status IN ('pending','unrouted','failed') OR
             (dispatch_status='running' AND claimed_at < ?))"""
        cutoff = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        with self._connection() as db:
            ids = [
                row["alert_id"]
                for row in db.execute(
                    f"SELECT alert_id FROM console_alerts WHERE context=? AND {eligible}",
                    (context, cutoff),
                )
            ]
        for alert_id in ids:
            claim = datetime.now(UTC).isoformat()
            with self._connection() as db:
                row = db.execute(
                    f"""UPDATE console_alerts SET dispatch_status='running', claimed_at=?, error=NULL
                        WHERE alert_id=? AND {eligible} RETURNING *""",
                    (claim, alert_id, cutoff),
                ).fetchone()
            if row is None:
                continue
            result = error = None
            try:
                signal = {
                    key: row[key]
                    for key in ("alert_id", "context", "namespace", "service", "kind", "summary")
                }
                result = handler(signal)
                status = "unrouted" if result is None else "completed"
            except Exception as exc:
                status, error = "failed", str(exc)
            with self._connection() as db:
                db.execute(
                    """UPDATE console_alerts SET dispatch_status=?, result=?, error=?, claimed_at=NULL
                       WHERE alert_id=? AND claimed_at=?""",
                    (
                        status,
                        json.dumps(result) if result is not None else None,
                        error,
                        alert_id,
                        claim,
                    ),
                )
