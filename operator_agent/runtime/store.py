"""Durable runtime trace and cost store (SQLite, schema version 1).

Stores the append-only execution trace for each runtime run (planning
and execution events), plus per-agent/day cost accounting used to
enforce the owner's per-agent daily cost cap at execution time.

The store contains no message content and no secrets: trace events carry
ids, versions, hashes, sizes, reasons and outcome codes only.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from ..identifiers import canonical_json, sha256_hex

SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runtime_runs (
    run_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    agent_version TEXT,
    product_id TEXT,
    owner_id TEXT NOT NULL,
    workflow_id TEXT,
    correlation_id TEXT NOT NULL,
    registry_hash TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS runtime_trace (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event TEXT NOT NULL,
    details_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (run_id, seq)
);
CREATE TABLE IF NOT EXISTS runtime_costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    day TEXT NOT NULL,
    simulated_cost_usd REAL NOT NULL CHECK (simulated_cost_usd >= 0),
    steps INTEGER NOT NULL CHECK (steps >= 1),
    reason TEXT,
    run_id TEXT,
    correlation_id TEXT,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_costs_agent_day ON runtime_costs(agent_id, day);
CREATE TABLE IF NOT EXISTS runtime_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,
    run_id TEXT,
    details_json TEXT NOT NULL,
    correlation_id TEXT,
    recorded_at TEXT NOT NULL
);
"""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _day(value: datetime) -> str:
    return value.astimezone(timezone.utc).date().isoformat()


class RuntimeStore:
    """SQLite store for runtime runs, traces, costs and audit events."""

    def __init__(self, state_dir: str | Path, *, clock: Any = None) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "runtime.sqlite3"
        self._clock = clock
        self._initialize()

    def _now(self) -> datetime:
        value = self._clock() if self._clock is not None else datetime.now(timezone.utc)
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError("clock() must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.db_path), timeout=10.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA busy_timeout = 10000")
            connection.executescript(_SCHEMA_SQL)
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # ------------------------------------------------------------- runs

    def create_run(
        self,
        run_id: str,
        *,
        agent_id: str,
        agent_version: str | None,
        product_id: str | None,
        owner_id: str,
        workflow_id: str | None,
        correlation_id: str,
        registry_hash: str | None,
        status: str = "running",
        reason: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        now = _iso(self._now())
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT 1 FROM runtime_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if existing is not None:
                raise ValueError(f"run {run_id!r} already exists")
            connection.execute(
                "INSERT INTO runtime_runs "
                "(run_id, agent_id, agent_version, product_id, owner_id, workflow_id, "
                "correlation_id, registry_hash, status, reason, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    run_id,
                    agent_id,
                    agent_version,
                    product_id,
                    owner_id,
                    workflow_id,
                    correlation_id,
                    registry_hash,
                    status,
                    reason,
                    now,
                ),
            )
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM runtime_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                from .errors import UnknownRunError

                raise UnknownRunError(f"unknown run {run_id!r}")
            return dict(row)

    def finish_run(self, run_id: str, *, status: str, reason: str | None = None) -> dict[str, Any]:
        if status not in ("completed", "failed", "blocked", "recovered"):
            raise ValueError(f"invalid run status {status!r}")
        now = _iso(self._now())
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM runtime_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                from .errors import UnknownRunError

                raise UnknownRunError(f"unknown run {run_id!r}")
            if row["status"] != "running":
                raise ValueError(f"run {run_id!r} already finished")
            connection.execute(
                "UPDATE runtime_runs SET status = ?, reason = ?, finished_at = ? "
                "WHERE run_id = ?",
                (status, reason, now, run_id),
            )
        return self.get_run(run_id)

    def list_runs(self, *, workflow_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM runtime_runs WHERE 1 = 1"
        params: list[Any] = []
        if workflow_id is not None:
            query += " AND workflow_id = ?"
            params.append(workflow_id)
        query += " ORDER BY run_id"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------ traces

    def append_trace(
        self,
        run_id: str,
        event: str,
        details: Mapping[str, Any] | None = None,
    ) -> int:
        now = _iso(self._now())
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM runtime_trace WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            seq = int(row["max_seq"]) + 1
            connection.execute(
                "INSERT INTO runtime_trace (run_id, seq, event, details_json, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, seq, event, canonical_json(dict(details or {})), now),
            )
        return seq

    def get_trace(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM runtime_trace WHERE run_id = ? ORDER BY seq", (run_id,)
            ).fetchall()
            return [
                {
                    "run_id": row["run_id"],
                    "seq": row["seq"],
                    "event": row["event"],
                    "details": json.loads(row["details_json"]),
                    "recorded_at": row["recorded_at"],
                }
                for row in rows
            ]

    # ------------------------------------------------------------- costs

    def record_cost(
        self,
        *,
        agent_id: str,
        day: str,
        simulated_cost_usd: float,
        steps: int = 1,
        reason: str | None = None,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        if isinstance(simulated_cost_usd, bool) or not isinstance(simulated_cost_usd, (int, float)):
            raise ValueError("simulated_cost_usd must be a number >= 0")
        if simulated_cost_usd < 0:
            cost = 0.0
        else:
            cost = float(simulated_cost_usd)
        if isinstance(steps, bool) or not isinstance(steps, int) or steps < 1:
            steps = 1
        now = _iso(self._now())
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO runtime_costs "
                "(agent_id, day, simulated_cost_usd, steps, reason, run_id, correlation_id, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (agent_id, day, cost, steps, reason, run_id, correlation_id, now),
            )

    def cost_total(self, agent_id: str, day: str) -> float:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM(simulated_cost_usd), 0) AS total "
                "FROM runtime_costs WHERE agent_id = ? AND day = ?",
                (agent_id, day),
            ).fetchone()
            return float(row["total"])

    def list_costs(self, *, agent_id: str | None = None, day: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM runtime_costs WHERE 1 = 1"
        params: list[Any] = []
        if agent_id is not None:
            query += " AND agent_id = ?"
            params.append(agent_id)
        if day is not None:
            query += " AND day = ?"
            params.append(day)
        query += " ORDER BY id"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------- audit

    def audit(self, *, event: str, run_id: str | None = None, details: Mapping[str, Any] | None = None, correlation_id: str | None = None) -> None:
        now = _iso(self._now())
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO runtime_audit (event, run_id, details_json, correlation_id, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (event, run_id, canonical_json(dict(details or {})), correlation_id, now),
            )

    def list_audit(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM runtime_audit ORDER BY id"
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "event": row["event"],
                    "run_id": row["run_id"],
                    "details": json.loads(row["details_json"]),
                    "correlation_id": row["correlation_id"],
                    "recorded_at": row["recorded_at"],
                }
                for row in rows
            ]
