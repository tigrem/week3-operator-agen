"""Durable, scoped memory store (SQLite).

Three memory categories are supported:

* ``prospect`` - sourced facts, preferences, objections, contact permissions
  and interaction history for one prospect.
* ``system_work`` - incidents, investigations, technical evidence, actions
  taken and observed outcomes.
* ``business`` - owner decisions, approved commercial terms, pricing
  decisions and policy changes.

Every operation opens a fresh SQLite connection and writes inside an explicit
``BEGIN IMMEDIATE`` transaction. Records are never overwritten in place:
supersession is an explicit transition and conflicts remain distinguishable.
Forgetting is **logical suppression plus content scrubbing**; it is not
verified physical erasure (SQLite WAL pages/free pages, copies and backups are
outside this module's control).
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from ..identifiers import canonical_json, sha256_hex
from ..registry.loader import Registry, load_registry
from .errors import (
    DuplicateRecordError,
    InvalidMemoryTransition,
    MemoryScopeError,
    MemoryValidationError,
    RecordUnavailableError,
    UnsafeMemoryContentError,
)
from .safety import UNTRUSTED_SOURCE_TYPES, find_safety_violation

CATEGORIES = ("prospect", "system_work", "business")
CATEGORY_ORDER = {name: index for index, name in enumerate(CATEGORIES)}
KINDS_BY_CATEGORY: dict[str, frozenset[str]] = {
    "prospect": frozenset(
        {"fact", "preference", "objection", "contact_permission", "interaction", "commitment"}
    ),
    "system_work": frozenset(
        {"incident", "investigation", "technical_evidence", "action_taken", "observed_outcome", "open_item", "commitment"}
    ),
    "business": frozenset(
        {"owner_decision", "approved_term", "pricing_decision", "policy_change"}
    ),
}
SOURCE_TYPES = frozenset(
    {
        "inbound_email",
        "inbound_reply",
        "conversation",
        "owner_decision",
        "owner_statement",
        "registry",
        "tool_output",
        "observation",
        "derived",
        "import",
        "test_fixture",
    }
)
EVIDENCE_STATUSES = frozenset(
    {"observed", "reported", "inferred", "unverified", "disputed"}
)
VISIBILITIES = frozenset({"team", "agent"})
RETENTION_CLASSES = frozenset({"standard", "short", "legal_hold"})
_STATUSES = frozenset({"active", "superseded", "expired", "forgotten"})
_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,99}$")
_FACT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{1,80}$")
_FORGOTTEN_TOMBSTONE = {"forgotten": True}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memory_records (
    record_id TEXT PRIMARY KEY,
    category TEXT NOT NULL CHECK (category IN ('prospect', 'system_work', 'business')),
    kind TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    product_id TEXT,
    prospect_id TEXT,
    agent_id TEXT NOT NULL,
    visibility TEXT NOT NULL CHECK (visibility IN ('team', 'agent')),
    fact_key TEXT,
    content_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    untrusted INTEGER NOT NULL CHECK (untrusted IN (0, 1)),
    observed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    confidence REAL,
    evidence_status TEXT NOT NULL CHECK (evidence_status IN ('observed', 'reported', 'inferred', 'unverified', 'disputed')),
    valid_from TEXT,
    valid_until TEXT,
    supersedes TEXT REFERENCES memory_records(record_id),
    superseded_by TEXT REFERENCES memory_records(record_id),
    status TEXT NOT NULL CHECK (status IN ('active', 'superseded', 'expired', 'forgotten')),
    retention_class TEXT NOT NULL CHECK (retention_class IN ('standard', 'short', 'legal_hold')),
    retain_until TEXT,
    forgotten_at TEXT,
    forget_reason TEXT,
    derived_from_json TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    created_audit_id INTEGER,
    last_audit_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    event TEXT NOT NULL,
    record_id TEXT,
    category TEXT,
    owner_id TEXT,
    product_id TEXT,
    prospect_id TEXT,
    agent_id TEXT,
    reason TEXT,
    details_json TEXT NOT NULL,
    correlation_id TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_scope
    ON memory_records(owner_id, product_id, category, status);
CREATE INDEX IF NOT EXISTS idx_memory_prospect
    ON memory_records(prospect_id, category, status);
CREATE INDEX IF NOT EXISTS idx_memory_audit_record ON memory_audit(record_id);
"""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("stored timestamp must be timezone aware")
    return parsed.astimezone(timezone.utc)


def _aware(value: Any, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise MemoryValidationError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MemoryValidationError(f"{field} must be a non-empty string")
    return value


def _record_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "record_id": row["record_id"],
        "category": row["category"],
        "kind": row["kind"],
        "owner_id": row["owner_id"],
        "product_id": row["product_id"],
        "prospect_id": row["prospect_id"],
        "agent_id": row["agent_id"],
        "visibility": row["visibility"],
        "fact_key": row["fact_key"],
        "content": json.loads(row["content_json"]),
        "content_hash": row["content_hash"],
        "source_type": row["source_type"],
        "source_ref": row["source_ref"],
        "untrusted": bool(row["untrusted"]),
        "observed_at": row["observed_at"],
        "recorded_at": row["recorded_at"],
        "confidence": row["confidence"],
        "evidence_status": row["evidence_status"],
        "valid_from": row["valid_from"],
        "valid_until": row["valid_until"],
        "supersedes": row["supersedes"],
        "superseded_by": row["superseded_by"],
        "status": row["status"],
        "retention_class": row["retention_class"],
        "retain_until": row["retain_until"],
        "forgotten_at": row["forgotten_at"],
        "forget_reason": row["forget_reason"],
        "derived_from": json.loads(row["derived_from_json"]),
        "correlation_id": row["correlation_id"],
        "created_audit_id": row["created_audit_id"],
        "last_audit_id": row["last_audit_id"],
        "updated_at": row["updated_at"],
    }


@dataclass(frozen=True)
class MemoryQueryResult:
    records: tuple[dict[str, Any], ...]
    excluded: tuple[dict[str, Any], ...]


class MemoryStore:
    """Durable scoped memory with provenance, supersession and forgetting."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        registry: Registry | str | Path | None = None,
        clock: Any = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "memory.sqlite3"
        if registry is None:
            self._registry = load_registry()
        elif isinstance(registry, Registry):
            self._registry = registry
        else:
            self._registry = load_registry(registry)
        self._clock = clock
        self._initialize()

    # ------------------------------------------------------------- plumbing

    def _now(self) -> tuple[datetime, str]:
        if self._clock is None:
            value = datetime.now(timezone.utc)
        else:
            value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise MemoryValidationError("clock() must return a timezone-aware datetime")
        utc = value.astimezone(timezone.utc)
        return utc, _iso(utc)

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
            connection.execute("PRAGMA user_version = 1")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")

    @staticmethod
    def _audit(
        connection: sqlite3.Connection,
        *,
        timestamp: str,
        event: str,
        record: Mapping[str, Any],
        reason: str | None,
        details: Mapping[str, Any],
        correlation_id: str,
    ) -> int:
        cursor = connection.execute(
            """
            INSERT INTO memory_audit
                (timestamp, event, record_id, category, owner_id, product_id,
                 prospect_id, agent_id, reason, details_json, correlation_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                timestamp,
                event,
                record.get("record_id"),
                record.get("category"),
                record.get("owner_id"),
                record.get("product_id"),
                record.get("prospect_id"),
                record.get("agent_id"),
                reason,
                canonical_json(dict(details)),
                correlation_id,
            ),
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _row(connection: sqlite3.Connection, record_id: str) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM memory_records WHERE record_id = ?", (record_id,)
        ).fetchone()

    # ------------------------------------------------------- scope validation

    def _validate_owner_product_agent(
        self,
        *,
        owner_id: str,
        product_id: str,
        agent_id: str,
    ) -> Mapping[str, Any]:
        try:
            self._registry.owner(owner_id)
        except KeyError as exc:
            raise MemoryScopeError(
                f"unknown owner {owner_id!r}", reason="unknown_owner"
            ) from exc
        try:
            product = self._registry.product(product_id)
        except KeyError as exc:
            raise MemoryScopeError(
                f"unknown product {product_id!r}", reason="unknown_product"
            ) from exc
        if product["owner_id"] != owner_id:
            raise MemoryScopeError(
                "product does not belong to the requesting owner",
                reason="cross_owner_request_denied",
            )
        try:
            agent = self._registry.agent(agent_id)
        except KeyError as exc:
            raise MemoryScopeError(
                f"unknown agent {agent_id!r}", reason="unknown_agent"
            ) from exc
        if agent.get("status") != "active":
            raise MemoryScopeError(
                f"agent {agent_id!r} is not active", reason="agent_inactive"
            )
        return agent

    def _validate_record_scope(
        self,
        *,
        owner_id: str,
        product_id: str | None,
        agent_id: str,
        category: str,
        prospect_id: str | None,
    ) -> Mapping[str, Any]:
        if category not in CATEGORIES:
            raise MemoryValidationError(f"unknown memory category {category!r}")
        try:
            self._registry.owner(owner_id)
        except KeyError as exc:
            raise MemoryScopeError(
                f"unknown owner {owner_id!r}", reason="unknown_owner"
            ) from exc
        if product_id is not None:
            try:
                product = self._registry.product(product_id)
            except KeyError as exc:
                raise MemoryScopeError(
                    f"unknown product {product_id!r}", reason="unknown_product"
                ) from exc
            if product["owner_id"] != owner_id:
                raise MemoryScopeError(
                    "product does not belong to the record owner",
                    reason="cross_owner_request_denied",
                )
        if category == "prospect":
            if product_id is None:
                raise MemoryValidationError("prospect memory requires product_id")
            if not prospect_id:
                raise MemoryValidationError("prospect memory requires prospect_id")
        elif category == "system_work" and product_id is None:
            raise MemoryValidationError("system_work memory requires product_id")
        if category == "business" and agent_id == owner_id:
            # Owner decisions, approved terms and policy changes are authored
            # by the owner, not by an agent role.
            return {"id": owner_id, "memory": {"read": ["business"], "write": ["business"]}}
        try:
            agent = self._registry.agent(agent_id)
        except KeyError as exc:
            raise MemoryScopeError(
                f"unknown agent {agent_id!r}", reason="unknown_agent"
            ) from exc
        if agent.get("status") != "active":
            raise MemoryScopeError(
                f"agent {agent_id!r} is not active", reason="agent_inactive"
            )
        if category not in agent["memory"]["write"]:
            raise MemoryScopeError(
                f"agent {agent_id!r} is not allowed to write {category!r} memory",
                reason="category_write_forbidden",
            )
        return agent

    # -------------------------------------------------------------- recording

    def record(
        self,
        record_id: str | None = None,
        *,
        category: str,
        kind: str,
        owner_id: str,
        product_id: str | None,
        agent_id: str,
        content: Mapping[str, Any],
        source_type: str,
        source_ref: str,
        observed_at: datetime,
        prospect_id: str | None = None,
        confidence: float | None = None,
        evidence_status: str = "reported",
        valid_from: datetime | None = None,
        valid_until: datetime | None = None,
        supersedes: str | None = None,
        retention_class: str = "standard",
        retain_until: datetime | None = None,
        derived_from: Sequence[str] = (),
        visibility: str = "team",
        fact_key: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        self._validate_record_scope(
            owner_id=owner_id,
            product_id=product_id,
            agent_id=agent_id,
            category=category,
            prospect_id=prospect_id,
        )
        if kind not in KINDS_BY_CATEGORY[category]:
            raise MemoryValidationError(
                f"kind {kind!r} is not valid for category {category!r}"
            )
        if source_type not in SOURCE_TYPES:
            raise MemoryValidationError(f"unknown source_type {source_type!r}")
        source_ref = _require_str(source_ref, "source_ref")
        if not isinstance(content, Mapping) or not content:
            raise MemoryValidationError("content must be a non-empty JSON object")
        content_dict = deepcopy(dict(content))
        try:
            canonical_json(content_dict)
        except (TypeError, ValueError) as exc:
            raise MemoryValidationError(f"content must be JSON-serializable: {exc}") from exc
        violation = find_safety_violation(content_dict, "$.content")
        if violation is not None:
            raise UnsafeMemoryContentError(violation)
        if evidence_status not in EVIDENCE_STATUSES:
            raise MemoryValidationError(f"unknown evidence_status {evidence_status!r}")
        if confidence is not None:
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                raise MemoryValidationError("confidence must be a number in [0, 1]")
            if not 0.0 <= float(confidence) <= 1.0:
                raise MemoryValidationError("confidence must be in [0, 1]")
            confidence = float(confidence)
        if visibility not in VISIBILITIES:
            raise MemoryValidationError(f"unknown visibility {visibility!r}")
        if retention_class not in RETENTION_CLASSES:
            raise MemoryValidationError(f"unknown retention_class {retention_class!r}")
        if fact_key is not None:
            if not isinstance(fact_key, str) or not _FACT_KEY_RE.match(fact_key):
                raise MemoryValidationError(
                    "fact_key must match ^[a-z0-9][a-z0-9_.:-]{1,80}$"
                )
        derived = list(derived_from or [])
        for item in derived:
            _require_str(item, "derived_from entry")
        if source_type == "derived" and not derived:
            raise MemoryValidationError("derived facts require non-empty derived_from")
        if prospect_id is not None:
            _require_str(prospect_id, "prospect_id")
        if record_id is not None:
            if not isinstance(record_id, str) or not _RECORD_ID_RE.match(record_id):
                raise MemoryValidationError(
                    "record_id must be 3-100 chars of [A-Za-z0-9._:-]"
                )

        recorded_dt, recorded_iso = self._now()
        observed_dt = _aware(observed_at, "observed_at")
        if observed_dt > recorded_dt + timedelta(seconds=1):
            raise MemoryValidationError("observed_at cannot be in the future")
        observed_iso = _iso(observed_dt)
        valid_from_iso = None
        valid_until_iso = None
        if valid_from is not None:
            valid_from_iso = _iso(_aware(valid_from, "valid_from"))
        if valid_until is not None:
            valid_until_iso = _iso(_aware(valid_until, "valid_until"))
        if valid_from_iso and valid_until_iso and valid_until_iso <= valid_from_iso:
            raise MemoryValidationError("valid_until must be later than valid_from")
        retain_until_iso = None
        if retain_until is not None:
            retain_until_iso = _iso(_aware(retain_until, "retain_until"))

        content_hash = sha256_hex(content_dict)
        if record_id is None:
            seed = {
                "owner_id": owner_id,
                "product_id": product_id,
                "prospect_id": prospect_id,
                "category": category,
                "kind": kind,
                "agent_id": agent_id,
                "source_type": source_type,
                "source_ref": source_ref,
                "observed_at": observed_iso,
                "content_hash": content_hash,
                "fact_key": fact_key,
            }
            record_id = f"mem-{sha256_hex(seed)[:24]}"
        corr = correlation_id if isinstance(correlation_id, str) and correlation_id.strip() else f"mem-{record_id}"
        untrusted = source_type in UNTRUSTED_SOURCE_TYPES

        with self.transaction() as conn:
            if self._row(conn, record_id) is not None:
                raise DuplicateRecordError(f"memory record {record_id!r} already exists")
            if supersedes is not None:
                old = self._row(conn, supersedes)
                if old is None:
                    raise RecordUnavailableError(
                        f"cannot supersede missing record {supersedes!r}"
                    )
                if (
                    old["owner_id"] != owner_id
                    or old["category"] != category
                    or old["product_id"] != product_id
                    or old["prospect_id"] != prospect_id
                ):
                    raise MemoryScopeError(
                        "superseding record must match the old record scope",
                        reason="supersede_scope_mismatch",
                    )
                if old["status"] != "active":
                    raise RecordUnavailableError(
                        f"cannot supersede {old['status']} record {supersedes!r}",
                        reason="record_not_active",
                    )
            for parent_id in derived:
                parent = self._row(conn, parent_id)
                if parent is None or parent["status"] == "forgotten":
                    raise RecordUnavailableError(
                        f"derived record source {parent_id!r} is missing or forgotten",
                        reason="derived_source_unavailable",
                    )
                if parent["owner_id"] != owner_id:
                    raise MemoryScopeError(
                        "derived record source belongs to a different owner",
                        reason="cross_owner_request_denied",
                    )
            cursor = conn.execute(
                """
                INSERT INTO memory_records
                    (record_id, category, kind, owner_id, product_id, prospect_id,
                     agent_id, visibility, fact_key, content_json, content_hash,
                     source_type, source_ref, untrusted, observed_at, recorded_at,
                     confidence, evidence_status, valid_from, valid_until,
                     supersedes, superseded_by, status, retention_class,
                     retain_until, forgotten_at, forget_reason, derived_from_json,
                     correlation_id, created_audit_id, last_audit_id,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, NULL, 'active', ?, ?, NULL, NULL, ?, ?, NULL, NULL, ?, ?)
                """,
                (
                    record_id,
                    category,
                    kind,
                    owner_id,
                    product_id,
                    prospect_id,
                    agent_id,
                    visibility,
                    fact_key,
                    canonical_json(content_dict),
                    content_hash,
                    source_type,
                    source_ref,
                    1 if untrusted else 0,
                    observed_iso,
                    recorded_iso,
                    confidence,
                    evidence_status,
                    valid_from_iso,
                    valid_until_iso,
                    supersedes,
                    retention_class,
                    retain_until_iso,
                    canonical_json(derived),
                    corr,
                    recorded_iso,
                    recorded_iso,
                ),
            )
            del cursor
            audit_id = self._audit(
                conn,
                timestamp=recorded_iso,
                event="memory_recorded",
                record={
                    "record_id": record_id,
                    "category": category,
                    "owner_id": owner_id,
                    "product_id": product_id,
                    "prospect_id": prospect_id,
                    "agent_id": agent_id,
                },
                reason=None,
                details={
                    "content_hash": content_hash,
                    "kind": kind,
                    "source_type": source_type,
                    "source_ref": source_ref,
                    "observed_at": observed_iso,
                    "evidence_status": evidence_status,
                    "confidence": confidence,
                    "supersedes": supersedes,
                    "derived_from": derived,
                    "untrusted": untrusted,
                    "visibility": visibility,
                },
                correlation_id=corr,
            )
            conn.execute(
                "UPDATE memory_records SET created_audit_id = ?, last_audit_id = ? WHERE record_id = ?",
                (audit_id, audit_id, record_id),
            )
            if supersedes is not None:
                old_hash = conn.execute(
                    "SELECT content_hash FROM memory_records WHERE record_id = ?",
                    (supersedes,),
                ).fetchone()["content_hash"]
                conn.execute(
                    """
                    UPDATE memory_records
                       SET status = 'superseded', superseded_by = ?, updated_at = ?
                     WHERE record_id = ? AND status = 'active'
                    """,
                    (record_id, recorded_iso, supersedes),
                )
                sup_audit_id = self._audit(
                    conn,
                    timestamp=recorded_iso,
                    event="memory_superseded",
                    record={
                        "record_id": supersedes,
                        "category": category,
                        "owner_id": owner_id,
                        "product_id": product_id,
                        "prospect_id": prospect_id,
                        "agent_id": agent_id,
                    },
                    reason="superseded_by_new_record",
                    details={
                        "superseded_by": record_id,
                        "old_content_hash": old_hash,
                        "new_content_hash": content_hash,
                    },
                    correlation_id=corr,
                )
                conn.execute(
                    "UPDATE memory_records SET last_audit_id = ? WHERE record_id = ?",
                    (sup_audit_id, supersedes),
                )
                conn.execute(
                    "UPDATE memory_records SET last_audit_id = ? WHERE record_id = ?",
                    (sup_audit_id, record_id),
                )
            row = self._row(conn, record_id)
            assert row is not None
            return _record_from_row(row)

    def supersede(
        self,
        record_id: str,
        replacement: Mapping[str, Any],
        *,
        owner_id: str,
        product_id: str,
        agent_id: str,
    ) -> dict[str, Any]:
        """Atomically insert a replacement and mark the old record superseded."""

        with self._connect() as conn:
            old_row = conn.execute(
                "SELECT * FROM memory_records WHERE record_id = ?", (record_id,)
            ).fetchone()
        if old_row is None:
            raise RecordUnavailableError(f"missing record {record_id!r}")
        old = _record_from_row(old_row)
        if old["owner_id"] != owner_id:
            raise MemoryScopeError(
                "record belongs to a different owner", reason="cross_owner_request_denied"
            )
        if old["product_id"] not in (None, product_id):
            raise MemoryScopeError(
                "record belongs to a different product", reason="cross_product_request_denied"
            )
        if old["status"] == "forgotten":
            raise RecordUnavailableError(
                "forgotten records cannot be resurrected by supersession",
                reason="record_forgotten",
            )
        if old["status"] != "active":
            raise InvalidMemoryTransition(
                f"cannot supersede {old['status']} record {record_id!r}"
            )
        payload = dict(replacement)
        if "record_id" in payload:
            payload.setdefault("new_record_id", payload.pop("record_id"))
        new_id = payload.pop("new_record_id", None)
        for required in ("source_type", "source_ref", "observed_at", "content"):
            if required not in payload:
                raise MemoryValidationError(
                    f"replacement is missing required field {required!r}"
                )
        fields: dict[str, Any] = {
            "category": old["category"],
            "kind": old["kind"],
            "owner_id": owner_id,
            "product_id": old["product_id"],
            "prospect_id": old["prospect_id"],
            "agent_id": payload.pop("agent_id", agent_id),
            "visibility": old["visibility"],
            "fact_key": old["fact_key"],
            "source_type": payload.pop("source_type"),
            "source_ref": payload.pop("source_ref"),
            "observed_at": payload.pop("observed_at"),
            "content": payload.pop("content"),
            "supersedes": record_id,
        }
        allowed = {
            "kind",
            "prospect_id",
            "visibility",
            "fact_key",
            "evidence_status",
            "confidence",
            "valid_from",
            "valid_until",
            "retention_class",
            "retain_until",
            "derived_from",
            "correlation_id",
        }
        unknown = set(payload) - allowed
        if unknown:
            raise MemoryValidationError(f"unknown replacement fields: {sorted(unknown)}")
        fields.update(payload)
        if fields["prospect_id"] != old["prospect_id"]:
            # Moving a record to another prospect would break isolation.
            raise MemoryScopeError(
                "a replacement cannot change prospect scope",
                reason="supersede_scope_mismatch",
            )
        return self.record(new_id, **fields)

    # ----------------------------------------------------- expiry / retention

    def _assert_actor_can_manage(self, row: Mapping[str, Any], actor_id: str) -> None:
        if actor_id == row["owner_id"]:
            return
        try:
            agent = self._registry.agent(actor_id)
        except KeyError as exc:
            raise MemoryScopeError(
                f"unknown actor {actor_id!r}", reason="unknown_agent"
            ) from exc
        if agent.get("status") != "active":
            raise MemoryScopeError(f"actor {actor_id!r} is inactive", reason="agent_inactive")
        if row["category"] not in agent["memory"]["write"]:
            raise MemoryScopeError(
                "actor cannot manage this memory category", reason="category_write_forbidden"
            )

    def expire(
        self,
        record_id: str,
        *,
        reason: str,
        actor_id: str,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        reason = _require_str(reason, "reason")
        _, now_iso = self._now()
        at_iso = _iso(_aware(at, "at")) if at is not None else now_iso
        with self.transaction() as conn:
            row = self._row(conn, record_id)
            if row is None:
                raise RecordUnavailableError(f"missing record {record_id!r}")
            record = _record_from_row(row)
            if record["status"] == "forgotten":
                raise RecordUnavailableError(
                    "forgotten records cannot be expired", reason="record_forgotten"
                )
            self._assert_actor_can_manage(record, actor_id)
            if record["status"] != "active":
                raise InvalidMemoryTransition(
                    f"cannot expire {record['status']} record {record_id!r}"
                )
            audit_id = self._audit(
                conn,
                timestamp=at_iso,
                event="memory_expired",
                record=record,
                reason=reason,
                details={"content_hash": record["content_hash"], "explicit": True},
                correlation_id=record["correlation_id"],
            )
            conn.execute(
                """
                UPDATE memory_records
                   SET status = 'expired', updated_at = ?, last_audit_id = ?
                 WHERE record_id = ? AND status = 'active'
                """,
                (at_iso, audit_id, record_id),
            )
            updated = self._row(conn, record_id)
            assert updated is not None
            return _record_from_row(updated)

    def expire_due(self, *, actor_id: str, at: datetime | None = None) -> list[str]:
        """Mark active records whose valid_until has elapsed as expired."""

        now_dt, now_iso = self._now()
        at_dt = _aware(at, "at") if at is not None else now_dt
        at_iso = _iso(at_dt)
        expired: list[str] = []
        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memory_records
                 WHERE status = 'active' AND valid_until IS NOT NULL AND valid_until <= ?
                 ORDER BY record_id
                """,
                (at_iso,),
            ).fetchall()
            for row in rows:
                record = _record_from_row(row)
                self._assert_actor_can_manage(record, actor_id)
                audit_id = self._audit(
                    conn,
                    timestamp=now_iso,
                    event="memory_expired",
                    record=record,
                    reason="valid_until_elapsed",
                    details={"valid_until": record["valid_until"], "explicit": False},
                    correlation_id=record["correlation_id"],
                )
                conn.execute(
                    """
                    UPDATE memory_records
                       SET status = 'expired', updated_at = ?, last_audit_id = ?
                     WHERE record_id = ? AND status = 'active'
                    """,
                    (now_iso, audit_id, record["record_id"]),
                )
                expired.append(record["record_id"])
        return expired

    def retention_due(self, *, at: datetime | None = None) -> list[dict[str, Any]]:
        """List non-forgotten records whose retention window has elapsed.

        Retention is reported only; nothing is deleted automatically.
        """

        now_dt, _ = self._now()
        at_iso = _iso(_aware(at, "at")) if at is not None else _iso(now_dt)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT record_id, category, owner_id, product_id, prospect_id,
                       status, retention_class, retain_until
                  FROM memory_records
                 WHERE status != 'forgotten' AND retain_until IS NOT NULL AND retain_until <= ?
                 ORDER BY retain_until, record_id
                """,
                (at_iso,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- forgetting

    def forget(
        self,
        record_id: str,
        *,
        reason: str,
        actor_id: str,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Logically suppress a record and scrub its content.

        Cascades to newer superseding records and facts derived from the
        forgotten record. This is not verified physical erasure: a tombstone
        row, audit metadata, SQLite WAL pages and any backups may remain.
        """

        reason = _require_str(reason, "reason")
        _, now_iso = self._now()
        corr = (
            correlation_id
            if isinstance(correlation_id, str) and correlation_id.strip()
            else f"forget-{record_id}"
        )
        with self.transaction() as conn:
            start = self._row(conn, record_id)
            if start is None:
                raise RecordUnavailableError(f"missing record {record_id!r}")
            start_record = _record_from_row(start)
            self._assert_actor_can_manage(start_record, actor_id)
            if start_record["status"] == "forgotten":
                return {
                    "record_id": record_id,
                    "logical_suppression": True,
                    "content_scrubbed": True,
                    "physical_erasure_verified": False,
                    "already_forgotten": True,
                    "forgotten_record_ids": [record_id],
                    "cascaded_record_ids": [],
                    "limitation": (
                        "Logical suppression only; prior copies (SQLite WAL/free pages, "
                        "backups, audit metadata) are not physically erased or verified."
                    ),
                }
            rows = conn.execute(
                "SELECT * FROM memory_records WHERE owner_id = ? ORDER BY record_id",
                (start_record["owner_id"],),
            ).fetchall()
            records = {row["record_id"]: _record_from_row(row) for row in rows}
            cascade: list[str] = [record_id]
            seen = {record_id}
            index = 0
            while index < len(cascade):
                current = cascade[index]
                index += 1
                current_record = records.get(current)
                if current_record is None:
                    continue
                children: list[str] = []
                if current_record["superseded_by"]:
                    children.append(current_record["superseded_by"])
                for candidate in records.values():
                    if candidate["status"] == "forgotten":
                        continue
                    if candidate["supersedes"] == current:
                        children.append(candidate["record_id"])
                    if current in candidate["derived_from"]:
                        children.append(candidate["record_id"])
                for child in sorted(set(children)):
                    if child not in seen:
                        seen.add(child)
                        cascade.append(child)
            for target_id in cascade:
                target = records[target_id]
                if target["status"] == "forgotten":
                    continue
                audit_id = self._audit(
                    conn,
                    timestamp=now_iso,
                    event="memory_forgotten",
                    record=target,
                    reason=reason,
                    details={
                        "content_scrubbed": True,
                        "logical_suppression": True,
                        "physical_erasure_verified": False,
                        "prior_content_hash": target["content_hash"],
                        "cascade_root": None if target_id == record_id else record_id,
                        "supersedes": target["supersedes"],
                        "superseded_by": target["superseded_by"],
                        "derived_from": target["derived_from"],
                    },
                    correlation_id=corr,
                )
                conn.execute(
                    """
                    UPDATE memory_records
                       SET status = 'forgotten',
                           content_json = ?,
                           forgotten_at = ?,
                           forget_reason = ?,
                           updated_at = ?,
                           last_audit_id = ?
                     WHERE record_id = ?
                    """,
                    (
                        canonical_json(_FORGOTTEN_TOMBSTONE),
                        now_iso,
                        reason,
                        now_iso,
                        audit_id,
                        target_id,
                    ),
                )
        return {
            "record_id": record_id,
            "logical_suppression": True,
            "content_scrubbed": True,
            "physical_erasure_verified": False,
            "already_forgotten": False,
            "forgotten_record_ids": cascade,
            "cascaded_record_ids": cascade[1:],
            "limitation": (
                "Logical suppression and content scrubbing only; SQLite WAL/free "
                "pages, backups and audit metadata are not physically erased or verified."
            ),
        }

    # -------------------------------------------------------------- retrieval

    def query(
        self,
        *,
        owner_id: str,
        product_id: str,
        agent_id: str,
        categories: Sequence[str] | None = None,
        prospect_id: str | None = None,
        kinds: Sequence[str] | None = None,
        fact_key: str | None = None,
        include_history: bool = False,
        now: datetime | None = None,
    ) -> MemoryQueryResult:
        agent = self._validate_owner_product_agent(
            owner_id=owner_id, product_id=product_id, agent_id=agent_id
        )
        allowed_read = set(agent["memory"]["read"])
        if categories is None:
            requested = [name for name in CATEGORIES if name in allowed_read]
        else:
            requested = list(categories)
            for name in requested:
                if name not in CATEGORIES:
                    raise MemoryValidationError(f"unknown memory category {name!r}")
                if name not in allowed_read:
                    raise MemoryScopeError(
                        f"agent {agent_id!r} may not read {name!r} memory",
                        reason="category_read_forbidden",
                    )
        requested = list(dict.fromkeys(requested))
        if not requested:
            return MemoryQueryResult(records=(), excluded=())
        if "prospect" in requested and not prospect_id:
            raise MemoryScopeError(
                "prospect-specific retrieval requires prospect_id",
                reason="prospect_id_required",
            )
        if now is None:
            now_dt, _ = self._now()
        else:
            now_dt = _aware(now, "now")
        now_iso = _iso(now_dt)
        kind_filter = set(kinds) if kinds is not None else None
        placeholders = ",".join("?" for _ in requested)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM memory_records
                 WHERE owner_id = ? AND status != 'forgotten'
                   AND category IN ({placeholders})
                 ORDER BY record_id
                """,
                (owner_id, *requested),
            ).fetchall()

        records: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        for row in rows:
            record = _record_from_row(row)
            # Product scope.
            record_product = record["product_id"]
            product_ok = record_product == product_id or (
                record_product is None and record["category"] == "business"
            )
            if not product_ok:
                continue
            # Prospect scope.
            if record["category"] == "prospect":
                if record["prospect_id"] != prospect_id:
                    continue
            else:
                if prospect_id is None:
                    if record["prospect_id"] is not None:
                        continue
                elif record["prospect_id"] not in (None, prospect_id):
                    continue
            # Agent visibility scope.
            if record["visibility"] == "agent" and record["agent_id"] != agent_id:
                continue
            if kind_filter is not None and record["kind"] not in kind_filter:
                continue
            if fact_key is not None and record["fact_key"] != fact_key:
                continue
            elapsed_expiry = bool(
                record["valid_until"] is not None and record["valid_until"] <= now_iso
            )
            if record["status"] == "forgotten":
                continue
            if record["status"] == "superseded":
                if include_history:
                    record["effective_status"] = "superseded"
                    records.append(record)
                else:
                    excluded.append({"record_id": record["record_id"], "reason": "superseded"})
                continue
            if record["status"] == "expired" or elapsed_expiry:
                if include_history:
                    record["effective_status"] = "expired"
                    record["expired_by_valid_until"] = elapsed_expiry
                    records.append(record)
                else:
                    excluded.append({"record_id": record["record_id"], "reason": "expired"})
                continue
            record["effective_status"] = "active"
            records.append(record)

        records.sort(
            key=lambda item: (
                -_parse_iso(item["observed_at"]).timestamp(),
                CATEGORY_ORDER.get(item["category"], 99),
                item["record_id"],
            )
        )
        excluded.sort(key=lambda item: (item["record_id"], item["reason"]))
        return MemoryQueryResult(records=tuple(records), excluded=tuple(excluded))

    def retrieve(
        self,
        *,
        owner_id: str,
        product_id: str,
        agent_id: str,
        categories: Sequence[str] | None = None,
        prospect_id: str | None = None,
        kinds: Sequence[str] | None = None,
        fact_key: str | None = None,
        include_history: bool = False,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        return list(
            self.query(
                owner_id=owner_id,
                product_id=product_id,
                agent_id=agent_id,
                categories=categories,
                prospect_id=prospect_id,
                kinds=kinds,
                fact_key=fact_key,
                include_history=include_history,
                now=now,
            ).records
        )

    def get(
        self,
        record_id: str,
        *,
        owner_id: str,
        product_id: str,
        agent_id: str,
        prospect_id: str | None = None,
        include_history: bool = True,
    ) -> dict[str, Any] | None:
        """Return one record if it is inside the caller's scope.

        Forgotten records behave as absent. Superseded/expired records are
        returned only with ``include_history=True`` (default) and carry their
        status so callers can distinguish them from current records.
        """

        agent = self._validate_owner_product_agent(
            owner_id=owner_id, product_id=product_id, agent_id=agent_id
        )
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_records WHERE record_id = ?", (record_id,)
            ).fetchone()
        if row is None:
            return None
        record = _record_from_row(row)
        if record["status"] == "forgotten":
            return None
        if record["category"] not in agent["memory"]["read"]:
            raise MemoryScopeError(
                "agent may not read this memory category",
                reason="category_read_forbidden",
            )
        if record["owner_id"] != owner_id:
            raise MemoryScopeError(
                "record belongs to a different owner",
                reason="cross_owner_request_denied",
            )
        if not (
            record["product_id"] == product_id
            or (record["product_id"] is None and record["category"] == "business")
        ):
            raise MemoryScopeError(
                "record belongs to a different product",
                reason="cross_product_request_denied",
            )
        if record["category"] == "prospect":
            if prospect_id is None or record["prospect_id"] != prospect_id:
                raise MemoryScopeError(
                    "prospect record is outside the requested prospect scope",
                    reason="cross_prospect_request_denied",
                )
        elif record["prospect_id"] is not None and record["prospect_id"] != prospect_id:
            raise MemoryScopeError(
                "record is tied to a different prospect",
                reason="cross_prospect_request_denied",
            )
        if record["visibility"] == "agent" and record["agent_id"] != agent_id:
            raise MemoryScopeError(
                "record is private to another agent",
                reason="agent_private_record_denied",
            )
        if not include_history and record["status"] != "active":
            return None
        return record

    def scope_exclusion_summary(
        self,
        *,
        owner_id: str,
        product_id: str,
        agent_id: str,
        prospect_id: str | None,
        categories: Sequence[str],
    ) -> dict[str, int]:
        """Aggregate counts of out-of-scope or forgotten memory records.

        Only counts are returned: no record ids, scopes, prospect ids or
        content, so manifest metadata cannot leak excluded values.
        """

        requested = set(categories)
        counts = {
            "other_products": 0,
            "other_prospects": 0,
            "agent_private": 0,
            "forgotten": 0,
        }
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT category, product_id, prospect_id, agent_id, visibility, status "
                "FROM memory_records WHERE owner_id = ? ORDER BY record_id",
                (owner_id,),
            ).fetchall()
        for row in rows:
            if row["status"] == "forgotten":
                counts["forgotten"] += 1
                continue
            if row["category"] not in requested:
                continue
            product_ok = row["product_id"] == product_id or (
                row["product_id"] is None and row["category"] == "business"
            )
            if not product_ok:
                counts["other_products"] += 1
                continue
            if row["category"] == "prospect":
                if row["prospect_id"] != prospect_id:
                    counts["other_prospects"] += 1
                    continue
            elif prospect_id is None:
                if row["prospect_id"] is not None:
                    counts["other_prospects"] += 1
                    continue
            elif row["prospect_id"] not in (None, prospect_id):
                counts["other_prospects"] += 1
                continue
            if row["visibility"] == "agent" and row["agent_id"] != agent_id:
                counts["agent_private"] += 1
        return {key: value for key, value in counts.items() if value}

    def record_context_assembly(self, manifest: Mapping[str, Any]) -> int:
        """Append a metadata-only context assembly audit event.

        Only identifiers, versions, hashes, source record ids, exclusion
        reasons and sizes are stored. Assembled content is never written to
        the audit log.
        """

        _, now_iso = self._now()
        content_hash = str(manifest.get("content_hash", ""))
        correlation_id = manifest.get("correlation_id")
        if not isinstance(correlation_id, str) or not correlation_id.strip():
            correlation_id = f"ctx-{content_hash[:16]}"
        provenance = manifest.get("provenance", [])
        source_refs = [
            item.get("source_ref")
            for item in provenance
            if isinstance(item, Mapping) and item.get("source_ref")
        ]
        details = {
            "agent_version": manifest.get("agent_version"),
            "agent_hash": manifest.get("agent_hash"),
            "recipe_id": manifest.get("recipe_id"),
            "recipe_version": manifest.get("recipe_version"),
            "recipe_hash": manifest.get("recipe_hash"),
            "product_version": manifest.get("product_version"),
            "product_hash": manifest.get("product_hash"),
            "registry_hash": manifest.get("registry_hash"),
            "evaluated_at": manifest.get("evaluated_at"),
            "source_record_ids": list(manifest.get("source_record_ids", [])),
            "source_refs": source_refs,
            "exclusions": deepcopy(list(manifest.get("exclusions", []))),
            "conflicts": deepcopy(list(manifest.get("conflicts", []))),
            "missing_sources": list(manifest.get("missing_sources", [])),
            "authoritative_state": deepcopy(manifest.get("authoritative_state", {})),
            "content_hash": content_hash,
            "size_chars": manifest.get("size_chars"),
            "size_bytes": manifest.get("size_bytes"),
            "size_budget_chars": manifest.get("size_budget_chars"),
            "size_budget_bytes": manifest.get("size_budget_bytes"),
            "budget_truncated": manifest.get("budget_truncated"),
            "token_counting": manifest.get("token_counting"),
        }
        with self.transaction() as conn:
            audit_id = self._audit(
                conn,
                timestamp=now_iso,
                event="context_assembled",
                record={
                    "record_id": None,
                    "category": None,
                    "owner_id": manifest.get("owner_id"),
                    "product_id": manifest.get("product_id"),
                    "prospect_id": manifest.get("prospect_id"),
                    "agent_id": manifest.get("agent_id"),
                },
                reason=None,
                details=details,
                correlation_id=correlation_id,
            )
        return audit_id

    # ------------------------------------------------------------------ audit

    def audit_records(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM memory_audit ORDER BY id").fetchall()
        return [
            {
                "id": row["id"],
                "timestamp": row["timestamp"],
                "event": row["event"],
                "record_id": row["record_id"],
                "category": row["category"],
                "owner_id": row["owner_id"],
                "product_id": row["product_id"],
                "prospect_id": row["prospect_id"],
                "agent_id": row["agent_id"],
                "reason": row["reason"],
                "details": json.loads(row["details_json"]),
                "correlation_id": row["correlation_id"],
            }
            for row in rows
        ]

    def record_count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM memory_records").fetchone()[0])
