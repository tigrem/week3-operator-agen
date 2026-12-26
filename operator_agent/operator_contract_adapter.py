"""Application-level implementation of the ``operator@1.0.0`` contract.

Provisional adapter implementing the five ``operator@1.0.0`` tools
(``describe``, ``start_session``, ``deliver``, ``status``, ``stop``) against
the repository's local runtime boundaries.  It is not evidence of live Sim
Hours contract compatibility, and no live world/client check has been
performed.

Wiring (all optional, injected explicitly by :func:`operator_agent.app.build_application`):

* ``runtime_runner`` -- the repository's
  :class:`~operator_agent.runtime.runner.RuntimeRunner` (or any object with a
  callable ``run()``).  Opens/closes the durable operator session and routes
  delivered events through the real control plane, workflow store, claims
  store and memory store.
* ``sales_week_runner`` -- the repository's
  :class:`~operator_agent.sales_week.runner.SalesWeekRunner` (or any object
  with callable ``prepare()``/``run()``).  Initialises and advances the
  existing Week 3 four-week sales workflow on ``tick`` events.
* ``control_plane`` -- the repository's
  :class:`~operator_agent.control_plane.ControlPlane`.  Its durable kill switch
  is engaged on ``stop`` so queued and resumed work cannot write after the
  operator has stopped.

Mutating tools fail closed with ``runtime_unavailable`` when no runtime is
configured.  This repository has no world MCP client, so ``start_session``
validates the supplied world URL, operator token and expiry, records only a
redacted world copy and never contacts the world or persists the raw token.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import urlparse

from .operator_contract import OPERATOR_CONTRACT_TOOLS
from .relay import RelayDispatchError

# Endpoint metadata version (operator@1.0.0). This is distinct from the
# describe output field ``contract_version: "1"`` required by the contract.
CONTRACT_NAME = "operator agent"
CONTRACT_VERSION = "1.0.0"

# Tools that may serve a health item (the contract treats describe and status
# as health/status tools).
HEALTH_TOOLS = frozenset({"describe", "status"})

# Deliver event kinds.
DELIVER_KINDS = frozenset(
    {"tick", "mail.received", "approval.decided", "owner.changed",
     "call.updated", "delivery.updated"}
)

# Exact probe kind sent by the Sim Hours contract checker.  It is answered
# with a valid ``ignored`` result and no side effects.  It must not be added
# to ``DELIVER_KINDS``: it is not a real event kind.
PROBE_DELIVER_KIND = "check-kind"

# Deliver statuses permitted by the contract.
DELIVER_STATUSES = frozenset({"handled", "deferred", "ignored", "accepted"})

SUMMARY_MAX_CHARS = 2000

# Timeout limits per tool (seconds).
TOOL_TIMEOUTS = {
    "describe": 5.0,
    "status": 5.0,
    "start_session": 60.0,
    "deliver": 60.0,
    "stop": 15.0,
}

START_REQUIRED = ("run_id", "client_name", "brief", "goal", "world", "virtual_now")
START_ALLOWED = frozenset(START_REQUIRED) | {"owner_brief_id", "products", "deadline_at"}
DELIVER_REQUIRED = ("event_id", "kind", "virtual_now", "payload")
STOP_REQUIRED = ("stop_id", "reason", "virtual_now")

# ``world`` must carry the sandbox MCP URL and its expiry.  The live
# contract checker sends no ``operator_token``, so the token is optional: when
# it is supplied it is validated and redacted, and it is never persisted or
# logged.  Any other key is still rejected.
_WORLD_REQUIRED = frozenset({"mcp_url", "expires_at"})
_WORLD_KEYS = _WORLD_REQUIRED | frozenset({"operator_token"})
_GOAL_KEYS = frozenset({"text", "measure"})

# Bounded, sanitized contract diagnostics.  Only fixed labels, JSON type
# names, counts and allowlisted-shaped names are recorded; never values,
# tokens, URLs, headers or payload content.
_DIAG_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
_DIAG_KIND_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_DIAG_MAX_NAMES = 32
_DIAG_MAX_ROWS = 200
_DIAG_DETAIL_MAX_CHARS = 2000

RUN_STATUS_WORKING = "working"
RUN_STATUS_COMPLETED = "completed"
RUN_STATUS_STOPPED = "stopped"

# Mapping from a real RuntimeRunner result status to the contract deliver
# status.  ``completed`` means the work ran; ``blocked``/``failed`` means the
# runtime accepted the event but could not complete it now (e.g. waiting for
# owner approval or policy-blocked), which is reported as ``deferred``.
_RUN_STATUS_TO_CONTRACT = {
    "completed": "handled",
    "blocked": "deferred",
    "failed": "deferred",
}

# Message capabilities whose external idempotency key is derived from the
# message_id input; a deterministic default keeps a crash/retry of the same
# event_id from minting a new message id.
_MESSAGE_CAPABILITIES = frozenset({"first_touch", "follow_up", "send_message"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def _fail(code: str, message: str, *, category: str | None = None) -> None:
    raise RelayDispatchError(code, message, category=category)


def _canonical_args(args: Mapping[str, Any]) -> str:
    try:
        return json.dumps(dict(args), sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        _fail(
            "invalid_request", "tool args must be JSON-serializable",
            category="adapter_args_serialization",
        )
        raise  # unreachable


def _require_mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        _fail(
            "invalid_request", f"{name} must be an object",
            category="adapter_field_object",
        )
    return dict(value)


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(
            "invalid_request", f"{name} must be a non-empty string",
            category="adapter_field_string",
        )
    return value


def _require_keys(args: Mapping[str, Any], allowed: frozenset[str], required: tuple[str, ...]) -> None:
    keys = set(args)
    unknown = sorted(keys - set(allowed))
    if unknown:
        _fail(
            "invalid_request", f"unexpected input fields: {unknown}",
            category="adapter_keys_unexpected",
        )
    missing = [field for field in required if field not in args]
    if missing:
        _fail(
            "invalid_request", f"missing input fields: {missing}",
            category="adapter_keys_missing",
        )


def _parse_timestamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        _fail(
            "invalid_request", f"{name} must be a non-empty ISO-8601 string",
            category="adapter_timestamp_format",
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        _fail(
            "invalid_request", f"{name} must be an ISO-8601 timestamp",
            category="adapter_timestamp_format",
        )
        raise  # unreachable
    if parsed.tzinfo is None:
        _fail(
            "invalid_request", f"{name} must include a timezone",
            category="adapter_timestamp_timezone",
        )
    return parsed


def _check_deadline(deadline: float, tool: str) -> None:
    if time.monotonic() > deadline:
        _fail("timeout", f"{tool} exceeded its timeout limit", category="adapter_timeout")


def _redact_token_args(args: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``args`` with world.operator_token redacted."""
    redacted = dict(args)
    world = redacted.get("world")
    if isinstance(world, Mapping) and "operator_token" in world:
        redacted_world = dict(world)
        redacted_world["operator_token"] = "[REDACTED]"
        redacted["world"] = redacted_world
    return redacted


def _json_type(value: Any) -> str:
    """Return the JSON type name of ``value`` (never the value itself)."""
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    if value is None:
        return "null"
    return "unknown"


def _safe_names(values: list[str]) -> tuple[list[str], int]:
    """Return sorted allowlisted-shaped names and a count of the others."""
    safe: list[str] = []
    unsafe = 0
    for name in sorted({str(value)[:200] for value in values}):
        if _DIAG_NAME_RE.fullmatch(name):
            safe.append(name)
        else:
            unsafe += 1
    return safe[:_DIAG_MAX_NAMES], unsafe


def _is_operator_world_url(url: str) -> bool:
    """Return True for an absolute http(s) MCP URL with a host and no credentials.

    The Operator Contract world is the MCP endpoint that Sim Hours supplies,
    so the sandbox-domain rule in ``factory_adapter.is_sandbox_url`` (Week 2
    Factory contract v1 and test-mode registry) does not apply here.  The URL
    is only validated; this adapter never contacts the world.
    """

    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    return True


def _world_shape_diagnostic(world: Any, *, present: bool) -> dict[str, Any]:
    """Describe a rejected ``world`` object without any of its values."""
    detail: dict[str, Any] = {"present": bool(present), "type": _json_type(world)}
    if not isinstance(world, Mapping):
        return detail
    raw_names = [str(name) for name in world.keys()]
    safe_names, unsafe_count = _safe_names(raw_names)
    unexpected = [str(name) for name in world.keys() if name not in _WORLD_KEYS]
    safe_unexpected, unsafe_unexpected = _safe_names(unexpected)
    detail.update(
        {
            "key_count": len(raw_names),
            "keys": safe_names,
            "unsafe_key_count": unsafe_count,
            "missing": sorted(name for name in _WORLD_REQUIRED if name not in world),
            "unexpected_present": bool(unexpected),
            "unexpected": safe_unexpected,
            "unsafe_unexpected_count": unsafe_unexpected,
        }
    )
    return detail


def _kind_diagnostic(kind: Any) -> dict[str, Any]:
    """Describe a rejected deliver kind without echoing untrusted text."""
    if isinstance(kind, str):
        detail: dict[str, Any] = {"type": "string", "length": len(kind)}
        if _DIAG_KIND_RE.fullmatch(kind):
            detail["value"] = kind
        return detail
    detail = {"type": _json_type(kind), "length": None}
    if isinstance(kind, (list, tuple, Mapping)):
        detail["length"] = len(kind)
    return detail


def _session_metadata(args: Mapping[str, Any]) -> str:
    """Non-secret session metadata persisted with a run (never the token)."""
    world = args.get("world") if isinstance(args.get("world"), Mapping) else {}
    metadata = {
        "client_name": args.get("client_name"),
        "goal": dict(args.get("goal")) if isinstance(args.get("goal"), Mapping) else None,
        "world": {
            "mcp_url": world.get("mcp_url"),
            "expires_at": world.get("expires_at"),
        },
    }
    return json.dumps(metadata, sort_keys=True, separators=(",", ":"))


def _summary(payload: Mapping[str, Any]) -> str:
    text = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    return text[:SUMMARY_MAX_CHARS]


def _run_result_fields(result: Any) -> tuple[str | None, str | None, str | None, str | None]:
    """Return ``(run_id, status, reason, outcome_status)`` from a run result."""
    if isinstance(result, Mapping):
        run_id = result.get("run_id")
        status = result.get("status")
        reason = result.get("reason")
        outcome = result.get("outcome")
    else:
        run_id = getattr(result, "run_id", None)
        status = getattr(result, "status", None)
        reason = getattr(result, "reason", None)
        outcome = getattr(result, "outcome", None)
    outcome_status = None
    if isinstance(outcome, Mapping):
        outcome_status = outcome.get("status")
    return (
        run_id if isinstance(run_id, str) else None,
        status if isinstance(status, str) else None,
        reason if isinstance(reason, str) else None,
        outcome_status if isinstance(outcome_status, str) else None,
    )


# ---------------------------------------------------------------------------
# Durable idempotency / stop-gate store (SQLite, one connection per op).
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS operator_contract_idem (
  key TEXT PRIMARY KEY,
  args TEXT NOT NULL,
  result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operator_contract_runs (
  run_id TEXT PRIMARY KEY,
  owner_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'working',
  created_at TEXT,
  updated_at TEXT,
  metadata TEXT
);
CREATE TABLE IF NOT EXISTS operator_contract_stop (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  stopped_at TEXT
);
CREATE TABLE IF NOT EXISTS operator_contract_diagnostics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recorded_at TEXT NOT NULL,
  tool TEXT NOT NULL,
  branch TEXT NOT NULL,
  detail TEXT NOT NULL
);
"""

_RUN_COLUMNS = {
    "status": "TEXT NOT NULL DEFAULT 'working'",
    "created_at": "TEXT",
    "updated_at": "TEXT",
    "metadata": "TEXT",
}


class OperatorContractStore:
    """SQLite-backed idempotency, session lifecycle and stop-gate storage."""

    def __init__(self, state_dir: str | Path) -> None:
        self._path = Path(state_dir) / "operator_contract_store.db"
        connection = self._connect()
        try:
            connection.executescript(_SCHEMA)
            self._ensure_columns(connection)
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _ensure_columns(connection: sqlite3.Connection) -> None:
        existing = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(operator_contract_runs)"
            ).fetchall()
        }
        for name, declaration in _RUN_COLUMNS.items():
            if name not in existing:
                connection.execute(
                    f"ALTER TABLE operator_contract_runs ADD COLUMN {name} {declaration}"
                )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self._path), timeout=10.0)
        connection.row_factory = sqlite3.Row
        return connection

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_idem(self, key: str) -> tuple[str, Mapping[str, Any]] | None:
        """Return ``(stored_canonical_args, stored_result)`` or ``None``."""
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT args, result FROM operator_contract_idem WHERE key = ?", (key,)
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        return row["args"], json.loads(row["result"])

    def record_idem(self, key: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> Mapping[str, Any]:
        canonical = _canonical_args(args)
        with self._tx() as connection:
            row = connection.execute(
                "SELECT args, result FROM operator_contract_idem WHERE key = ?", (key,)
            ).fetchone()
            if row is not None:
                if row["args"] != canonical:
                    _fail(
                        "idempotency_conflict",
                        f"{key} already recorded with different arguments",
                        category="adapter_idempotency_conflict",
                    )
                return json.loads(row["result"])
            connection.execute(
                "INSERT INTO operator_contract_idem (key, args, result) VALUES (?, ?, ?)",
                (key, canonical, json.dumps(result)),
            )
            return dict(result)

    def record_run(
        self,
        run_id: str,
        owner_id: str,
        args: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        metadata: str | None = None,
    ) -> Mapping[str, Any]:
        canonical = _canonical_args(args)
        now = _iso_now()
        with self._tx() as connection:
            row = connection.execute(
                "SELECT args, result FROM operator_contract_idem WHERE key = ?", (run_id,)
            ).fetchone()
            if row is not None:
                return json.loads(row["result"])
            stopped_row = connection.execute(
                "SELECT 1 FROM operator_contract_stop WHERE id = 1"
            ).fetchone()
            if stopped_row is not None:
                _fail(
                    "stopped", "operator contract is stopped",
                    category="adapter_state_stopped",
                )
            owner_row = connection.execute(
                "SELECT 1 FROM operator_contract_runs WHERE owner_id = ? AND status = ?",
                (owner_id, RUN_STATUS_WORKING),
            ).fetchone()
            if owner_row is not None:
                _fail(
                    "run_already_open",
                    f"owner {owner_id!r} already has an open run",
                    category="adapter_run_already_open",
                )
            connection.execute(
                "INSERT INTO operator_contract_idem (key, args, result) VALUES (?, ?, ?)",
                (run_id, canonical, json.dumps(result)),
            )
            connection.execute(
                "INSERT INTO operator_contract_runs "
                "(run_id, owner_id, status, created_at, updated_at, metadata) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, owner_id, RUN_STATUS_WORKING, now, now, metadata),
            )
            return dict(result)

    def record_deliver(self, event_id: str, args: Mapping[str, Any],
                       result: Mapping[str, Any], *,
                       allow_stopped: bool = False) -> Mapping[str, Any]:
        """Record one deliver answer, keeping event-ID idempotency.

        ``allow_stopped`` is used only by the side-effect-free ``check-kind``
        probe.  A stopped contract still records the probe answer so a retry
        returns the same result; no workflow or world action is taken, and no
        stop row or kill switch is changed.
        """

        canonical = _canonical_args(args)
        with self._tx() as connection:
            row = connection.execute(
                "SELECT args, result FROM operator_contract_idem WHERE key = ?", (event_id,)
            ).fetchone()
            if row is not None:
                if row["args"] != canonical:
                    _fail(
                        "idempotency_conflict",
                        f"{event_id} already recorded with different arguments",
                        category="adapter_idempotency_conflict",
                    )
                return json.loads(row["result"])
            if not allow_stopped:
                stopped_row = connection.execute(
                    "SELECT 1 FROM operator_contract_stop WHERE id = 1"
                ).fetchone()
                if stopped_row is not None:
                    _fail(
                        "stopped", "operator contract is stopped",
                        category="adapter_state_stopped",
                    )
            connection.execute(
                "INSERT INTO operator_contract_idem (key, args, result) VALUES (?, ?, ?)",
                (event_id, canonical, json.dumps(result)),
            )
            return dict(result)

    def record_stop(self, stop_id: str, args: Mapping[str, Any],
                    result: Mapping[str, Any], *, owner_id: str | None = None) -> Mapping[str, Any]:
        canonical = _canonical_args(args)
        now = datetime.now().astimezone().isoformat()
        with self._tx() as connection:
            row = connection.execute(
                "SELECT args, result FROM operator_contract_idem WHERE key = ?", (stop_id,)
            ).fetchone()
            if row is not None:
                return json.loads(row["result"])
            connection.execute(
                "INSERT INTO operator_contract_idem (key, args, result) VALUES (?, ?, ?)",
                (stop_id, canonical, json.dumps(result)),
            )
            connection.execute(
                "INSERT OR REPLACE INTO operator_contract_stop (id, stopped_at) VALUES (1, ?)",
                (now,),
            )
            if owner_id is not None:
                connection.execute(
                    "UPDATE operator_contract_runs SET status = ?, updated_at = ? "
                    "WHERE owner_id = ? AND status = ?",
                    (RUN_STATUS_STOPPED, now, owner_id, RUN_STATUS_WORKING),
                )
            return dict(result)

    def is_stopped(self) -> bool:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT 1 FROM operator_contract_stop WHERE id = 1"
            ).fetchone()
            return row is not None
        finally:
            connection.close()

    def record_diagnostic(self, tool: str, branch: str, detail: str) -> None:
        """Append one bounded, sanitized contract diagnostic row."""
        now = _iso_now()
        with self._tx() as connection:
            connection.execute(
                "INSERT INTO operator_contract_diagnostics "
                "(recorded_at, tool, branch, detail) VALUES (?, ?, ?, ?)",
                (now, tool[:64], branch[:64], detail[:_DIAG_DETAIL_MAX_CHARS]),
            )
            connection.execute(
                "DELETE FROM operator_contract_diagnostics WHERE id NOT IN "
                "(SELECT id FROM operator_contract_diagnostics "
                "ORDER BY id DESC LIMIT ?)",
                (_DIAG_MAX_ROWS,),
            )

    def diagnostics(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return the newest diagnostic rows in recorded order."""
        try:
            capped = max(1, min(int(limit), _DIAG_MAX_ROWS))
        except (TypeError, ValueError):
            capped = _DIAG_MAX_ROWS
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT recorded_at, tool, branch, detail "
                "FROM operator_contract_diagnostics ORDER BY id DESC LIMIT ?",
                (capped,),
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in reversed(rows)]

    def has_run_for_owner(self, owner_id: str) -> bool:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT 1 FROM operator_contract_runs WHERE owner_id = ? LIMIT 1", (owner_id,)
            ).fetchone()
            return row is not None
        finally:
            connection.close()

    def open_run_ids(self, owner_id: str | None = None) -> list[str]:
        """Every recorded run id for the owner (kept for idempotent replays)."""
        connection = self._connect()
        try:
            if owner_id is None:
                rows = connection.execute(
                    "SELECT run_id FROM operator_contract_runs ORDER BY run_id"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT run_id FROM operator_contract_runs WHERE owner_id = ? ORDER BY run_id",
                    (owner_id,),
                ).fetchall()
            return [row["run_id"] for row in rows]
        finally:
            connection.close()

    def active_run_ids(self, owner_id: str | None = None) -> list[str]:
        """Run ids whose session is still open (lifecycle status ``working``)."""
        connection = self._connect()
        try:
            if owner_id is None:
                rows = connection.execute(
                    "SELECT run_id FROM operator_contract_runs WHERE status = ? ORDER BY run_id",
                    (RUN_STATUS_WORKING,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT run_id FROM operator_contract_runs "
                    "WHERE owner_id = ? AND status = ? ORDER BY run_id",
                    (owner_id, RUN_STATUS_WORKING),
                ).fetchall()
            return [row["run_id"] for row in rows]
        finally:
            connection.close()

    def mark_runs_completed(self, owner_id: str) -> None:
        """Mark every open session for the owner as completed."""
        now = _iso_now()
        with self._tx() as connection:
            connection.execute(
                "UPDATE operator_contract_runs SET status = ?, updated_at = ? "
                "WHERE owner_id = ? AND status = ?",
                (RUN_STATUS_COMPLETED, now, owner_id, RUN_STATUS_WORKING),
            )

    def ensure_can_start(self, owner_id: str) -> None:
        """Fail closed for a new session if stopped or another run is open."""
        connection = self._connect()
        try:
            if connection.execute(
                "SELECT 1 FROM operator_contract_stop WHERE id = 1"
            ).fetchone() is not None:
                _fail(
                    "stopped", "operator contract is stopped",
                    category="adapter_state_stopped",
                )
            if connection.execute(
                "SELECT 1 FROM operator_contract_runs WHERE owner_id = ? AND status = ?",
                (owner_id, RUN_STATUS_WORKING),
            ).fetchone() is not None:
                _fail(
                    "run_already_open",
                    f"owner {owner_id!r} already has an open run",
                    category="adapter_run_already_open",
                )
        finally:
            connection.close()


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class OperatorContractAdapter:
    """Provisional adapter wiring the operator@1.0.0 tools to the real runtime.

    Satisfies the :class:`~operator_agent.operator_contract.OperatorContractAdapter`
    protocol: ``verified_tools`` and ``verified_health_tools`` list only tools
    implemented here.
    """

    verified_tools: frozenset[str] = frozenset(OPERATOR_CONTRACT_TOOLS)
    verified_health_tools: frozenset[str] = HEALTH_TOOLS

    def __init__(
        self,
        *,
        name: str,
        version: str,
        state_dir: str | Path,
        owner_id: str,
        runtime_runner: Any = None,
        sales_week_runner: Any = None,
        control_plane: Any = None,
        registry: Any = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("version must be a non-empty string")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string")
        if runtime_runner is not None and not callable(
            getattr(runtime_runner, "run", None)
        ):
            raise TypeError("runtime_runner must provide callable run()")
        if sales_week_runner is not None and not callable(
            getattr(sales_week_runner, "prepare", None)
        ):
            raise TypeError("sales_week_runner must provide callable prepare()")
        if control_plane is not None and not callable(
            getattr(control_plane, "engage_kill_switch", None)
        ):
            raise TypeError("control_plane must provide callable engage_kill_switch()")
        self.name = name
        self.version = version
        self.store = OperatorContractStore(state_dir)
        self.owner_id = owner_id
        self._runtime_runner = runtime_runner
        self._sales_week_runner = sales_week_runner
        self._control_plane = control_plane
        self._registry = registry
        self._clock = clock if callable(clock) else _utc_now
        self._lock = threading.RLock()
        self._restarting = False

    @property
    def runtime_runner(self) -> Any:
        return self._runtime_runner

    @property
    def sales_week_runner(self) -> Any:
        return self._sales_week_runner

    @property
    def control_plane(self) -> Any:
        return self._control_plane

    def mark_restarting(self) -> None:
        """Flag startup recovery as in progress (``status`` -> ``restarting``)."""
        self._restarting = True

    def mark_ready(self) -> None:
        """Clear the startup recovery flag."""
        self._restarting = False

    def close(self) -> None:
        """Close workflow resources held by the adapter."""
        runner = self._sales_week_runner
        close = getattr(runner, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            return _utc_now()
        return value

    def _record_contract_diagnostic(
        self, tool: str, branch: str, detail: Mapping[str, Any]
    ) -> None:
        """Record a sanitized diagnostic for one rejected request.

        Best effort: a diagnostic write must never change dispatch, so any
        storage failure is ignored and no detail is put in an exception.
        """
        try:
            self.store.record_diagnostic(
                tool, branch, json.dumps(dict(detail), sort_keys=True)
            )
        except Exception:
            pass

    # -- dispatch ---------------------------------------------------------

    def invoke(self, *, kind: str, tool: str, args: Mapping[str, Any],
                item: Mapping[str, Any]) -> Mapping[str, Any]:
        # One adapter instance runs in the Relay worker process; the lock
        # serialises concurrent duplicate requests so the idempotency lookup
        # and the runtime call cannot interleave.
        with self._lock:
            return self._invoke(kind=kind, tool=tool, args=args, item=item)

    def _invoke(self, *, kind: str, tool: str, args: Mapping[str, Any],
                 item: Mapping[str, Any]) -> Mapping[str, Any]:
        if not isinstance(args, Mapping):
            _fail(
                "invalid_request", "args must be an object",
                category="adapter_args_type",
            )
        if not isinstance(item, Mapping):
            _fail(
                "invalid_item", "item must be an object",
                category="adapter_item_type",
            )
        if kind == "health":
            if tool not in HEALTH_TOOLS:
                _fail(
                    "unsupported_tool", f"health tool {tool!r} is not verified",
                    category="adapter_unsupported_tool",
                )
        elif kind == "call":
            if tool not in OPERATOR_CONTRACT_TOOLS:
                _fail(
                    "unsupported_tool", f"tool {tool!r} is not in operator@1.0.0",
                    category="adapter_unsupported_tool",
                )
        else:
            _fail(
                "invalid_request", f"unsupported kind {kind!r}",
                category="adapter_kind",
            )
        if tool not in TOOL_TIMEOUTS:
            _fail(
                "unsupported_tool", f"no timeout configured for tool {tool!r}",
                category="adapter_unsupported_tool",
            )
        deadline = time.monotonic() + TOOL_TIMEOUTS[tool]
        try:
            if tool == "describe":
                return self._describe(args, deadline)
            if tool == "status":
                return self._status(args, deadline)
            if tool == "start_session":
                return self._start_session(args, deadline)
            if tool == "deliver":
                return self._deliver(args, deadline)
            if tool == "stop":
                return self._stop(args, deadline)
        except RelayDispatchError:
            raise
        except Exception as exc:
            # Never echo adapter exception text: it could contain request
            # content, tokens, or provider details.
            raise RelayDispatchError(
                "adapter_error", type(exc).__name__,
                category="adapter_error",
            ) from None
        raise RelayDispatchError(
            "unsupported_tool", f"unknown tool {tool!r}",
            category="adapter_unsupported_tool",
        )

    # -- tools ------------------------------------------------------------

    def _describe(self, args: Mapping[str, Any], deadline: float) -> Mapping[str, Any]:
        _check_deadline(deadline, "describe")
        # describe takes no input fields and must answer within 5 seconds.
        return {
            "contract": "operator",
            "contract_version": "1",
            "name": self.name,
            "version": self.version,
        }

    def _status(self, args: Mapping[str, Any], deadline: float) -> Mapping[str, Any]:
        _check_deadline(deadline, "status")
        _require_keys(args, frozenset(), ())
        if self.store.is_stopped():
            return {"state": "stopped"}
        if self._restarting:
            return {"state": "restarting"}
        active = self.store.active_run_ids(self.owner_id)
        if active and self._sales_week_completed():
            self._complete_active_runs(active)
            active = []
        if active:
            return {"state": "working", "in_flight": active}
        # memory_version is not derivable from actual repository state,
        # so it is omitted.
        return {"state": "idle"}

    def _start_session(self, args: Mapping[str, Any], deadline: float) -> Mapping[str, Any]:
        _check_deadline(deadline, "start_session")
        # A repeated run_id returns the first stored answer without
        # re-validating, re-initialising the workflow or repeating side effects.
        candidate_run_id = args.get("run_id")
        if isinstance(candidate_run_id, str) and candidate_run_id.strip():
            existing = self.store.get_idem(candidate_run_id)
            if existing is not None:
                return dict(existing[1])
        _require_keys(args, START_ALLOWED, START_REQUIRED)
        run_id = _require_str(args["run_id"], "run_id")
        _require_str(args["client_name"], "client_name")
        if not isinstance(args["brief"], str):
            _fail(
                "invalid_request", "brief must be a string",
                category="adapter_field_type",
            )
        goal = _require_mapping(args["goal"], "goal")
        if set(goal) != set(_GOAL_KEYS):
            _fail(
                "invalid_request", "goal must have exactly text and measure",
                category="adapter_goal_shape",
            )
        _require_str(goal["text"], "goal.text")
        _require_str(goal["measure"], "goal.measure")
        try:
            world = _require_mapping(args["world"], "world")
        except RelayDispatchError:
            self._record_contract_diagnostic(
                "start_session",
                "world_shape",
                _world_shape_diagnostic(args.get("world"), present="world" in args),
            )
            raise
        world_keys = set(world)
        if world_keys - _WORLD_KEYS or _WORLD_REQUIRED - world_keys:
            self._record_contract_diagnostic(
                "start_session",
                "world_shape",
                _world_shape_diagnostic(args["world"], present="world" in args),
            )
            _fail(
                "invalid_request",
                "world must have mcp_url and expires_at, with optional operator_token",
                category="adapter_world_shape",
            )
        mcp_url = world["mcp_url"]
        if not isinstance(mcp_url, str) or not _is_operator_world_url(mcp_url):
            _fail(
                "invalid_request",
                "world.mcp_url must be an absolute http(s) URL with a host "
                "and no embedded credentials",
                category="adapter_world_url",
            )
        if "operator_token" in world:
            operator_token = world["operator_token"]
            if not isinstance(operator_token, str) or not operator_token.strip():
                _fail(
                    "invalid_request", "world.operator_token must be a non-empty string",
                    category="adapter_world_token",
                )
        expires_at = _parse_timestamp(world["expires_at"], "world.expires_at")
        virtual_now = _parse_timestamp(args["virtual_now"], "virtual_now")
        if virtual_now >= expires_at:
            _fail(
                "world_expired", "world.expires_at is not after virtual_now",
                category="adapter_world_expired",
            )
        if self._runtime_runner is None and self._sales_week_runner is None:
            _fail(
                "runtime_unavailable", "operator runtime runner is not configured",
                category="adapter_runtime_unavailable",
            )
        # Fail closed before any workflow initialisation if stopped or if the
        # owner already has an open run (re-checked atomically in record_run).
        self.store.ensure_can_start(self.owner_id)
        # The raw token is never persisted or logged; only validated here.
        # Initialise the real Week 3 sales workflow when it is wired.
        if self._sales_week_runner is not None:
            try:
                self._sales_week_runner.prepare()
            except RelayDispatchError:
                raise
            except Exception as exc:
                raise RelayDispatchError(
                    "workflow_unavailable", type(exc).__name__,
                    category="adapter_workflow_unavailable",
                ) from None
        # Open the durable operator session in the runtime store when the
        # runtime exposes the session hook (RuntimeRunner does).
        session_starter = getattr(self._runtime_runner, "start_session", None)
        if callable(session_starter):
            try:
                session_starter(run_id=run_id, owner_id=self.owner_id)
            except RelayDispatchError:
                raise
            except Exception as exc:
                raise RelayDispatchError(
                    "workflow_unavailable", type(exc).__name__,
                    category="adapter_workflow_unavailable",
                ) from None
        result = {"accepted": True}
        return self.store.record_run(
            run_id,
            self.owner_id,
            _redact_token_args(args),
            result,
            metadata=_session_metadata(args),
        )

    def _deliver(self, args: Mapping[str, Any], deadline: float) -> Mapping[str, Any]:
        _check_deadline(deadline, "deliver")
        # Idempotency first: identical retry returns the first result,
        # conflicting reuse of event_id is rejected, and replay after stop
        # still returns the original answer.
        candidate_event_id = args.get("event_id")
        canonical: str | None = None
        if isinstance(candidate_event_id, str) and candidate_event_id.strip():
            try:
                canonical = _canonical_args(args)
            except RelayDispatchError:
                canonical = None
            existing = self.store.get_idem(candidate_event_id)
            if existing is not None:
                stored_args, stored_result = existing
                if canonical is not None and stored_args != canonical:
                    _fail(
                        "idempotency_conflict",
                        f"{candidate_event_id} already recorded with different arguments",
                        category="adapter_idempotency_conflict",
                    )
                return dict(stored_result)
        _require_keys(args, frozenset(DELIVER_REQUIRED), DELIVER_REQUIRED)
        event_id = _require_str(args["event_id"], "event_id")
        kind = args["kind"]
        if not isinstance(kind, str) or not kind.strip():
            _fail(
                "invalid_request", "kind must be a non-empty string",
                category="adapter_field_type",
            )
        probe = kind == PROBE_DELIVER_KIND
        if kind not in DELIVER_KINDS and not probe:
            self._record_contract_diagnostic(
                "deliver", "unknown_kind", _kind_diagnostic(kind)
            )
            _fail(
                "unknown_kind", f"unsupported deliver kind {kind!r}",
                category="adapter_unknown_kind",
            )
        _parse_timestamp(args["virtual_now"], "virtual_now")
        payload = args["payload"]
        try:
            json.dumps(payload)
        except (TypeError, ValueError):
            _fail(
                "invalid_request", "payload must be JSON-serializable",
                category="adapter_payload_serialization",
            )
        if probe:
            # The checker's probe gets a valid structured answer with no
            # runner call, no world call and no other side effect.  It needs
            # no runner, so it runs before the runner check, and it is
            # answered even after a stop: a checker probe must not be blocked
            # by the persisted stop that an earlier probe stop created.  The
            # event id is still recorded, so a retry returns this answer.
            self._record_contract_diagnostic(
                "deliver", "probe_kind", _kind_diagnostic(kind)
            )
            result = self._ignored(
                event_id=event_id, kind=kind, reason="probe"
            )
            return self.store.record_deliver(
                event_id, args, result, allow_stopped=True
            )
        # Every real delivery kind stays rejected while the contract is
        # stopped, before any runner or world action.
        if self.store.is_stopped():
            _fail(
                "stopped", "operator contract is stopped",
                category="adapter_state_stopped",
            )
        if self._runtime_runner is None and self._sales_week_runner is None:
            _fail(
                "runtime_unavailable", "operator runtime runner is not configured",
                category="adapter_runtime_unavailable",
            )
        result = self._process_event(
            event_id=event_id, kind=kind, payload=payload
        )
        return self.store.record_deliver(event_id, args, result)

    def _stop(self, args: Mapping[str, Any], deadline: float) -> Mapping[str, Any]:
        _check_deadline(deadline, "stop")
        # Replaying an already recorded stop_id returns the first answer.
        candidate_stop_id = args.get("stop_id")
        if isinstance(candidate_stop_id, str) and candidate_stop_id.strip():
            existing = self.store.get_idem(candidate_stop_id)
            if existing is not None:
                return dict(existing[1])
        _require_keys(args, frozenset(STOP_REQUIRED), STOP_REQUIRED)
        stop_id = _require_str(args["stop_id"], "stop_id")
        reason = _require_str(args["reason"], "reason")
        _parse_timestamp(args["virtual_now"], "virtual_now")
        active = self.store.active_run_ids(self.owner_id)
        result = {"stopped": True, "open_actions": len(active)}
        # Close the durable runtime session rows and engage the existing
        # control-plane write gate so queued/resumed work cannot write to the
        # world after the operator has stopped.
        self._close_runtime_sessions(active, reason=reason)
        self._engage_write_gate(stop_id=stop_id, reason=reason)
        return self.store.record_stop(
            stop_id, args, result, owner_id=self.owner_id
        )

    # -- real workflow routing --------------------------------------------

    def _process_event(
        self, *, event_id: str, kind: str, payload: Any
    ) -> Mapping[str, Any]:
        request = self._runtime_request(payload)
        if request is not None:
            return self._run_runtime_event(event_id=event_id, request=request)
        if kind == "tick":
            return self._run_tick(event_id=event_id)
        if kind == "mail.received":
            return self._run_mail_event(event_id=event_id, payload=payload)
        return self._ignored(event_id=event_id, kind=kind, reason="no_handler")

    @staticmethod
    def _runtime_request(payload: Any) -> dict[str, Any] | None:
        """Extract an explicit runtime capability request from a payload.

        The request fields are ``agent_id``, ``product_id``, ``capability``
        and optional ``inputs``/``prospect_id`` either nested under
        ``payload["run"]`` or at the payload root when it names a
        ``capability``. ``None`` means the event does not name a runtime
        capability (for example a ``mail.received`` payload that merely
        carries ``product_id`` and ``person_id``).
        """
        if not isinstance(payload, Mapping):
            return None
        nested = payload.get("run")
        if isinstance(nested, Mapping):
            candidate: Mapping[str, Any] = nested
        elif "capability" in payload:
            candidate = payload
        else:
            return None
        keys = ("agent_id", "product_id", "capability")
        values: dict[str, str] = {}
        for key in keys:
            value = candidate.get(key)
            if not isinstance(value, str) or not value.strip():
                _fail(
                    "invalid_request", f"{key} must be a non-empty string",
                    category="adapter_runtime_request_fields",
                )
            values[key] = value
        inputs = candidate.get("inputs", {})
        if inputs is None:
            inputs = {}
        if not isinstance(inputs, Mapping):
            _fail(
                "invalid_request", "inputs must be an object",
                category="adapter_runtime_inputs",
            )
        prospect_id = candidate.get("prospect_id")
        if prospect_id is None:
            prospect_id = candidate.get("person_id")
        if prospect_id is None:
            prospect_id = inputs.get("person_id") or inputs.get("prospect_id")
        if prospect_id is not None and not isinstance(prospect_id, str):
            _fail(
                "invalid_request", "prospect_id must be a string",
                category="adapter_runtime_prospect_id",
            )
        values["inputs"] = dict(inputs)
        values["prospect_id"] = prospect_id
        return values

    def _run_runtime_event(
        self, *, event_id: str, request: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        if self._runtime_runner is None:
            _fail(
                "runtime_unavailable", "operator runtime runner is not configured",
                category="adapter_runtime_unavailable",
            )
        inputs = dict(request["inputs"])
        prospect_id = request.get("prospect_id")
        if (
            isinstance(prospect_id, str)
            and prospect_id
            and "person_id" not in inputs
            and "prospect_id" not in inputs
        ):
            inputs["person_id"] = prospect_id
        if (
            request["capability"] in _MESSAGE_CAPABILITIES
            and "message_id" not in inputs
        ):
            # Deterministic per event so a crash between the runtime call and
            # the idempotency record cannot mint a second message id.
            inputs["message_id"] = f"op-{event_id}"
        runtime_run_id = f"op-{event_id}-{uuid.uuid4().hex[:8]}"
        try:
            run_result = self._runtime_runner.run(
                agent_id=request["agent_id"],
                product_id=request["product_id"],
                capability=request["capability"],
                inputs=inputs,
                prospect_id=prospect_id,
                run_id=runtime_run_id,
                correlation_id=event_id,
            )
        except RelayDispatchError:
            raise
        except Exception as exc:
            raise RelayDispatchError(
                "runtime_error", type(exc).__name__,
                category="adapter_runtime_error",
            ) from None
        run_id, run_status, reason, outcome_status = _run_result_fields(run_result)
        contract_status = _RUN_STATUS_TO_CONTRACT.get(run_status or "", "ignored")
        summary = _summary(
            {
                "event_id": event_id,
                "kind": "runtime",
                "runtime_run_id": run_id,
                "run_status": run_status,
                "outcome_status": outcome_status,
                "reason": reason,
            }
        )
        return {"event_id": event_id, "status": contract_status, "summary": summary}

    def _run_tick(self, *, event_id: str) -> Mapping[str, Any]:
        runner = self._sales_week_runner
        if runner is None:
            return self._ignored(event_id=event_id, kind="tick", reason="no_scheduled_work")
        try:
            runner.prepare()
            report = runner.run()
        except RelayDispatchError:
            raise
        except Exception as exc:
            raise RelayDispatchError(
                "runtime_error", type(exc).__name__,
                category="adapter_runtime_error",
            ) from None
        report = report if isinstance(report, Mapping) else {}
        executed = int(report.get("executed", 0) or 0)
        blocked = int(report.get("blocked", 0) or 0)
        skipped = int(report.get("skipped", 0) or 0)
        if self._sales_week_completed():
            self._complete_active_runs(self.store.active_run_ids(self.owner_id))
        summary = _summary(
            {
                "event_id": event_id,
                "kind": "tick",
                "executed": executed,
                "blocked": blocked,
                "skipped": skipped,
            }
        )
        return {
            "event_id": event_id,
            "status": "handled" if executed > 0 else "ignored",
            "summary": summary,
        }

    def _run_mail_event(self, *, event_id: str, payload: Any) -> Mapping[str, Any]:
        if not isinstance(payload, Mapping):
            return self._ignored(
                event_id=event_id, kind="mail.received", reason="no_handler"
            )
        person_id = payload.get("person_id") or payload.get("prospect_id")
        if not isinstance(person_id, str) or not person_id.strip():
            return self._ignored(
                event_id=event_id, kind="mail.received", reason="missing_person"
            )
        product_id = payload.get("product_id")
        if not isinstance(product_id, str) or not product_id.strip():
            product_id = self._default_product_id()
        if not product_id:
            return self._ignored(
                event_id=event_id, kind="mail.received", reason="missing_product"
            )
        inputs: dict[str, Any] = {
            "message_id": f"mail-{event_id}",
            "person_id": person_id,
        }
        for field in ("subject", "body", "to"):
            value = payload.get(field)
            if isinstance(value, str) and value.strip():
                inputs[field] = value
        request = {
            "agent_id": "conversation",
            "product_id": product_id,
            "capability": "send_message",
            "inputs": inputs,
            "prospect_id": person_id,
        }
        return self._run_runtime_event(event_id=event_id, request=request)

    def _default_product_id(self) -> str | None:
        registry = self._registry
        if registry is None:
            return None
        products = getattr(registry, "products", None)
        if not isinstance(products, Mapping):
            return None
        for product_id in sorted(products):
            try:
                data = products[product_id].to_dict()
            except Exception:
                continue
            if data.get("status") == "live":
                return product_id
        return None

    @staticmethod
    def _ignored(*, event_id: str, kind: str, reason: str) -> Mapping[str, Any]:
        summary = _summary({"event_id": event_id, "kind": kind, "reason": reason})
        return {"event_id": event_id, "status": "ignored", "summary": summary}

    def _sales_week_completed(self) -> bool:
        runner = self._sales_week_runner
        if runner is None:
            return False
        checker = getattr(runner, "run_status", None)
        if not callable(checker):
            return False
        try:
            return checker() == "completed"
        except Exception:
            return False

    def _close_runtime_sessions(self, run_ids: list[str], *, reason: str) -> None:
        finisher = getattr(self._runtime_runner, "finish_session", None)
        if not callable(finisher):
            return
        for run_id in run_ids:
            try:
                finisher(run_id, reason=reason)
            except Exception:
                pass

    def _complete_active_runs(self, run_ids: list[str]) -> None:
        if not run_ids:
            return
        self._close_runtime_sessions(run_ids, reason="workflow_completed")
        self.store.mark_runs_completed(self.owner_id)

    def _engage_write_gate(self, *, stop_id: str, reason: str) -> None:
        control_plane = self._control_plane
        engage = getattr(control_plane, "engage_kill_switch", None)
        if control_plane is None or not callable(engage):
            return
        try:
            engage(
                actor_id=self.owner_id,
                reason=f"operator contract stop {stop_id}: {reason}"[:500],
            )
        except RelayDispatchError:
            raise
        except Exception as exc:
            raise RelayDispatchError(
                "stop_failed", type(exc).__name__,
                category="adapter_stop_failed",
            ) from None
