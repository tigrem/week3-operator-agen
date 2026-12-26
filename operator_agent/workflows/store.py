"""Durable workflow, checkpoint and lease store (SQLite, schema version 1)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..identifiers import canonical_json, sha256_hex
from .errors import (
    CheckpointIntegrityError,
    WorkflowVersionMismatchError,
    InvalidWorkflowError,
    LeaseExpiredError,
    LeaseNotFoundError,
    NotOwnerError,
    UnknownStepError,
    UnknownWorkflowError,
)

SCHEMA_VERSION = 1

_STEP_KINDS = frozenset({"internal", "external", "approval"})

# Permitted workflow state transitions. Terminal states have no outgoing edges.
_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"running", "paused", "cancelled"}),
    "running": frozenset(
        {"waiting_external", "waiting_approval", "paused", "failed", "completed"}
    ),
    "waiting_external": frozenset({"running", "failed", "cancelled"}),
    "waiting_approval": frozenset({"running", "failed", "cancelled"}),
    "paused": frozenset({"running", "cancelled"}),
}
_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})

_REQUIRED_WORKFLOW_FIELDS = (
    "id",
    "type",
    "version",
    "product_id",
    "owner_id",
    "correlation_id",
)


def now_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidWorkflowError(f"{field} must be a non-empty string")
    return value


def iso_now(clock) -> datetime:
    return clock()


class WorkflowStore:
    """SQLite-backed store for workflow runs, steps, checkpoints and leases."""

    def __init__(self, state_dir: str | Path, *, clock=None) -> None:
        self._dir = Path(state_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._db_path = self._dir / "workflows.sqlite3"
        self._clock = clock
        connection = self._connect()
        connection.close()

    # ------------------------------------------------------------- internals

    @contextmanager
    def _connection(self):
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self._db_path), timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(timezone.utc)

    def _iso(self) -> str:
        return now_iso(self._now())

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS workflow_runs (
                workflow_id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                version TEXT NOT NULL,
                product_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                correlation_id TEXT NOT NULL,
                state TEXT NOT NULL,
                current_step TEXT,
                failure_reason TEXT,
                paused_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflow_steps (
                workflow_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                kind TEXT NOT NULL,
                spec_json TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                result_json TEXT,
                completed_at TEXT,
                PRIMARY KEY (workflow_id, step_id)
            );
            CREATE TABLE IF NOT EXISTS checkpoints (
                workflow_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                step_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                integrity_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (workflow_id, seq)
            );
            CREATE TABLE IF NOT EXISTS workflow_leases (
                lease_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                step_id TEXT,
                worker_id TEXT NOT NULL,
                lease_token TEXT NOT NULL,
                lease_until TEXT NOT NULL,
                state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflow_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workflow_id TEXT,
                event TEXT NOT NULL,
                record_id TEXT,
                reason TEXT,
                details_json TEXT NOT NULL,
                correlation_id TEXT
            );
            """
        )
        row = conn.execute("PRAGMA user_version").fetchone()
        if row is None or row[0] < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()

    # ------------------------------------------------------------- workflow CRUD

    def create_workflow(
        self,
        workflow_id: str,
        *,
        type: str,
        version: str,
        product_id: str,
        owner_id: str,
        correlation_id: str,
        steps: Iterable[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        for field in _REQUIRED_WORKFLOW_FIELDS:
            value = {"id": workflow_id, "type": type, "version": version,
                     "product_id": product_id, "owner_id": owner_id,
                     "correlation_id": correlation_id}[field]
            _require_nonempty_str(value, field)
        if not isinstance(steps, (list, tuple)) or not steps:
            raise InvalidWorkflowError("workflow requires at least one step")
        step_ids: set[str] = set()
        ordered: list[tuple[int, str, str, dict[str, Any]]] = []
        for index, step in enumerate(steps):
            if not isinstance(step, Mapping):
                raise InvalidWorkflowError("step must be a mapping")
            step_id = _require_nonempty_str(step.get("id"), "step id")
            kind = step.get("kind")
            if kind not in _STEP_KINDS:
                raise InvalidWorkflowError(f"step {step_id!r} has unknown kind {kind!r}")
            if step_id in step_ids:
                raise InvalidWorkflowError(f"duplicate step id {step_id!r}")
            step_ids.add(step_id)
            spec = {k: v for k, v in step.items() if k not in ("id", "kind")}
            ordered.append((index, step_id, kind, spec))
        now = self._iso()
        with self._connection() as conn:
            self._ensure_schema(conn)
            if conn.execute(
                "SELECT 1 FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
            ).fetchone() is not None:
                raise InvalidWorkflowError(f"workflow already exists {workflow_id!r}")
            conn.execute(
                "INSERT INTO workflow_runs "
                "(workflow_id, type, version, product_id, owner_id, correlation_id, "
                "state, current_step, failure_reason, paused_reason, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, NULL, ?, ?)",
                (workflow_id, type, version, product_id, owner_id, correlation_id, now, now),
            )
            for index, step_id, kind, spec in ordered:
                conn.execute(
                    "INSERT INTO workflow_steps "
                    "(workflow_id, step_id, ordinal, kind, spec_json, status) "
                    "VALUES (?, ?, ?, ?, ?, 'pending')",
                    (workflow_id, step_id, index, kind, canonical_json(spec)),
                )
            self._audit(
                conn,
                workflow_id=workflow_id,
                event="workflow_created",
                record_id=workflow_id,
                details={
                    "type": type,
                    "version": version,
                    "step_ids": [s[1] for s in ordered],
                },
                correlation_id=correlation_id,
            )
        return self.get_workflow(workflow_id)

    def get_workflow(self, workflow_id: str) -> dict[str, Any]:
        with self._connection() as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if row is None:
                raise UnknownWorkflowError(f"unknown workflow {workflow_id!r}")
            return self._workflow_to_dict(row, conn=conn)

    def list_workflows(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            self._ensure_schema(conn)
            rows = conn.execute("SELECT * FROM workflow_runs ORDER BY workflow_id").fetchall()
            return [self._workflow_to_dict(row, conn=conn) for row in rows]

    def verify_version(self, workflow_id: str, version: str) -> dict[str, Any]:
        workflow = self.get_workflow(workflow_id)
        if workflow["version"] != version:
            raise WorkflowVersionMismatchError(
                f"workflow {workflow_id!r} version {workflow['version']!r} "
                f"does not match requested {version!r}"
            )
        return workflow

    # -------------------------------------------------------------- transitions

    def transition(
        self,
        workflow_id: str,
        to_state: str,
        *,
        actor_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        workflow = self.get_workflow(workflow_id)
        current = workflow["state"]
        if to_state not in _ALLOWED_TRANSITIONS.get(current, frozenset()):
            raise InvalidWorkflowError(f"invalid transition {current} -> {to_state}")
        if to_state in _TERMINAL_STATES and not reason:
            raise InvalidWorkflowError(f"terminal transition {to_state} requires a reason")
        now = self._iso()
        with self._connection() as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if row is None or row["state"] != current:
                raise InvalidWorkflowError(f"workflow {workflow_id!r} state changed")
            conn.execute(
                "UPDATE workflow_runs SET state = ?, updated_at = ?, "
                "failure_reason = CASE WHEN ? = 'failed' THEN ? ELSE failure_reason END, "
                "paused_reason = CASE WHEN ? = 'paused' THEN ? ELSE paused_reason END "
                "WHERE workflow_id = ?",
                (to_state, now, to_state, reason or row["failure_reason"],
                 to_state, reason or row["paused_reason"], workflow_id),
            )
            self._audit(
                conn,
                workflow_id=workflow_id,
                event="workflow_state_changed",
                record_id=workflow_id,
                reason=reason,
                details={"from": current, "to": to_state},
                correlation_id=workflow["correlation_id"],
            )
        return self.get_workflow(workflow_id)

    # ------------------------------------------------------------------- steps

    def get_step(self, workflow_id: str, step_id: str) -> dict[str, Any]:
        with self._connection() as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM workflow_steps WHERE workflow_id = ? AND step_id = ?",
                (workflow_id, step_id),
            ).fetchone()
            if row is None:
                raise UnknownStepError(f"unknown step {step_id!r} in {workflow_id!r}")
            return self._step_to_dict(row)

    def list_steps(self, workflow_id: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            self._ensure_schema(conn)
            rows = conn.execute(
                "SELECT * FROM workflow_steps WHERE workflow_id = ? ORDER BY ordinal",
                (workflow_id,),
            ).fetchall()
            return [self._step_to_dict(row) for row in rows]

    def _step_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["spec"] = json.loads(data.pop("spec_json"))
        if data.get("result_json") is not None:
            data["result"] = json.loads(data.pop("result_json"))
        else:
            data.pop("result_json", None)
        return data

    def set_step_status(
        self,
        workflow_id: str,
        step_id: str,
        status: str,
        *,
        result: Mapping[str, Any] | None = None,
        attempts: int | None = None,
    ) -> dict[str, Any]:
        if status not in ("running", "completed", "failed"):
            raise InvalidWorkflowError(f"invalid step status {status!r}")
        with self._connection() as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM workflow_steps WHERE workflow_id = ? AND step_id = ?",
                (workflow_id, step_id),
            ).fetchone()
            if row is None:
                raise UnknownStepError(f"unknown step {step_id!r} in {workflow_id!r}")
            current = row["status"]
            if current == "completed":
                raise InvalidWorkflowError(f"step {step_id!r} is already completed")
            if current == "failed":
                raise InvalidWorkflowError(f"step {step_id!r} is failed")
            if current == "pending" and status != "running":
                raise InvalidWorkflowError(
                    f"step {step_id!r} must be running before {status}"
                )
            if current == "running" and status not in ("completed", "failed"):
                raise InvalidWorkflowError(
                    f"running step {step_id!r} can only be completed or failed"
                )
            if status in ("completed", "failed") and attempts is None:
                attempts = max(row["attempts"] or 0, 1)
            conn.execute(
                "UPDATE workflow_steps SET status = ?, attempts = ?, result_json = ? "
                "WHERE workflow_id = ? AND step_id = ?",
                (
                    status,
                    row["attempts"] if attempts is None else attempts,
                    canonical_json(dict(result or {})) if result is not None else row["result_json"],
                    workflow_id,
                    step_id,
                ),
            )
            if status in ("completed", "failed"):
                conn.execute(
                    "UPDATE workflow_steps SET completed_at = ? "
                    "WHERE workflow_id = ? AND step_id = ?",
                    (self._iso(), workflow_id, step_id),
                )
            self._audit(
                conn,
                workflow_id=workflow_id,
                event=f"step_{status}",
                record_id=step_id,
                details={"status": status, "attempts": status in ("completed", "failed")},
                correlation_id=None,
            )
        return self.get_step(workflow_id, step_id)

    # ------------------------------------------------------------- checkpoints

    def save_checkpoint(
        self,
        workflow_id: str,
        seq: int,
        step_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(seq, int) or seq < 1:
            raise InvalidWorkflowError("checkpoint seq must be a positive integer")
        payload = dict(payload)
        payload["seq"] = seq
        payload["step_id"] = step_id
        payload["workflow_id"] = workflow_id
        integrity = sha256_hex(canonical_json(payload))
        with self._connection() as conn:
            self._ensure_schema(conn)
            exists = conn.execute(
                "SELECT 1 FROM workflow_steps WHERE workflow_id = ? AND step_id = ?",
                (workflow_id, step_id),
            ).fetchone()
            if exists is None:
                raise InvalidWorkflowError(f"unknown step {step_id!r} in {workflow_id!r}")
            conn.execute(
                "INSERT INTO checkpoints "
                "(workflow_id, seq, step_id, payload_json, integrity_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    workflow_id,
                    seq,
                    step_id,
                    canonical_json(payload),
                    integrity,
                    self._iso(),
                ),
            )
            self._audit(
                conn,
                workflow_id=workflow_id,
                event="checkpoint_saved",
                record_id=step_id,
                details={"seq": seq, "step_id": step_id, "integrity_hash": integrity},
                correlation_id=payload.get("correlation_id"),
            )
        return {
            "workflow_id": workflow_id,
            "seq": seq,
            "step_id": step_id,
            "payload": payload,
            "integrity_hash": integrity,
        }

    def get_checkpoint(self, workflow_id: str, seq: int) -> dict[str, Any]:
        with self._connection() as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE workflow_id = ? AND seq = ?",
                (workflow_id, seq),
            ).fetchone()
            if row is None:
                raise CheckpointIntegrityError(
                    f"missing checkpoint {seq} for workflow {workflow_id!r}"
                )
            payload = json.loads(row["payload_json"])
            expected = sha256_hex(canonical_json(payload))
            if expected != row["integrity_hash"]:
                raise CheckpointIntegrityError(
                    f"checkpoint {seq} for workflow {workflow_id!r} is corrupted"
                )
            return {
                "workflow_id": workflow_id,
                "seq": seq,
                "step_id": row["step_id"],
                "payload": payload,
                "integrity_hash": row["integrity_hash"],
            }

    def list_checkpoints(self, workflow_id: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            self._ensure_schema(conn)
            rows = conn.execute(
                "SELECT * FROM checkpoints WHERE workflow_id = ? ORDER BY seq",
                (workflow_id,),
            ).fetchall()
            return [
                {
                    "workflow_id": workflow_id,
                    "seq": row["seq"],
                    "step_id": row["step_id"],
                    "payload": json.loads(row["payload_json"]),
                    "integrity_hash": row["integrity_hash"],
                }
                for row in rows
            ]

    # ------------------------------------------------------------------ leases

    @staticmethod
    def _require_lease_seconds(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise InvalidWorkflowError("lease_seconds must be a positive integer")
        return value

    def _ensure_workflow_row(self, conn: sqlite3.Connection, workflow_id: str) -> None:
        row = conn.execute(
            "SELECT 1 FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
        ).fetchone()
        if row is None:
            raise UnknownWorkflowError(f"unknown workflow {workflow_id!r}")

    def create_lease(
        self,
        workflow_id: str,
        step_id: str | None,
        *,
        worker_id: str,
        lease_seconds: int = 30,
    ) -> dict[str, Any]:
        _require_nonempty_str(worker_id, "worker_id")
        lease_seconds = self._require_lease_seconds(lease_seconds)
        lease_id = f"lease-{self._now_ns()}-{workflow_id}-{uuid.uuid4().hex[:6]}"
        now = self._now()
        lease_until = now + timedelta(seconds=lease_seconds)
        with self._connection() as conn:
            self._ensure_schema(conn)
            self._ensure_workflow_row(conn, workflow_id)
            if step_id is not None:
                step = conn.execute(
                    "SELECT step_id FROM workflow_steps WHERE workflow_id = ? AND step_id = ?",
                    (workflow_id, step_id),
                ).fetchone()
                if step is None:
                    raise UnknownStepError(f"unknown step {step_id!r} in {workflow_id!r}")
            conn.execute(
                "INSERT INTO workflow_leases "
                "(lease_id, workflow_id, step_id, worker_id, lease_token, lease_until, state) "
                "VALUES (?, ?, ?, ?, ?, ?, 'leased')",
                (
                    lease_id,
                    workflow_id,
                    step_id,
                    worker_id,
                    f"token-{lease_id}",
                    now_iso(lease_until),
                ),
            )
            self._audit(
                conn,
                workflow_id=workflow_id,
                event="lease_created",
                record_id=lease_id,
                details={
                    "worker_id": worker_id,
                    "step_id": step_id,
                    "lease_until": now_iso(lease_until),
                },
            )
        return {
            "lease_id": lease_id,
            "workflow_id": workflow_id,
            "step_id": step_id,
            "worker_id": worker_id,
            "lease_token": f"token-{lease_id}",
            "lease_until": now_iso(lease_until),
        }

    def heartbeat(self, lease_id: str, *, lease_seconds: int = 30) -> dict[str, Any]:
        lease_seconds = self._require_lease_seconds(lease_seconds)
        with self._connection() as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM workflow_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if row is None or row["state"] != "leased":
                raise LeaseNotFoundError(f"lease {lease_id!r} is not leased")
            now = self._now()
            if now_iso(now) >= row["lease_until"]:
                conn.execute(
                    "UPDATE workflow_leases SET state = 'expired' WHERE lease_id = ?",
                    (lease_id,),
                )
                self._audit(
                    conn,
                    workflow_id=row["workflow_id"],
                    event="lease_expired",
                    record_id=lease_id,
                    reason="heartbeat_after_expiry",
                    details={"worker_id": row["worker_id"], "step_id": row["step_id"]},
                )
                conn.commit()
                raise LeaseExpiredError(f"lease {lease_id!r} has expired")
            until = now + timedelta(seconds=lease_seconds)
            conn.execute(
                "UPDATE workflow_leases SET lease_until = ? WHERE lease_id = ?",
                (now_iso(until), lease_id),
            )
            self._audit(
                conn,
                workflow_id=row["workflow_id"],
                event="lease_heartbeat",
                record_id=lease_id,
                details={"worker_id": row["worker_id"], "lease_until": now_iso(until)},
            )
        return {"lease_id": lease_id, "lease_until": now_iso(until)}

    def release_lease(self, lease_id: str, *, worker_id: str | None = None) -> None:
        with self._connection() as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM workflow_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if row is None:
                raise LeaseNotFoundError(f"lease {lease_id!r} not found")
            if worker_id is not None and row["worker_id"] != worker_id:
                raise NotOwnerError(
                    f"worker {worker_id!r} does not own lease {lease_id!r}"
                )
            if row["state"] != "leased":
                return
            conn.execute(
                "UPDATE workflow_leases SET state = 'released' WHERE lease_id = ?",
                (lease_id,),
            )
            self._audit(
                conn,
                workflow_id=row["workflow_id"],
                event="lease_released",
                record_id=lease_id,
                details={"worker_id": row["worker_id"], "step_id": row["step_id"]},
            )

    def _reclaim_expired_in_conn(
        self, conn: sqlite3.Connection, now: datetime, *, workflow_id: str | None = None
    ) -> list[str]:
        cutoff = now_iso(now)
        if workflow_id is None:
            rows = conn.execute(
                "SELECT * FROM workflow_leases WHERE state = 'leased' AND lease_until <= ?",
                (cutoff,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM workflow_leases WHERE state = 'leased' "
                "AND lease_until <= ? AND workflow_id = ?",
                (cutoff, workflow_id),
            ).fetchall()
        expired: list[str] = []
        for row in rows:
            lease_id = row["lease_id"]
            conn.execute(
                "UPDATE workflow_leases SET state = 'expired' WHERE lease_id = ?",
                (lease_id,),
            )
            self._audit(
                conn,
                workflow_id=row["workflow_id"],
                event="lease_expired",
                record_id=lease_id,
                reason="lease_ttl_elapsed",
                details={
                    "cutoff": cutoff,
                    "previous_worker_id": row["worker_id"],
                    "step_id": row["step_id"],
                    "lease_until": row["lease_until"],
                    "ownership_change": True,
                },
            )
            expired.append(lease_id)
        return expired

    def claim_lease(
        self,
        workflow_id: str,
        *,
        worker_id: str,
        lease_seconds: int = 30,
        step_id: str | None = None,
    ) -> dict[str, Any] | None:
        _require_nonempty_str(worker_id, "worker_id")
        lease_seconds = self._require_lease_seconds(lease_seconds)
        with self._connection() as conn:
            self._ensure_schema(conn)
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute(
                "SELECT state FROM workflow_runs WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            if run is None or run["state"] in _TERMINAL_STATES:
                return None
            now = self._now()
            cutoff = now_iso(now)
            # Expired leases are reclaimed inside the same serialized
            # transaction so a dead worker can never block or share a step.
            self._reclaim_expired_in_conn(conn, now, workflow_id=workflow_id)
            if step_id is not None:
                step = conn.execute(
                    "SELECT step_id, status FROM workflow_steps "
                    "WHERE workflow_id = ? AND step_id = ?",
                    (workflow_id, step_id),
                ).fetchone()
                if step is None:
                    raise UnknownStepError(f"unknown step {step_id!r} in {workflow_id!r}")
                if step["status"] not in ("pending", "running"):
                    return None
                active = conn.execute(
                    "SELECT 1 FROM workflow_leases WHERE workflow_id = ? AND step_id = ? "
                    "AND state = 'leased' AND lease_until > ?",
                    (workflow_id, step_id, cutoff),
                ).fetchone()
                if active is not None:
                    return None
            else:
                # Workflow-level claim: refuse while any step of this workflow
                # still has a live lease so two workers never drive the same
                # workflow state machine concurrently.
                active = conn.execute(
                    "SELECT 1 FROM workflow_leases WHERE workflow_id = ? "
                    "AND state = 'leased' AND lease_until > ? LIMIT 1",
                    (workflow_id, cutoff),
                ).fetchone()
                if active is not None:
                    return None
                step = conn.execute(
                    "SELECT step_id, status FROM workflow_steps WHERE workflow_id = ? "
                    "AND status IN ('pending', 'running') "
                    "ORDER BY ordinal LIMIT 1",
                    (workflow_id,),
                ).fetchone()
                if step is None:
                    return None
            previous = conn.execute(
                "SELECT COUNT(*) AS n FROM workflow_leases "
                "WHERE workflow_id = ? AND step_id = ?",
                (workflow_id, step["step_id"]),
            ).fetchone()
            had_previous = bool(previous and previous["n"])
            lease_id = (
                f"lease-{now.strftime('%Y%m%d%H%M%S%f')}-"
                f"{workflow_id}-{worker_id}-{uuid.uuid4().hex[:6]}"
            )
            lease_until = now + timedelta(seconds=lease_seconds)
            conn.execute(
                "INSERT INTO workflow_leases "
                "(lease_id, workflow_id, step_id, worker_id, lease_token, lease_until, state) "
                "VALUES (?, ?, ?, ?, ?, ?, 'leased')",
                (
                    lease_id,
                    workflow_id,
                    step["step_id"],
                    worker_id,
                    f"token-{lease_id}",
                    now_iso(lease_until),
                ),
            )
            self._audit(
                conn,
                workflow_id=workflow_id,
                event="lease_claimed",
                record_id=lease_id,
                details={
                    "worker_id": worker_id,
                    "step_id": step["step_id"],
                    "step_status": step["status"],
                    "lease_until": now_iso(lease_until),
                    "previous_lease_existed": had_previous,
                    "ownership_change": had_previous,
                },
            )
            return {
                "lease_id": lease_id,
                "workflow_id": workflow_id,
                "step_id": step["step_id"],
                "worker_id": worker_id,
                "lease_token": f"token-{lease_id}",
                "lease_until": now_iso(lease_until),
            }

    def list_leases(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            self._ensure_schema(conn)
            rows = conn.execute("SELECT * FROM workflow_leases ORDER BY lease_id").fetchall()
            return [dict(row) for row in rows]

    def list_audit(self, *, workflow_id: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as conn:
            self._ensure_schema(conn)
            if workflow_id is None:
                rows = conn.execute(
                    "SELECT * FROM workflow_audit ORDER BY id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workflow_audit WHERE workflow_id = ? ORDER BY id",
                    (workflow_id,),
                ).fetchall()
            return [
                {
                    "id": row["id"],
                    "workflow_id": row["workflow_id"],
                    "event": row["event"],
                    "record_id": row["record_id"],
                    "reason": row["reason"],
                    "details": json.loads(row["details_json"]),
                    "correlation_id": row["correlation_id"],
                }
                for row in rows
            ]

    def reclaim_expired_leases(self, *, now: datetime | None = None) -> list[str]:
        now = now if now is not None else self._now()
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise InvalidWorkflowError("now must be a timezone-aware datetime")
        with self._connection() as conn:
            self._ensure_schema(conn)
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            return self._reclaim_expired_in_conn(conn, now)

    # ------------------------------------------------------------- helpers

    def record_audit(
        self,
        *,
        workflow_id: str | None,
        event: str,
        record_id: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> None:
        """Append a public audit event (used for recovery bookkeeping)."""
        with self._connection() as conn:
            self._ensure_schema(conn)
            self._audit(
                conn,
                workflow_id=workflow_id,
                event=event,
                record_id=record_id,
                reason=reason,
                details=details,
                correlation_id=correlation_id,
            )

    def _audit(
        self,
        conn: sqlite3.Connection,
        *,
        workflow_id: str | None,
        event: str,
        record_id: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO workflow_audit "
            "(workflow_id, event, record_id, reason, details_json, correlation_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                workflow_id,
                event,
                record_id,
                reason,
                canonical_json(dict(details or {})),
                correlation_id,
            ),
        )

    def _workflow_to_dict(self, row: sqlite3.Row, conn: sqlite3.Connection) -> dict[str, Any]:
        data = dict(row)
        steps = []
        step_rows = conn.execute(
            "SELECT * FROM workflow_steps WHERE workflow_id = ? ORDER BY ordinal",
            (data["workflow_id"],),
        ).fetchall()
        for step_row in step_rows:
            step = dict(step_row)
            step["spec"] = json.loads(step.pop("spec_json"))
            steps.append(step)
        data["steps"] = steps
        return data

    def _now_ns(self) -> str:
        import time

        return f"{time.time_ns():x}"
