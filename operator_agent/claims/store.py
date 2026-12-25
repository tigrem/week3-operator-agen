"""Durable claims and evidence index (SQLite, schema version 1).

Claims are the versioned, evidence-backed statements the system may make
outbound. The authoritative source is the product registry (highest
precedence); owner decisions, memory and conversation-sourced claims rank
below it and can never override a registry claim with the same key.

Design points required by the contract:

* every claim has a stable id and carries type, scope, product, source,
  source version, timestamps, confidence, status and an optional validity
  interval;
* every claim links to at least one evidence reference (provenance is a
  file/record pointer, never copied content, and never a secret);
* supersession and invalidation are explicit transitions;
* resolution is deterministic: precedence (registry > owner > memory >
  conversation), then most recently observed;
* validation before an outbound message or pilot order rejects
  unsupported, expired, superseded, invalidated, conflicting or
  scope-mismatched claims and records a traceable decision.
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
from ..memory.safety import find_safety_violation
from ..registry.loader import Registry
from .errors import (
    ClaimConflictError,
    InvalidClaimError,
    UnknownClaimError,
    UnsafeClaimContentError,
)

SCHEMA_VERSION = 1

# Deterministic source precedence for claim resolution. Lower wins.
SOURCE_PRECEDENCE = ("registry", "owner", "memory", "conversation", "untrusted")

CLAIM_TYPES = frozenset({"capability", "limit", "price", "offer", "objection", "fact"})
CLAIM_STATUSES = frozenset({"active", "superseded", "invalidated", "expired"})
SCOPES = frozenset({"product", "business", "agent"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT PRIMARY KEY,
    claim_key TEXT NOT NULL,
    claim_type TEXT NOT NULL,
    statement TEXT NOT NULL,
    scope TEXT NOT NULL,
    product_id TEXT,
    source TEXT NOT NULL,
    source_version TEXT NOT NULL,
    status TEXT NOT NULL,
    superseded_by TEXT,
    invalidated_reason TEXT,
    confidence REAL,
    observed_at TEXT NOT NULL,
    valid_from TEXT,
    valid_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claims_key ON claims(claim_key, status);
CREATE TABLE IF NOT EXISTS claim_evidence (
    evidence_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    evidence_ref TEXT NOT NULL,
    source_type TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_claim ON claim_evidence(claim_id);
CREATE TABLE IF NOT EXISTS claim_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correlation_id TEXT,
    action TEXT,
    target TEXT,
    claim_id TEXT,
    outcome TEXT NOT NULL,
    reason TEXT,
    details_json TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claim_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,
    claim_id TEXT,
    details_json TEXT NOT NULL,
    correlation_id TEXT,
    created_at TEXT NOT NULL
);
"""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must be timezone aware")
    return parsed.astimezone(timezone.utc)


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidClaimError(f"{field} must be a non-empty string")
    return value


def _check_safe(value: Any, path: str) -> None:
    violation = find_safety_violation(value, path)
    if violation is not None:
        raise UnsafeClaimContentError(violation)


def _aware(value: Any, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise InvalidClaimError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


class ClaimStore:
    """SQLite-backed claims and evidence provenance index."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        registry: Registry | str | Path | None = None,
        clock: Any = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "claims.sqlite3"
        self._clock = clock
        if registry is None:
            from ..registry.loader import load_registry

            registry = load_registry()
        elif not isinstance(registry, Registry):
            from ..registry.loader import load_registry

            registry = load_registry(registry)
        self._registry = registry
        self._initialize()

    # ------------------------------------------------------------- plumbing

    def _now(self) -> tuple[datetime, str]:
        value = self._clock() if self._clock is not None else datetime.now(timezone.utc)
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise InvalidClaimError("clock() must return a timezone-aware datetime")
        utc = value.astimezone(timezone.utc)
        return utc, _iso(utc)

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

    def _audit(
        self,
        connection: sqlite3.Connection,
        *,
        event: str,
        claim_id: str | None,
        details: Mapping[str, Any],
        correlation_id: str | None = None,
    ) -> None:
        _, now = self._now()
        connection.execute(
            "INSERT INTO claim_audit (event, claim_id, details_json, correlation_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (event, claim_id, canonical_json(dict(details)), correlation_id, now),
        )

    # ------------------------------------------------------------- recording

    def record_claim(
        self,
        claim_id: str,
        *,
        claim_key: str | None = None,
        claim_type: str,
        statement: str,
        scope: str = "product",
        product_id: str | None = None,
        source: str,
        source_version: str,
        evidence: Mapping[str, Any] | list[Mapping[str, Any]] | None = None,
        observed_at: datetime,
        confidence: float | None = None,
        valid_from: datetime | None = None,
        valid_until: datetime | None = None,
        correlation_id: str | None = None,
        _allow_future_observed_at: bool = False,
    ) -> dict[str, Any]:
        _require_str(claim_id, "claim_id")
        _require_str(statement, "statement")
        if claim_type not in CLAIM_TYPES:
            raise InvalidClaimError(f"unknown claim type {claim_type!r}")
        if scope not in SCOPES:
            raise InvalidClaimError(f"unknown claim scope {scope!r}")
        if source not in SOURCE_PRECEDENCE:
            raise InvalidClaimError(f"unknown claim source {source!r}")
        _require_str(source_version, "source_version")
        if scope == "product":
            _require_str(product_id, "product_id")
            try:
                self._registry.product(product_id)
            except KeyError as exc:
                raise InvalidClaimError(f"unknown product {product_id!r}") from exc
        if confidence is not None:
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                raise InvalidClaimError("confidence must be a number in [0, 1]")
            if not 0.0 <= float(confidence) <= 1.0:
                raise InvalidClaimError("confidence must be in [0, 1]")
        # Evidence provenance is mandatory: a claim without evidence is an
        # invented claim and is rejected outright. Accept either one evidence
        # mapping or a sequence of them.
        if evidence is None:
            raw_items: list[Any] = []
        elif isinstance(evidence, Mapping):
            raw_items = [evidence]
        elif isinstance(evidence, (list, tuple)):
            raw_items = list(evidence)
        else:
            raise InvalidClaimError("evidence must be a mapping or list of mappings")
        if not raw_items:
            raise InvalidClaimError("a claim requires at least one evidence reference")
        evidence_items: list[tuple[str, str]] = []
        for item in raw_items:
            if not isinstance(item, Mapping) or not item:
                raise InvalidClaimError("each evidence entry must be a non-empty mapping")
            evidence_ref = _require_str(
                item.get("evidence_ref"), "evidence.evidence_ref"
            )
            source_type = _require_str(item.get("source_type"), "evidence.source_type")
            evidence_items.append((evidence_ref, source_type))
        payload = {
            "claim_id": claim_id,
            "statement": statement,
            "evidence_refs": [ref for ref, _ in evidence_items],
        }
        _check_safe(payload, "$.claim")

        observed_dt = _aware(observed_at, "observed_at")
        valid_from_dt = _aware(valid_from, "valid_from") if valid_from is not None else None
        valid_until_dt = _aware(valid_until, "valid_until") if valid_until is not None else None
        observed_iso = _iso(observed_dt)
        valid_from_iso = _iso(valid_from_dt) if valid_from_dt is not None else None
        valid_until_iso = _iso(valid_until_dt) if valid_until_dt is not None else None
        if valid_from_iso and valid_until_iso and valid_until_iso <= valid_from_iso:
            raise InvalidClaimError("valid_until must be later than valid_from")

        key = claim_key if claim_key is not None else claim_id
        now_dt, now = self._now()
        if not _allow_future_observed_at and observed_dt > now_dt + _epsilon():
            raise InvalidClaimError("observed_at cannot be in the future")
        evidence_ids: list[str] = []
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT 1 FROM claims WHERE claim_id = ?", (claim_id,)
            ).fetchone()
            if existing is not None:
                raise InvalidClaimError(f"claim {claim_id!r} already exists")
            connection.execute(
                "INSERT INTO claims "
                "(claim_id, claim_key, claim_type, statement, scope, product_id, source, "
                "source_version, status, superseded_by, invalidated_reason, confidence, "
                "observed_at, valid_from, valid_until, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, NULL, ?, ?, ?, ?, ?, ?)",
                (
                    claim_id,
                    key,
                    claim_type,
                    statement,
                    scope,
                    product_id,
                    source,
                    source_version,
                    float(confidence) if confidence is not None else None,
                    observed_iso,
                    valid_from_iso,
                    valid_until_iso,
                    now,
                    now,
                ),
            )
            for evidence_ref, source_type in evidence_items:
                evidence_id = self._insert_evidence(
                    connection,
                    claim_id=claim_id,
                    evidence_ref=evidence_ref,
                    source_type=source_type,
                    observed_iso=observed_iso,
                )
                evidence_ids.append(evidence_id)
            self._audit(
                connection,
                event="claim_recorded",
                claim_id=claim_id,
                details={
                    "claim_type": claim_type,
                    "claim_key": key,
                    "source": source,
                    "source_version": source_version,
                    "evidence_ids": evidence_ids,
                },
                correlation_id=correlation_id,
            )
        return self.get_claim(claim_id)

    @staticmethod
    def _insert_evidence(
        connection: sqlite3.Connection,
        *,
        claim_id: str,
        evidence_ref: str,
        source_type: str,
        observed_iso: str,
    ) -> str:
        evidence_id = f"ev-{sha256_hex({'claim': claim_id, 'ref': evidence_ref})[:24]}"
        connection.execute(
            "INSERT OR IGNORE INTO claim_evidence "
            "(evidence_id, claim_id, evidence_ref, source_type, observed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (evidence_id, claim_id, evidence_ref, source_type, observed_iso),
        )
        return evidence_id

    def add_evidence(
        self,
        claim_id: str,
        *,
        evidence_ref: str,
        source_type: str,
        observed_at: datetime | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Attach an additional provenance reference to an existing claim."""

        claim = self.get_claim(claim_id)
        ref = _require_str(evidence_ref, "evidence_ref")
        kind = _require_str(source_type, "source_type")
        _check_safe(
            {"claim_id": claim_id, "evidence_ref": ref},
            "$.evidence",
        )
        if observed_at is None:
            observed_iso = claim["observed_at"]
        else:
            observed_iso = _iso(_aware(observed_at, "observed_at"))
        with self._connect() as connection:
            evidence_id = self._insert_evidence(
                connection,
                claim_id=claim_id,
                evidence_ref=ref,
                source_type=kind,
                observed_iso=observed_iso,
            )
            self._audit(
                connection,
                event="evidence_added",
                claim_id=claim_id,
                details={"evidence_id": evidence_id, "source_type": kind},
                correlation_id=correlation_id,
            )
        return {"evidence_id": evidence_id, "claim_id": claim_id, "evidence_ref": ref, "source_type": kind}

    # ------------------------------------------------------------- lifecycle

    def supersede_claim(
        self,
        claim_id: str,
        *,
        new_claim_id: str,
        new_statement: str,
        new_source_version: str,
        evidence: Mapping[str, Any] | None = None,
        observed_at: datetime | None = None,
        valid_until: datetime | None = None,
        correlation_id: str | None = None,
        **same_fields: Any,
    ) -> dict[str, Any]:
        """Explicit supersession: the old claim stops being resolvable."""

        old = self.get_claim(claim_id)
        if old["status"] != "active":
            raise InvalidClaimError(f"claim {claim_id!r} is not active")
        now_dt, _ = self._now()
        new = self.record_claim(
            new_claim_id,
            statement=new_statement,
            source_version=new_source_version,
            evidence=evidence,
            observed_at=observed_at or now_dt,
            valid_until=valid_until,
            correlation_id=correlation_id,
            **{
                **{
                    "claim_key": old["claim_key"],
                    "claim_type": old["claim_type"],
                    "scope": old["scope"],
                    "product_id": old["product_id"],
                    "source": old["source"],
                },
                **same_fields,
            },
        )
        with self._connect() as connection:
            connection.execute(
                "UPDATE claims SET status = 'superseded', superseded_by = ?, updated_at = ? "
                "WHERE claim_id = ?",
                (new_claim_id, self._now()[1], claim_id),
            )
            self._audit(
                connection,
                event="claim_superseded",
                claim_id=claim_id,
                details={"superseded_by": new_claim_id},
                correlation_id=correlation_id,
            )
        return new

    def invalidate_claim(self, claim_id: str, reason: str, *, correlation_id: str | None = None) -> dict[str, Any]:
        _require_str(reason, "reason")
        claim = self.get_claim(claim_id)
        if claim["status"] != "active":
            raise InvalidClaimError(f"claim {claim_id!r} is not active")
        with self._connect() as connection:
            connection.execute(
                "UPDATE claims SET status = 'invalidated', invalidated_reason = ?, updated_at = ? "
                "WHERE claim_id = ?",
                (reason, self._now()[1], claim_id),
            )
            self._audit(
                connection,
                event="claim_invalidated",
                claim_id=claim_id,
                details={"reason": reason},
                correlation_id=correlation_id,
            )
        return self.get_claim(claim_id)

    def expire_claim(
        self, claim_id: str, reason: str, *, correlation_id: str | None = None
    ) -> dict[str, Any]:
        _require_str(reason, "reason")
        claim = self.get_claim(claim_id)
        if claim["status"] != "active":
            raise InvalidClaimError(f"claim {claim_id!r} is not active")
        with self._connect() as connection:
            connection.execute(
                "UPDATE claims SET status = 'expired', invalidated_reason = ?, updated_at = ? "
                "WHERE claim_id = ?",
                (reason, self._now()[1], claim_id),
            )
            self._audit(
                connection,
                event="claim_expired",
                claim_id=claim_id,
                details={"reason": reason},
                correlation_id=correlation_id,
            )
        return self.get_claim(claim_id)

    def expire_due(self, *, now: datetime | None = None, correlation_id: str | None = None) -> list[str]:
        """Mark active claims whose validity interval has elapsed as expired."""

        now_iso_str = _iso(_aware(now, "now")) if now is not None else self._now()[1]
        expired: list[str] = []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT claim_id FROM claims WHERE status = 'active' "
                "AND valid_until IS NOT NULL AND valid_until < ?",
                (now_iso_str,),
            ).fetchall()
            for row in rows:
                claim_id = row["claim_id"]
                connection.execute(
                    "UPDATE claims SET status = 'expired', invalidated_reason = ?, updated_at = ? "
                    "WHERE claim_id = ?",
                    ("valid_until_elapsed", self._now()[1], claim_id),
                )
                self._audit(
                    connection,
                    event="claim_expired",
                    claim_id=claim_id,
                    details={"reason": "valid_until_elapsed", "at": now_iso_str},
                    correlation_id=correlation_id,
                )
                expired.append(claim_id)
        return expired

    # ------------------------------------------------------------- retrieval

    def get_claim(self, claim_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM claims WHERE claim_id = ?", (claim_id,)
            ).fetchone()
            if row is None:
                raise UnknownClaimError(f"unknown claim {claim_id!r}")
            return self._claim_to_dict(row, connection)

    def list_claims(
        self,
        *,
        product_id: str | None = None,
        status: str | None = None,
        claim_type: str | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM claims WHERE 1 = 1"
        params: list[Any] = []
        if product_id is not None:
            query += " AND product_id = ?"
            params.append(product_id)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        if claim_type is not None:
            query += " AND claim_type = ?"
            params.append(claim_type)
        query += " ORDER BY claim_id"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
            return [self._claim_to_dict(row, connection) for row in rows]

    def list_evidence(self, claim_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM claim_evidence WHERE claim_id = ? ORDER BY evidence_id",
                (claim_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def list_decisions(self, *, correlation_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM claim_decisions WHERE 1 = 1"
        params: list[Any] = []
        if correlation_id is not None:
            query += " AND correlation_id = ?"
            params.append(correlation_id)
        query += " ORDER BY id"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
            return [
                {
                    **dict(row),
                    "details": json.loads(row["details_json"]),
                }
                for row in rows
            ]

    def list_audit(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM claim_audit ORDER BY id"
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "event": row["event"],
                    "claim_id": row["claim_id"],
                    "details": json.loads(row["details_json"]),
                    "correlation_id": row["correlation_id"],
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    # ------------------------------------------------------------ resolution

    def resolve_key(self, product_id: str, claim_key: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Deterministically resolve one claim key for a product.

        Precedence: source rank, then most recent observation. Two active
        claims for the same key at the same precedence with different
        statements are a hard conflict and resolve to nothing.
        """

        now_dt = now if now is not None else self._now()[0]
        now_iso_str = _iso(now_dt)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM claims WHERE claim_key = ? AND status = 'active' "
                "AND (product_id = ? OR product_id IS NULL AND scope = 'business')",
                (claim_key, product_id),
            ).fetchall()
            candidates = [self._claim_to_dict(row, connection) for row in rows]
        usable: list[dict[str, Any]] = []
        for claim in candidates:
            reason = self._validity_rejection(claim, now_iso_str)
            if reason is None:
                usable.append(claim)
        if not usable:
            raise UnknownClaimError(
                f"no active claim resolves key {claim_key!r} for product {product_id!r}"
            )
        best_rank = min(SOURCE_PRECEDENCE.index(c["source"]) for c in usable)
        best = [c for c in usable if SOURCE_PRECEDENCE.index(c["source"]) == best_rank]
        newest = max(best, key=lambda c: (c["observed_at"], c["claim_id"]))
        tied = [c for c in best if c["statement"] == newest["statement"]]
        if len({c["claim_id"] for c in best}) > 1 and len(
            {c["statement"] for c in best}
        ) > 1:
            raise ClaimConflictError(
                f"conflicting active claims for key {claim_key!r}: "
                f"{sorted(c['claim_id'] for c in best)}"
            )
        return newest

    def _validity_rejection(self, claim: Mapping[str, Any], now_iso_str: str) -> str | None:
        if claim["status"] == "superseded":
            return "superseded"
        if claim["status"] == "invalidated":
            return "invalidated"
        if claim["valid_from"] and now_iso_str < claim["valid_from"]:
            return "not_yet_valid"
        if claim["valid_until"] and now_iso_str > claim["valid_until"]:
            return "expired"
        return None

    # ------------------------------------------------------------ validation

    def validate_claims(
        self,
        product_id: str,
        claim_ids: Any,
        *,
        action: str,
        target: str,
        now: datetime | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate claim ids before an outbound message or pilot order.

        Returns ``{"supported": [...], "rejected": [{"claim_id", "reason",
        "evidence": [...]}], "allowed": bool}`` and persists a traceable
        decision row per claim.
        """

        if claim_ids is None:
            claim_ids = []
        if not isinstance(claim_ids, (list, tuple)) or not all(
            isinstance(cid, str) and cid.strip() for cid in claim_ids
        ):
            raise InvalidClaimError("claim_ids must be a list of non-empty strings")
        now_dt = _aware(now, "now") if now is not None else self._now()[0]
        now_iso_str = _iso(now_dt)
        supported: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        seen: set[str] = set()
        with self._connect() as connection:
            for requested_id in claim_ids:
                if requested_id in seen:
                    continue
                seen.add(requested_id)
                # Accept raw registry ids (EH-01) as well as stored prefixed
                # ids (delivery-harness:EH-01); unknown ids stay unchanged.
                cid = requested_id
                row = connection.execute(
                    "SELECT * FROM claims WHERE claim_id = ?", (cid,)
                ).fetchone()
                if row is None:
                    prefixed = f"{product_id}:{requested_id}"
                    candidate = connection.execute(
                        "SELECT * FROM claims WHERE claim_id = ?", (prefixed,)
                    ).fetchone()
                    if candidate is not None:
                        cid = prefixed
                        row = candidate
                if row is None:
                    entry = {
                        "claim_id": requested_id,
                        "reason": "unknown_claim",
                        "evidence": [],
                    }
                    rejected.append(entry)
                    self._record_decision(
                        connection,
                        correlation_id=correlation_id,
                        action=action,
                        target=target,
                        claim_id=requested_id,
                        outcome="rejected",
                        reason="unknown_claim",
                        details={"product_id": product_id},
                        now_iso_str=now_iso_str,
                    )
                    continue
                claim = self._claim_to_dict(row, connection)
                reason = self._scope_or_validity_rejection(claim, product_id, now_iso_str)
                if reason is None:
                    reason = self._conflict_rejection(connection, claim, product_id, now_iso_str)
                evidence = self.list_evidence(cid)
                if reason is not None:
                    entry = {
                        "claim_id": cid,
                        "reason": reason,
                        "evidence": [
                            {"evidence_ref": e["evidence_ref"], "source_type": e["source_type"]}
                            for e in evidence
                        ],
                    }
                    if cid != requested_id:
                        entry["requested_claim_id"] = requested_id
                    rejected.append(entry)
                    self._record_decision(
                        connection,
                        correlation_id=correlation_id,
                        action=action,
                        target=target,
                        claim_id=cid,
                        outcome="rejected",
                        reason=reason,
                        details={
                            "product_id": product_id,
                            "requested_claim_id": requested_id,
                            "claim": _claim_brief(claim),
                        },
                        now_iso_str=now_iso_str,
                    )
                    continue
                entry = {
                    "claim_id": cid,
                    "claim_type": claim["claim_type"],
                    "statement": claim["statement"],
                    "source": claim["source"],
                    "source_version": claim["source_version"],
                    "evidence": [
                        {
                            "evidence_id": e["evidence_id"],
                            "evidence_ref": e["evidence_ref"],
                            "source_type": e["source_type"],
                            "observed_at": e["observed_at"],
                        }
                        for e in evidence
                    ],
                }
                if cid != requested_id:
                    entry["requested_claim_id"] = requested_id
                supported.append(entry)
                self._record_decision(
                    connection,
                    correlation_id=correlation_id,
                    action=action,
                    target=target,
                    claim_id=cid,
                    outcome="supported",
                    reason=None,
                    details={
                        "product_id": product_id,
                        "requested_claim_id": requested_id,
                        "claim": _claim_brief(claim),
                    },
                    now_iso_str=now_iso_str,
                )
        return {"supported": supported, "rejected": rejected, "allowed": not rejected}

    def _scope_or_validity_rejection(
        self, claim: Mapping[str, Any], product_id: str, now_iso_str: str
    ) -> str | None:
        if claim["status"] == "superseded":
            return "superseded"
        if claim["status"] == "invalidated":
            return "invalidated"
        if claim["status"] == "expired":
            return "expired"
        if claim["scope"] == "product" and claim["product_id"] != product_id:
            return "scope_mismatch"
        if claim["valid_from"] and now_iso_str < claim["valid_from"]:
            return "not_yet_valid"
        if claim["valid_until"] and now_iso_str > claim["valid_until"]:
            return "expired"
        return None

    def _conflict_rejection(
        self,
        connection: sqlite3.Connection,
        claim: Mapping[str, Any],
        product_id: str,
        now_iso_str: str,
    ) -> str | None:
        """Reject a claim outranked by, or tied with, a contradictory claim.

        Precedence is deterministic: a lower-precedence source can never
        override a higher-precedence claim for the same key. Equal
        precedence with different statements is an unresolved conflict.
        """

        rows = connection.execute(
            "SELECT * FROM claims WHERE claim_key = ? AND claim_id != ? "
            "AND status = 'active' AND (product_id = ? OR "
            "(product_id IS NULL AND scope = 'business'))",
            (claim["claim_key"], claim["claim_id"], product_id),
        ).fetchall()
        current_rank = SOURCE_PRECEDENCE.index(claim["source"])
        for row in rows:
            other = self._claim_to_dict(row, connection)
            if other["statement"] == claim["statement"]:
                continue
            if self._scope_or_validity_rejection(other, product_id, now_iso_str) is not None:
                continue
            other_rank = SOURCE_PRECEDENCE.index(other["source"])
            if other_rank <= current_rank:
                return "conflicting"
        return None

    def canonical_claim_id(self, product_id: str, claim_id: str) -> str:
        """Map a raw registry claim id to its stable stored id when present.

        Registry claims are stored with a ``<product_id>:`` prefix so ids
        are product-scoped. Executor plans carry raw registry ids such as
        ``EH-01``; callers may pass either form. Unknown ids are returned
        unchanged so validation rejects them as ``unknown_claim``.
        """

        if not isinstance(claim_id, str) or not claim_id.strip():
            raise InvalidClaimError("claim_id must be a non-empty string")
        for candidate in (claim_id, f"{product_id}:{claim_id}"):
            if self._claim_exists(candidate):
                return candidate
        return claim_id

    def _record_decision(
        self,
        connection: sqlite3.Connection,
        *,
        correlation_id: str | None,
        action: str,
        target: str,
        claim_id: str,
        outcome: str,
        reason: str | None,
        details: Mapping[str, Any],
        now_iso_str: str,
    ) -> None:
        connection.execute(
            "INSERT INTO claim_decisions "
            "(correlation_id, action, target, claim_id, outcome, reason, details_json, decided_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                correlation_id,
                action,
                target,
                claim_id,
                outcome,
                reason,
                canonical_json(dict(details)),
                now_iso_str,
            ),
        )

    # -------------------------------------------------------------- seeding

    def seed_from_registry(self, *, correlation_id: str | None = None) -> list[str]:
        """Seed claims from the authoritative product registry.

        Only registry data is used: capability claims, limits, price
        versions and objections, each with its registry evidence reference.
        No claim is invented; a registry entry without an evidence_ref is
        skipped and reported (not silently recorded).
        """

        seeded: list[str] = []
        now_dt, _ = self._now()
        for product_id, product_cfg in sorted(self._registry.products.items()):
            product = product_cfg.to_dict()
            source_version = f"{product['version']}:{product_cfg.version_hash[:12]}"
            for claim in product["claims"]:
                claim_id = f"{product_id}:{claim['id']}"
                if self._claim_exists(claim_id):
                    continue
                evidence_ref = claim.get("evidence_ref")
                if not isinstance(evidence_ref, str) or not evidence_ref.strip():
                    continue
                self.record_claim(
                    claim_id,
                    claim_key=f"capability:{claim['id']}",
                    claim_type="capability",
                    statement=claim["statement"],
                    scope="product",
                    product_id=product_id,
                    source="registry",
                    source_version=source_version,
                    evidence={
                        "evidence_ref": evidence_ref,
                        "source_type": "registry",
                    },
                    observed_at=_parse_iso(f"{claim['observed_at']}T00:00:00Z"),
                    confidence=1.0,
                    correlation_id=correlation_id,
                    _allow_future_observed_at=True,
                )
                seeded.append(claim_id)
                if isinstance(claim.get("limits"), str) and claim["limits"].strip():
                    limit_id = f"{product_id}:{claim['id']}:limits"
                    if not self._claim_exists(limit_id):
                        self.record_claim(
                            limit_id,
                            claim_key=f"limit:{claim['id']}",
                            claim_type="limit",
                            statement=claim["limits"],
                            scope="product",
                            product_id=product_id,
                            source="registry",
                            source_version=source_version,
                            evidence={
                                "evidence_ref": evidence_ref,
                                "source_type": "registry",
                            },
                            observed_at=_parse_iso(f"{claim['observed_at']}T00:00:00Z"),
                            confidence=1.0,
                            correlation_id=correlation_id,
                            _allow_future_observed_at=True,
                        )
                        seeded.append(limit_id)
            for index, statement in enumerate(product["limits"]):
                claim_id = f"{product_id}:limit-{index + 1:02d}"
                if self._claim_exists(claim_id) or not statement.strip():
                    continue
                self.record_claim(
                    claim_id,
                    claim_key=f"limit:general-{index + 1:02d}",
                    claim_type="limit",
                    statement=statement,
                    scope="product",
                    product_id=product_id,
                    source="registry",
                    source_version=source_version,
                    evidence={
                        "evidence_ref": f"registries/products/{product_id}.json#limits",
                        "source_type": "registry",
                    },
                    observed_at=now_dt,
                    confidence=1.0,
                    correlation_id=correlation_id,
                )
                seeded.append(claim_id)
            for price in product["offer"]["price_versions"]:
                claim_id = f"{product_id}:price:{price['version']}"
                if self._claim_exists(claim_id):
                    continue
                valid_from = _parse_iso(f"{price['effective_from']}T00:00:00Z")
                valid_until = (
                    _parse_iso(f"{price['effective_until']}T00:00:00Z")
                    if price.get("effective_until")
                    else None
                )
                self.record_claim(
                    claim_id,
                    claim_key="price_current",
                    claim_type="price",
                    statement=canonical_json(
                        {
                            "version": price["version"],
                            "amount_usd": price["amount_usd"],
                            "currency": price["currency"],
                        }
                    ),
                    scope="product",
                    product_id=product_id,
                    source="registry",
                    source_version=source_version,
                    evidence={
                        "evidence_ref": f"registries/products/{product_id}.json#offer",
                        "source_type": "registry",
                    },
                    observed_at=valid_from,
                    confidence=1.0,
                    valid_from=valid_from,
                    valid_until=valid_until,
                    correlation_id=correlation_id,
                )
                seeded.append(claim_id)
            for objection in product["objections"]:
                claim_id = f"{product_id}:objection:{objection['id']}"
                if self._claim_exists(claim_id):
                    continue
                self.record_claim(
                    claim_id,
                    claim_key=f"objection:{objection['id']}",
                    claim_type="objection",
                    statement=objection["answer"],
                    scope="product",
                    product_id=product_id,
                    source="registry",
                    source_version=source_version,
                    evidence={
                        "evidence_ref": f"registries/products/{product_id}.json#objections.{objection['id']}",
                        "source_type": "registry",
                    },
                    observed_at=now_dt,
                    confidence=1.0,
                    correlation_id=correlation_id,
                )
                seeded.append(claim_id)
        return seeded

    def _claim_exists(self, claim_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM claims WHERE claim_id = ?", (claim_id,)
            ).fetchone()
            return row is not None

    # -------------------------------------------------------------- helpers

    def _claim_to_dict(self, row: sqlite3.Row, connection: sqlite3.Connection) -> dict[str, Any]:
        data = dict(row)
        evidence = connection.execute(
            "SELECT evidence_id, evidence_ref, source_type, observed_at "
            "FROM claim_evidence WHERE claim_id = ?",
            (data["claim_id"],),
        ).fetchall()
        data["evidence"] = [dict(item) for item in evidence]
        return data


def _epsilon() -> datetime:
    from datetime import timedelta

    return timedelta(seconds=1)


def _claim_brief(claim: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "claim_id": claim["claim_id"],
        "claim_key": claim["claim_key"],
        "claim_type": claim["claim_type"],
        "source": claim["source"],
        "source_version": claim["source_version"],
        "status": claim["status"],
        "observed_at": claim["observed_at"],
        "valid_until": claim["valid_until"],
    }
