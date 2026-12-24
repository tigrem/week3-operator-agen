"""SQLite-backed durable control-plane store.

Every write runs inside an explicit ``BEGIN IMMEDIATE`` transaction. A fresh
connection is opened per operation so a new process (or a new ``ControlPlane``
on the same state directory) reads exactly the durable state. Ledger state
changes are guarded by explicit transition rules and SQL ``WHERE`` clauses.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from .identifiers import canonical_json

_UNSET = object()

LEDGER_STATES = ("intent", "in_flight", "confirmed", "uncertain", "failed")
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "intent": frozenset({"in_flight", "failed", "uncertain"}),
    "in_flight": frozenset({"confirmed", "failed", "uncertain"}),
    "confirmed": frozenset(),
    "failed": frozenset(),
    "uncertain": frozenset(),
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ledger (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL CHECK (action IN ('send_message', 'submit_order')),
    target TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('intent', 'in_flight', 'confirmed', 'uncertain', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    external_ref TEXT,
    result_json TEXT,
    request_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    policy_decision_json TEXT NOT NULL,
    approval_id TEXT,
    correlation_id TEXT NOT NULL,
    order_id TEXT UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE REFERENCES ledger(idempotency_key),
    run_id TEXT NOT NULL UNIQUE,
    pilot_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('new_product', 'change')),
    submission_state TEXT NOT NULL CHECK (submission_state IN ('intent', 'confirmed', 'failed', 'uncertain')),
    payload_json TEXT NOT NULL,
    factory_state_json TEXT,
    live INTEGER NOT NULL DEFAULT 0 CHECK (live IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policy_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correlation_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN ('act', 'act_and_tell', 'wait_for_approval', 'never')),
    rule_ids_json TEXT NOT NULL,
    raw_response_json TEXT,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    consumed_by_key TEXT,
    consumed_at TEXT,
    correlation_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kill_switch (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    engaged INTEGER NOT NULL CHECK (engaged IN (0, 1)),
    actor_id TEXT,
    reason TEXT,
    updated_at TEXT NOT NULL,
    correlation_id TEXT
);

CREATE TABLE IF NOT EXISTS opt_outs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id TEXT NOT NULL,
    source TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    correlation_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    event TEXT NOT NULL,
    action TEXT,
    target TEXT,
    reason TEXT,
    details_json TEXT NOT NULL,
    correlation_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_ledger_state ON ledger(state, seq);
CREATE INDEX IF NOT EXISTS idx_audit_correlation ON audit_events(correlation_id);
CREATE INDEX IF NOT EXISTS idx_opt_outs_person ON opt_outs(person_id);
"""


class StoreError(RuntimeError):
    """Base class for durable store rule violations."""


class InvalidStateTransition(StoreError):
    """A ledger transition is not allowed from the current state."""


class DuplicateLedgerKey(StoreError):
    """An idempotency key already exists in the ledger."""


class DuplicateApproval(StoreError):
    """An approval id already exists."""


class OrderNotFound(StoreError, KeyError):
    """No order exists for the requested order id."""


def _dump(value: Any) -> str:
    return canonical_json(value)


def _ledger_dict(row: sqlite3.Row) -> dict[str, Any]:
    result_json = row["result_json"]
    policy_json = row["policy_decision_json"]
    return {
        "idempotency_key": row["idempotency_key"],
        "action": row["action"],
        "target": row["target"],
        "state": row["state"],
        "attempts": row["attempts"],
        "external_ref": row["external_ref"],
        "result": json.loads(result_json) if result_json is not None else None,
        "request": json.loads(row["request_json"]),
        "payload_hash": row["payload_hash"],
        "policy_decision": json.loads(policy_json) if policy_json is not None else None,
        "approval_id": row["approval_id"],
        "correlation_id": row["correlation_id"],
        "order_id": row["order_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _order_dict(row: sqlite3.Row) -> dict[str, Any]:
    factory_json = row["factory_state_json"]
    return {
        "order_id": row["order_id"],
        "idempotency_key": row["idempotency_key"],
        "run_id": row["run_id"],
        "pilot_id": row["pilot_id"],
        "product_id": row["product_id"],
        "kind": row["kind"],
        "submission_state": row["submission_state"],
        "payload": json.loads(row["payload_json"]),
        "factory_state": json.loads(factory_json) if factory_json is not None else None,
        "live": bool(row["live"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _approval_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "approval_id": row["approval_id"],
        "action": row["action"],
        "target": row["target"],
        "payload_hash": row["payload_hash"],
        "payload": json.loads(row["payload_json"]),
        "approved_by": row["approved_by"],
        "expires_at": row["expires_at"],
        "created_at": row["created_at"],
        "consumed_by_key": row["consumed_by_key"],
        "consumed_at": row["consumed_at"],
        "correlation_id": row["correlation_id"],
    }


def _audit_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "timestamp": row["timestamp"],
        "event": row["event"],
        "action": row["action"],
        "target": row["target"],
        "reason": row["reason"],
        "details": json.loads(row["details_json"]),
        "correlation_id": row["correlation_id"],
    }


class StoreTransaction:
    """Methods available inside an explicit store transaction."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection

    def append_audit(
        self,
        *,
        timestamp: str,
        event: str,
        action: str | None = None,
        target: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO audit_events
                (timestamp, event, action, target, reason, details_json, correlation_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                timestamp,
                event,
                action,
                target,
                reason,
                _dump(dict(details or {})),
                correlation_id,
            ),
        )

    def insert_policy_decision(
        self,
        *,
        correlation_id: str,
        idempotency_key: str,
        action: str,
        target: str,
        payload_hash: str,
        tier: str,
        rule_ids: list[str],
        raw_response: Any,
        allowed: bool,
        reason: str | None,
        created_at: str,
    ) -> int:
        cursor = self._conn.execute(
            """
            INSERT INTO policy_decisions
                (correlation_id, idempotency_key, action, target, payload_hash,
                 tier, rule_ids_json, raw_response_json, allowed, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                correlation_id,
                idempotency_key,
                action,
                target,
                payload_hash,
                tier,
                _dump(list(rule_ids)),
                _dump(raw_response) if raw_response is not None else None,
                1 if allowed else 0,
                reason,
                created_at,
            ),
        )
        return int(cursor.lastrowid)

    def record_opt_out(
        self,
        *,
        person_id: str,
        source: str,
        occurred_at: str,
        recorded_at: str,
        correlation_id: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO opt_outs (person_id, source, occurred_at, recorded_at, correlation_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (person_id, source, occurred_at, recorded_at, correlation_id),
        )

    def has_opted_out(self, person_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM opt_outs WHERE person_id = ? LIMIT 1", (person_id,)
        ).fetchone()
        return row is not None

    def insert_approval(
        self,
        *,
        approval_id: str,
        action: str,
        target: str,
        payload_hash: str,
        payload: Mapping[str, Any],
        approved_by: str,
        expires_at: str,
        created_at: str,
        correlation_id: str,
    ) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO approvals
                    (approval_id, action, target, payload_hash, payload_json,
                     approved_by, expires_at, created_at, consumed_by_key, consumed_at,
                     correlation_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                """,
                (
                    approval_id,
                    action,
                    target,
                    payload_hash,
                    _dump(dict(payload)),
                    approved_by,
                    expires_at,
                    created_at,
                    correlation_id,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateApproval(f"approval {approval_id!r} already exists") from exc

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
        ).fetchone()
        return _approval_dict(row) if row is not None else None

    def consume_approval(self, approval_id: str, key: str, consumed_at: str) -> bool:
        cursor = self._conn.execute(
            """
            UPDATE approvals
               SET consumed_by_key = ?, consumed_at = ?
             WHERE approval_id = ? AND consumed_by_key IS NULL
            """,
            (key, consumed_at, approval_id),
        )
        return cursor.rowcount == 1

    def kill_switch_state(self) -> dict[str, Any]:
        row = self._conn.execute("SELECT * FROM kill_switch WHERE id = 1").fetchone()
        if row is None:
            raise StoreError("kill switch row missing")
        return {
            "engaged": bool(row["engaged"]),
            "actor_id": row["actor_id"],
            "reason": row["reason"],
            "updated_at": row["updated_at"],
            "correlation_id": row["correlation_id"],
        }

    def set_kill_switch(
        self,
        *,
        engaged: bool,
        actor_id: str,
        reason: str,
        updated_at: str,
        correlation_id: str,
    ) -> None:
        cursor = self._conn.execute(
            """
            UPDATE kill_switch
               SET engaged = ?, actor_id = ?, reason = ?, updated_at = ?, correlation_id = ?
             WHERE id = 1
            """,
            (1 if engaged else 0, actor_id, reason, updated_at, correlation_id),
        )
        if cursor.rowcount != 1:
            raise StoreError("kill switch row missing")

    def get_ledger(self, key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM ledger WHERE idempotency_key = ?", (key,)
        ).fetchone()
        return _ledger_dict(row) if row is not None else None

    def get_ledger_by_order_id(self, order_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM ledger WHERE order_id = ?", (order_id,)
        ).fetchone()
        return _ledger_dict(row) if row is not None else None

    def insert_intent(self, record: Mapping[str, Any]) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO ledger
                    (idempotency_key, action, target, state, attempts, external_ref,
                     result_json, request_json, payload_hash, policy_decision_json,
                     approval_id, correlation_id, order_id, created_at, updated_at)
                VALUES (?, ?, ?, 'intent', 0, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["idempotency_key"],
                    record["action"],
                    record["target"],
                    _dump(dict(record["request"])),
                    record["payload_hash"],
                    _dump(dict(record["policy_decision"])),
                    record.get("approval_id"),
                    record["correlation_id"],
                    record.get("order_id"),
                    record["created_at"],
                    record["updated_at"],
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateLedgerKey(
                f"idempotency key or order id already exists: {record['idempotency_key']}"
            ) from exc

    def insert_order(self, record: Mapping[str, Any]) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO orders
                    (order_id, idempotency_key, run_id, pilot_id, product_id, kind,
                     submission_state, payload_json, factory_state_json, live,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'intent', ?, NULL, 0, ?, ?)
                """,
                (
                    record["order_id"],
                    record["idempotency_key"],
                    record["run_id"],
                    record["pilot_id"],
                    record["product_id"],
                    record["kind"],
                    _dump(dict(record["payload"])),
                    record["created_at"],
                    record["updated_at"],
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise StoreError(f"duplicate order identity for {record['order_id']}") from exc

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return _order_dict(row) if row is not None else None

    def increment_attempts(self, key: str, *, now: str) -> dict[str, Any]:
        cursor = self._conn.execute(
            """
            UPDATE ledger
               SET attempts = attempts + 1, updated_at = ?
             WHERE idempotency_key = ? AND state = 'in_flight'
            """,
            (now, key),
        )
        if cursor.rowcount != 1:
            raise InvalidStateTransition(f"cannot increment attempts for {key!r}")
        row = self.get_ledger(key)
        assert row is not None
        return row

    def transition(
        self,
        key: str,
        *,
        from_state: str,
        to_state: str,
        now: str,
        expected_attempts: int | None = None,
        external_ref: Any = _UNSET,
        result: Any = _UNSET,
    ) -> dict[str, Any]:
        if to_state not in ALLOWED_TRANSITIONS.get(from_state, frozenset()):
            raise InvalidStateTransition(
                f"ledger transition {from_state!r} -> {to_state!r} is not allowed"
            )
        current = self.get_ledger(key)
        if current is None:
            raise InvalidStateTransition(f"unknown ledger key {key!r}")
        if current["state"] != from_state:
            raise InvalidStateTransition(
                f"expected state {from_state!r}, found {current['state']!r} for {key!r}"
            )
        if expected_attempts is not None and current["attempts"] != expected_attempts:
            raise InvalidStateTransition(
                f"expected attempts {expected_attempts}, found {current['attempts']}"
            )
        assignments = ["state = ?", "updated_at = ?"]
        params: list[Any] = [to_state, now]
        if external_ref is not _UNSET:
            assignments.append("external_ref = ?")
            params.append(external_ref)
        if result is not _UNSET:
            assignments.append("result_json = ?")
            params.append(_dump(result))
        where = "idempotency_key = ? AND state = ?"
        params.extend([key, from_state])
        if expected_attempts is not None:
            where += " AND attempts = ?"
            params.append(expected_attempts)
        cursor = self._conn.execute(
            f"UPDATE ledger SET {', '.join(assignments)} WHERE {where}", tuple(params)
        )
        if cursor.rowcount != 1:
            raise InvalidStateTransition(
                f"concurrent state change prevented transition on {key!r}"
            )
        row = self.get_ledger(key)
        assert row is not None
        return row

    def update_ledger_result(
        self, key: str, result: Mapping[str, Any], *, now: str
    ) -> dict[str, Any]:
        cursor = self._conn.execute(
            "UPDATE ledger SET result_json = ?, updated_at = ? WHERE idempotency_key = ?",
            (_dump(dict(result)), now, key),
        )
        if cursor.rowcount != 1:
            raise StoreError(f"unknown ledger key {key!r}")
        row = self.get_ledger(key)
        assert row is not None
        return row

    def update_order(
        self,
        order_id: str,
        *,
        now: str,
        factory_state: Any = _UNSET,
        live: Any = _UNSET,
        submission_state: Any = _UNSET,
    ) -> None:
        assignments = ["updated_at = ?"]
        params: list[Any] = [now]
        if factory_state is not _UNSET:
            assignments.append("factory_state_json = ?")
            params.append(_dump(factory_state) if factory_state is not None else None)
        if live is not _UNSET:
            assignments.append("live = ?")
            params.append(1 if live else 0)
        if submission_state is not _UNSET:
            assignments.append("submission_state = ?")
            params.append(submission_state)
        params.append(order_id)
        cursor = self._conn.execute(
            f"UPDATE orders SET {', '.join(assignments)} WHERE order_id = ?",
            tuple(params),
        )
        if cursor.rowcount != 1:
            raise OrderNotFound(order_id)


class ControlPlaneStore:
    """Durable SQLite store for ledger, policy, approvals, opt-outs and audit."""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "control_plane.sqlite3"
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            str(self.db_path), timeout=10.0, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 10000")
            connection.execute("PRAGMA synchronous = FULL")
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(_SCHEMA_SQL)
            connection.execute(
                """
                INSERT OR IGNORE INTO kill_switch
                    (id, engaged, actor_id, reason, updated_at, correlation_id)
                VALUES (1, 0, NULL, NULL, '1970-01-01T00:00:00Z', 'initial')
                """
            )
            connection.execute("PRAGMA user_version = 1")

    @contextmanager
    def transaction(self) -> Iterator[StoreTransaction]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            transaction = StoreTransaction(connection)
            try:
                yield transaction
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")

    def _read_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._connect() as connection:
            return list(connection.execute(sql, params).fetchall())

    def _read_one(self, sql: str, params: tuple[Any, ...]) -> sqlite3.Row | None:
        with self._connect() as connection:
            return connection.execute(sql, params).fetchone()

    def get_ledger(self, key: str) -> dict[str, Any] | None:
        row = self._read_one(
            "SELECT * FROM ledger WHERE idempotency_key = ?", (key,)
        )
        return _ledger_dict(row) if row is not None else None

    def get_ledger_by_order_id(self, order_id: str) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM ledger WHERE order_id = ?", (order_id,))
        return _ledger_dict(row) if row is not None else None

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM orders WHERE order_id = ?", (order_id,))
        return _order_dict(row) if row is not None else None

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = self._read_one(
            "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
        )
        return _approval_dict(row) if row is not None else None

    def list_ledger(self) -> list[dict[str, Any]]:
        return [_ledger_dict(row) for row in self._read_all("SELECT * FROM ledger ORDER BY seq")]

    def list_unfinished(self) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM ledger WHERE state IN ('intent', 'in_flight') ORDER BY seq"
        )
        return [_ledger_dict(row) for row in rows]

    def list_audit(self) -> list[dict[str, Any]]:
        return [
            _audit_dict(row)
            for row in self._read_all("SELECT * FROM audit_events ORDER BY id")
        ]

    def list_policy_decisions(self) -> list[dict[str, Any]]:
        rows = self._read_all("SELECT * FROM policy_decisions ORDER BY id")
        return [
            {
                "correlation_id": row["correlation_id"],
                "idempotency_key": row["idempotency_key"],
                "action": row["action"],
                "target": row["target"],
                "payload_hash": row["payload_hash"],
                "tier": row["tier"],
                "rule_ids": json.loads(row["rule_ids_json"]),
                "raw_response": (
                    json.loads(row["raw_response_json"])
                    if row["raw_response_json"] is not None
                    else None
                ),
                "allowed": bool(row["allowed"]),
                "reason": row["reason"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def kill_switch_state(self) -> dict[str, Any]:
        row = self._read_one("SELECT * FROM kill_switch WHERE id = 1", ())
        assert row is not None
        return {
            "engaged": bool(row["engaged"]),
            "actor_id": row["actor_id"],
            "reason": row["reason"],
            "updated_at": row["updated_at"],
            "correlation_id": row["correlation_id"],
        }

    def kill_switch_active(self) -> bool:
        return self.kill_switch_state()["engaged"]

    def list_opt_outs(self) -> list[dict[str, Any]]:
        rows = self._read_all("SELECT * FROM opt_outs ORDER BY id")
        return [
            {
                "person_id": row["person_id"],
                "source": row["source"],
                "occurred_at": row["occurred_at"],
                "recorded_at": row["recorded_at"],
                "correlation_id": row["correlation_id"],
            }
            for row in rows
        ]
