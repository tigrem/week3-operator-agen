"""Durable scoped memory tests for Step 4."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from operator_agent.memory import (
    DuplicateRecordError,
    InvalidMemoryTransition,
    MemoryScopeError,
    MemoryStore,
    MemoryValidationError,
    RecordUnavailableError,
    UnsafeMemoryContentError,
)
from operator_agent.registry import DEFAULT_REGISTRY_DIR, load_registry
from tests.support import FixedClock

OWNER_ID = "owner-avery"
T0 = datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone.utc)
PRODUCT = "delivery-harness"


class MemoryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="trp2-memory-")
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        self.registry = load_registry()
        self.clock = FixedClock(T0)
        self.store = MemoryStore(
            self.state_dir, registry=self.registry, clock=self.clock
        )

    def reopen(self) -> MemoryStore:
        return MemoryStore(self.state_dir, registry=self.registry, clock=self.clock)

    def record(
        self,
        record_id: str | None = "mem-1",
        *,
        category: str = "prospect",
        kind: str = "fact",
        owner_id: str = OWNER_ID,
        product_id: str | None = PRODUCT,
        prospect_id: str | None = "person-elena",
        agent_id: str = "research",
        content: dict | None = None,
        source_type: str = "inbound_email",
        source_ref: str = "mail:msg-1",
        observed_at: datetime | None = None,
        **kwargs,
    ) -> dict:
        return self.store.record(
            record_id,
            category=category,
            kind=kind,
            owner_id=owner_id,
            product_id=product_id,
            prospect_id=prospect_id,
            agent_id=agent_id,
            content=content or {"summary": "Has a written refund policy"},
            source_type=source_type,
            source_ref=source_ref,
            observed_at=observed_at or self.clock(),
            **kwargs,
        )


class MemoryPersistenceTests(MemoryTestCase):
    def test_record_metadata_and_retrieval_survive_reopen(self):
        valid_until = T0 + timedelta(days=30)
        record = self.record(
            "mem-fact-1",
            content={
                "summary": "Prefers a short written summary",
                "email": "elena@copperleaf.example",
            },
            confidence=0.9,
            evidence_status="observed",
            valid_from=T0,
            valid_until=valid_until,
            retention_class="standard",
            retain_until=T0 + timedelta(days=90),
            correlation_id="corr-1",
        )
        self.assertEqual(record["record_id"], "mem-fact-1")
        self.assertEqual(record["category"], "prospect")
        self.assertEqual(record["owner_id"], OWNER_ID)
        self.assertEqual(record["product_id"], PRODUCT)
        self.assertEqual(record["prospect_id"], "person-elena")
        self.assertEqual(record["agent_id"], "research")
        self.assertEqual(record["source_type"], "inbound_email")
        self.assertEqual(record["source_ref"], "mail:msg-1")
        self.assertTrue(record["untrusted"])
        self.assertEqual(record["evidence_status"], "observed")
        self.assertAlmostEqual(record["confidence"], 0.9)
        self.assertEqual(record["valid_until"], "2027-01-06T09:00:00Z")
        self.assertEqual(record["retain_until"], "2027-03-07T09:00:00Z")
        self.assertEqual(record["correlation_id"], "corr-1")
        self.assertEqual(record["status"], "active")
        self.assertEqual(record["supersedes"], None)
        self.assertEqual(record["superseded_by"], None)
        self.assertTrue(record["content_hash"])
        self.assertIsNotNone(record["created_audit_id"])

        self.assertTrue((self.state_dir / "memory.sqlite3").is_file())
        reopened = self.reopen()
        got = reopened.get(
            "mem-fact-1",
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            prospect_id="person-elena",
        )
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got["content"], record["content"])
        self.assertEqual(got["source_ref"], "mail:msg-1")
        self.assertEqual(got["retention_class"], "standard")

        audit = reopened.audit_records()
        self.assertEqual(audit[0]["event"], "memory_recorded")
        self.assertEqual(audit[0]["record_id"], "mem-fact-1")
        self.assertEqual(audit[0]["details"]["content_hash"], record["content_hash"])
        self.assertEqual(audit[0]["correlation_id"], "corr-1")
        serialized_audit = json.dumps(audit)
        self.assertNotIn("short written summary", serialized_audit)
        self.assertNotIn("elena@copperleaf.example", serialized_audit)

    def test_generated_record_id_is_deterministic_and_duplicates_rejected(self):
        first = self.record(None, content={"summary": "Deterministic id"})
        self.assertTrue(first["record_id"].startswith("mem-"))
        with self.assertRaises(DuplicateRecordError):
            self.record(None, content={"summary": "Deterministic id"})
        with self.assertRaises(DuplicateRecordError):
            self.record(first["record_id"], content={"summary": "Other"})
        self.assertEqual(self.store.record_count(), 1)

    def test_invalid_metadata_is_rejected_fail_closed(self):
        with self.assertRaises(MemoryValidationError):
            self.record(observed_at=T0 + timedelta(days=1))
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", confidence=1.5)
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", category="unknown")
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", kind="pricing_decision")
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", source_ref="   ")
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", content={"bad": object()})
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", source_type="derived", derived_from=())
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", valid_from=T0, valid_until=T0)
        self.assertEqual(self.store.record_count(), 0)

    def test_prospect_memory_requires_product_and_prospect(self):
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", product_id=None)
        with self.assertRaises(MemoryValidationError):
            self.record("mem-bad", prospect_id=None)
        with self.assertRaises(MemoryValidationError):
            self.record(
                "mem-bad",
                category="system_work",
                kind="incident",
                prospect_id=None,
                product_id=None,
                agent_id="lead",
            )


class MemoryScopeTests(MemoryTestCase):
    def test_agent_category_write_permission_enforced(self):
        with self.assertRaises(MemoryScopeError) as caught:
            self.record(
                "mem-bad",
                category="system_work",
                kind="incident",
                prospect_id=None,
                agent_id="research",
            )
        self.assertEqual(caught.exception.reason, "category_write_forbidden")
        with self.assertRaises(MemoryScopeError):
            self.record(
                "mem-bad", category="prospect", kind="fact", agent_id="lead"
            )
        # Owner authors business memory; agents cannot write business memory.
        business = self.record(
            "mem-biz-1",
            category="business",
            kind="pricing_decision",
            prospect_id=None,
            agent_id=OWNER_ID,
            content={"summary": "Keep pilot price at registry value"},
            source_type="owner_decision",
            source_ref="owner:decision-1",
        )
        self.assertEqual(business["agent_id"], OWNER_ID)
        with self.assertRaises(MemoryScopeError):
            self.record(
                "mem-bad",
                category="business",
                kind="pricing_decision",
                prospect_id=None,
                agent_id="lead",
                content={"summary": "Try to change price"},
            )

    def test_agent_category_read_permission_enforced(self):
        self.record("mem-prospect-1")
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.query(
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="lead",
                categories=["prospect"],
                prospect_id="person-elena",
            )
        self.assertEqual(caught.exception.reason, "category_read_forbidden")
        with self.assertRaises(MemoryScopeError):
            self.store.retrieve(
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
                categories=["system_work"],
            )
        with self.assertRaises(MemoryScopeError):
            self.store.get(
                "mem-prospect-1",
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="lead",
                prospect_id="person-elena",
            )

    def test_cross_product_and_owner_requests_are_denied(self):
        self.record(
            "mem-prospect-1",
            content={"summary": "Delivery harness prospect fact"},
        )
        self.record(
            "mem-work-1",
            category="system_work",
            kind="incident",
            prospect_id=None,
            agent_id="lead",
            content={"summary": "Delivery harness system work"},
        )
        # Same owner, different product: product-scoped records are invisible.
        other_product_records = self.store.retrieve(
            owner_id=OWNER_ID,
            product_id="policy-fit-check",
            agent_id="research",
            categories=["prospect"],
            prospect_id="person-elena",
        )
        self.assertEqual(other_product_records, [])
        other_work = self.store.retrieve(
            owner_id=OWNER_ID,
            product_id="policy-fit-check",
            agent_id="lead",
            categories=["system_work"],
        )
        self.assertEqual(other_work, [])
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.get(
                "mem-work-1",
                owner_id=OWNER_ID,
                product_id="policy-fit-check",
                agent_id="lead",
            )
        self.assertEqual(caught.exception.reason, "cross_product_request_denied")

        # Unknown owner fails closed.
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.query(
                owner_id="owner-missing",
                product_id=PRODUCT,
                agent_id="research",
                categories=["prospect"],
                prospect_id="person-elena",
            )
        self.assertEqual(caught.exception.reason, "unknown_owner")

        # Second owner + product in a copied registry: cross-owner denied.
        tmp = tempfile.TemporaryDirectory(prefix="trp2-memory-owner-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "registries"
        shutil.copytree(DEFAULT_REGISTRY_DIR, root)
        owner = json.loads((root / "owners" / "owner-avery.json").read_text("utf-8"))
        owner["id"] = "owner-second"
        for rule in owner["rules"]:
            rule["owner_id"] = "owner-second"
        (root / "owners" / "owner-second.json").write_text(
            json.dumps(owner), encoding="utf-8"
        )
        product = json.loads(
            (root / "products" / "policy-fit-check.json").read_text("utf-8")
        )
        product["id"] = "product-second"
        product["owner_id"] = "owner-second"
        (root / "products" / "product-second.json").write_text(
            json.dumps(product), encoding="utf-8"
        )
        second_registry = load_registry(root)
        second_store = MemoryStore(
            self.state_dir / "second", registry=second_registry, clock=self.clock
        )
        with self.assertRaises(MemoryScopeError) as caught:
            second_store.record(
                "mem-cross-owner",
                category="business",
                kind="owner_decision",
                owner_id="owner-avery",
                product_id="product-second",
                agent_id=OWNER_ID,
                content={"summary": "Cross-owner write"},
                source_type="owner_decision",
                source_ref="owner:none",
                observed_at=self.clock(),
            )
        self.assertEqual(caught.exception.reason, "cross_owner_request_denied")
        with self.assertRaises(MemoryScopeError) as caught:
            second_store.query(
                owner_id="owner-avery",
                product_id="product-second",
                agent_id="research",
                categories=["prospect"],
                prospect_id="person-elena",
            )
        self.assertEqual(caught.exception.reason, "cross_owner_request_denied")

    def test_prospect_specific_retrieval_never_returns_another_prospect(self):
        self.record(
            "mem-elena",
            prospect_id="person-elena",
            content={"summary": "Elena private note"},
        )
        self.record(
            "mem-dylan",
            prospect_id="person-dylan",
            content={"summary": "Dylan private note"},
        )
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.query(
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
                categories=["prospect"],
                prospect_id=None,
            )
        self.assertEqual(caught.exception.reason, "prospect_id_required")
        elena = self.store.retrieve(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            categories=["prospect"],
            prospect_id="person-elena",
        )
        self.assertEqual([item["record_id"] for item in elena], ["mem-elena"])
        self.assertNotIn("Dylan", json.dumps(elena))
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.get(
                "mem-dylan",
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
                prospect_id="person-elena",
            )
        self.assertEqual(caught.exception.reason, "cross_prospect_request_denied")
        summary = self.store.scope_exclusion_summary(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            prospect_id="person-elena",
            categories=["prospect"],
        )
        self.assertEqual(summary, {"other_prospects": 1})

    def test_agent_private_visibility_is_isolated(self):
        self.record(
            "mem-private-1",
            agent_id="research",
            visibility="agent",
            content={"summary": "Research working note"},
        )
        research_records = self.store.retrieve(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            categories=["prospect"],
            prospect_id="person-elena",
        )
        self.assertEqual([item["record_id"] for item in research_records], ["mem-private-1"])
        outreach_records = self.store.retrieve(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="outreach",
            categories=["prospect"],
            prospect_id="person-elena",
        )
        self.assertEqual(outreach_records, [])
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.get(
                "mem-private-1",
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="outreach",
                prospect_id="person-elena",
            )
        self.assertEqual(caught.exception.reason, "agent_private_record_denied")
        summary = self.store.scope_exclusion_summary(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="outreach",
            prospect_id="person-elena",
            categories=["prospect"],
        )
        self.assertEqual(summary, {"agent_private": 1})


class MemorySupersessionAndConflictTests(MemoryTestCase):
    def test_supersede_marks_old_record_and_preserves_history(self):
        old = self.record("mem-old", content={"summary": "Prefers phone calls"})
        self.clock.advance(60)
        new = self.store.supersede(
            "mem-old",
            {
                "new_record_id": "mem-new",
                "content": {"summary": "Prefers written summary"},
                "source_type": "inbound_email",
                "source_ref": "mail:msg-2",
                "observed_at": self.clock(),
                "confidence": 0.95,
                "evidence_status": "observed",
            },
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
        )
        self.assertEqual(new["supersedes"], "mem-old")
        self.assertEqual(new["status"], "active")
        old_after = self.store.get(
            "mem-old",
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            prospect_id="person-elena",
        )
        self.assertIsNotNone(old_after)
        assert old_after is not None
        self.assertEqual(old_after["status"], "superseded")
        self.assertEqual(old_after["superseded_by"], "mem-new")
        self.assertEqual(old["content"]["summary"], "Prefers phone calls")

        query = self.store.query(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            categories=["prospect"],
            prospect_id="person-elena",
        )
        self.assertEqual([item["record_id"] for item in query.records], ["mem-new"])
        self.assertEqual(
            query.excluded, ({"record_id": "mem-old", "reason": "superseded"},)
        )
        history = self.store.retrieve(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            categories=["prospect"],
            prospect_id="person-elena",
            include_history=True,
        )
        by_id = {item["record_id"]: item for item in history}
        self.assertEqual(by_id["mem-old"]["effective_status"], "superseded")
        self.assertEqual(by_id["mem-new"]["effective_status"], "active")
        events = [row["event"] for row in self.store.audit_records()]
        self.assertIn("memory_superseded", events)
        with self.assertRaises(InvalidMemoryTransition):
            self.store.supersede(
                "mem-old",
                {
                    "content": {"summary": "Cannot fork history"},
                    "source_type": "inbound_email",
                    "source_ref": "mail:msg-3",
                    "observed_at": self.clock(),
                },
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
            )
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.supersede(
                "mem-new",
                {
                    "content": {"summary": "Move to another prospect"},
                    "source_type": "inbound_email",
                    "source_ref": "mail:msg-4",
                    "observed_at": self.clock(),
                    "prospect_id": "person-dylan",
                },
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
            )
        self.assertEqual(caught.exception.reason, "supersede_scope_mismatch")
        with self.assertRaises(MemoryValidationError):
            self.store.supersede(
                "mem-new",
                {"content": {"summary": "Missing source"}},
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
            )

    def test_conflicting_active_facts_are_not_silently_overwritten(self):
        first = self.record(
            "mem-fact-a",
            content={"channel": "email"},
            fact_key="preference.channel",
            evidence_status="observed",
            confidence=0.9,
            source_ref="mail:1",
        )
        second = self.record(
            "mem-fact-b",
            content={"channel": "phone"},
            fact_key="preference.channel",
            evidence_status="reported",
            confidence=0.5,
            source_ref="mail:2",
        )
        records = self.store.retrieve(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            categories=["prospect"],
            prospect_id="person-elena",
        )
        ids = {item["record_id"] for item in records}
        self.assertEqual(ids, {"mem-fact-a", "mem-fact-b"})
        self.assertEqual(records[0]["status"], "active")
        self.assertEqual(records[1]["status"], "active")
        self.assertNotEqual(first["content_hash"], second["content_hash"])
        self.assertEqual(first["source_ref"], "mail:1")
        self.assertEqual(second["source_ref"], "mail:2")

    def test_derived_fact_preserves_provenance_and_blocks_missing_sources(self):
        source = self.record("mem-source", content={"summary": "Uses Copperleaf test world"})
        derived = self.store.record(
            "mem-derived",
            category="prospect",
            kind="fact",
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            prospect_id="person-elena",
            agent_id="research",
            content={
                "summary": "Fits delivery-harness test-mode criterion",
                "derived_from": ["mem-source"],
            },
            source_type="derived",
            source_ref="derivation:rules-1",
            observed_at=self.clock(),
            derived_from=["mem-source"],
            evidence_status="inferred",
            confidence=0.6,
        )
        self.assertEqual(derived["derived_from"], ["mem-source"])
        self.assertEqual(derived["content"]["derived_from"], ["mem-source"])
        self.assertTrue(derived["source_ref"].startswith("derivation:"))
        self.assertTrue(source["record_id"])
        with self.assertRaises(RecordUnavailableError) as caught:
            self.record(
                "mem-bad-derived",
                source_type="derived",
                derived_from=["mem-missing"],
                content={"summary": "Orphan derivation"},
            )
        self.assertEqual(caught.exception.reason, "derived_source_unavailable")


class MemoryForgetExpireRetentionTests(MemoryTestCase):
    def test_forget_suppresses_scrubs_cascades_and_does_not_claim_erasure(self):
        root = self.record("mem-root", content={"summary": "Sensitive prospect detail"})
        self.clock.advance(60)
        replacement = self.store.supersede(
            "mem-root",
            {
                "new_record_id": "mem-replacement",
                "content": {"summary": "Replacement still derived from old fact"},
                "source_type": "inbound_email",
                "source_ref": "mail:msg-2",
                "observed_at": self.clock(),
            },
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
        )
        derived = self.store.record(
            "mem-derived",
            category="prospect",
            kind="fact",
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            prospect_id="person-elena",
            agent_id="research",
            content={"summary": "Derived from root"},
            source_type="derived",
            source_ref="derivation:1",
            observed_at=self.clock(),
            derived_from=["mem-root"],
        )
        self.assertEqual(root["status"], "active")
        self.assertEqual(replacement["supersedes"], "mem-root")
        self.assertEqual(derived["derived_from"], ["mem-root"])

        result = self.store.forget(
            "mem-root", reason="prospect requested deletion", actor_id=OWNER_ID
        )
        self.assertTrue(result["logical_suppression"])
        self.assertTrue(result["content_scrubbed"])
        self.assertFalse(result["physical_erasure_verified"])
        self.assertFalse(result["already_forgotten"])
        self.assertIn("not physically erased", result["limitation"])
        self.assertEqual(
            set(result["forgotten_record_ids"]),
            {"mem-root", "mem-replacement", "mem-derived"},
        )
        self.assertEqual(
            set(result["cascaded_record_ids"]), {"mem-replacement", "mem-derived"}
        )

        reopened = self.reopen()
        self.assertEqual(
            reopened.retrieve(
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
                categories=["prospect"],
                prospect_id="person-elena",
            ),
            [],
        )
        for record_id in ("mem-root", "mem-replacement", "mem-derived"):
            self.assertIsNone(
                reopened.get(
                    record_id,
                    owner_id=OWNER_ID,
                    product_id=PRODUCT,
                    agent_id="research",
                    prospect_id="person-elena",
                )
            )
        connection = sqlite3.connect(str(self.state_dir / "memory.sqlite3"))
        try:
            rows = connection.execute(
                "SELECT record_id, status, content_json FROM memory_records ORDER BY record_id"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(len(rows), 3)
        for _record_id, status, content_json in rows:
            self.assertEqual(status, "forgotten")
            self.assertEqual(json.loads(content_json), {"forgotten": True})
            self.assertNotIn("Sensitive prospect detail", content_json)
        audit = reopened.audit_records()
        forgotten_events = [row for row in audit if row["event"] == "memory_forgotten"]
        self.assertEqual(len(forgotten_events), 3)
        for event in forgotten_events:
            self.assertTrue(event["details"]["logical_suppression"])
            self.assertFalse(event["details"]["physical_erasure_verified"])
            self.assertTrue(event["details"]["content_scrubbed"])
        serialized_audit = json.dumps(audit)
        self.assertNotIn("Sensitive prospect detail", serialized_audit)
        self.assertNotIn("Replacement still derived", serialized_audit)

        again = self.store.forget(
            "mem-root", reason="repeat request", actor_id=OWNER_ID
        )
        self.assertTrue(again["already_forgotten"])
        self.assertFalse(again["physical_erasure_verified"])
        with self.assertRaises(RecordUnavailableError) as caught:
            self.store.supersede(
                "mem-root",
                {
                    "content": {"summary": "Resurrect"},
                    "source_type": "inbound_email",
                    "source_ref": "mail:msg-3",
                    "observed_at": self.clock(),
                },
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
            )
        self.assertEqual(caught.exception.reason, "record_forgotten")
        self.assertEqual(reopened.record_count(), 3)

    def test_forget_requires_authorized_actor(self):
        self.record("mem-prospect-1", agent_id="research")
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.forget("mem-prospect-1", reason="nope", actor_id="lead")
        self.assertEqual(caught.exception.reason, "category_write_forbidden")
        with self.assertRaises(MemoryScopeError) as caught:
            self.store.forget("mem-prospect-1", reason="nope", actor_id="ghost")
        self.assertEqual(caught.exception.reason, "unknown_agent")
        result = self.store.forget(
            "mem-prospect-1", reason="valid owner request", actor_id=OWNER_ID
        )
        self.assertIn("mem-prospect-1", result["forgotten_record_ids"])

    def test_explicit_expiry_and_valid_until_expiry(self):
        self.record(
            "mem-expiring",
            content={"summary": "Temporary fact"},
            valid_until=T0 + timedelta(days=1),
        )
        self.record(
            "mem-explicit",
            content={"summary": "Explicitly expired"},
            source_ref="mail:msg-2",
        )
        self.clock.advance(2 * 86400)
        expired_due = self.store.expire_due(actor_id=OWNER_ID)
        self.assertEqual(expired_due, ["mem-expiring"])
        explicit = self.store.expire(
            "mem-explicit", reason="owner retracted", actor_id=OWNER_ID
        )
        self.assertEqual(explicit["status"], "expired")
        for record_id in ("mem-expiring", "mem-explicit"):
            self.assertIsNone(
                self.store.get(
                    record_id,
                    owner_id=OWNER_ID,
                    product_id=PRODUCT,
                    agent_id="research",
                    prospect_id="person-elena",
                    include_history=False,
                )
            )
            history = self.store.get(
                record_id,
                owner_id=OWNER_ID,
                product_id=PRODUCT,
                agent_id="research",
                prospect_id="person-elena",
            )
            assert history is not None
            self.assertEqual(history["status"], "expired")
        query = self.store.query(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            categories=["prospect"],
            prospect_id="person-elena",
        )
        self.assertEqual(query.records, ())
        self.assertEqual(
            {entry["reason"] for entry in query.excluded}, {"expired"}
        )
        events = [row for row in self.store.audit_records() if row["event"] == "memory_expired"]
        self.assertEqual(len(events), 2)
        with self.assertRaises(InvalidMemoryTransition):
            self.store.expire(
                "mem-explicit", reason="again", actor_id=OWNER_ID
            )
        with self.assertRaises(MemoryValidationError):
            self.record(
                "mem-bad-validity",
                valid_from=T0 + timedelta(days=5),
                valid_until=T0 + timedelta(days=4),
            )

    def test_retention_due_reports_without_deleting_or_auto_expiring(self):
        self.record(
            "mem-retention",
            content={"summary": "Retention report only"},
            retain_until=T0 + timedelta(days=1),
        )
        self.clock.advance(2 * 86400)
        due = self.store.retention_due()
        self.assertEqual([row["record_id"] for row in due], ["mem-retention"])
        self.assertNotIn("content", due[0])
        still_there = self.store.get(
            "mem-retention",
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            prospect_id="person-elena",
        )
        assert still_there is not None
        self.assertEqual(still_there["status"], "active")
        self.assertEqual(self.store.record_count(), 1)

    def test_forgotten_record_stays_absent_after_reopen_and_history_query(self):
        self.record("mem-forgotten", content={"summary": "Forget me"})
        self.store.forget("mem-forgotten", reason="request", actor_id=OWNER_ID)
        reopened = self.reopen()
        result = reopened.query(
            owner_id=OWNER_ID,
            product_id=PRODUCT,
            agent_id="research",
            categories=["prospect"],
            prospect_id="person-elena",
            include_history=True,
        )
        self.assertEqual(result.records, ())
        self.assertEqual(result.excluded, ())
        self.assertEqual(reopened.record_count(), 1)


class MemoryContentSafetyTests(MemoryTestCase):
    def test_secret_sensitive_and_trace_fields_are_rejected(self):
        cases = [
            {"api_key": "not-a-real-key"},
            {"password": "hunter2"},
            {"access_token": "token-value"},
            {"ssn": "000-00-0000"},
            {"card_number": "0000 0000 0000 0000"},
            {"raw_trace": "trace content"},
            {"hidden_reasoning": "private chain"},
            {"note": "sk-proj-" + "a" * 24},
        ]
        for index, content in enumerate(cases):
            with self.subTest(index=index):
                with self.assertRaises(UnsafeMemoryContentError) as caught:
                    self.record(f"mem-secret-{index}", content=content)
                message = str(caught.exception)
                for value in content.values():
                    self.assertNotIn(value, message)
        self.assertEqual(self.store.record_count(), 0)
        self.assertEqual(self.store.audit_records(), [])

    def test_credential_like_source_ref_is_not_hidden_but_content_is_audited_without_values(self):
        record = self.record(
            "mem-safe",
            content={"summary": "Safe prospect summary", "email": "person@example.test"},
        )
        audit_text = json.dumps(self.store.audit_records())
        self.assertNotIn("Safe prospect summary", audit_text)
        self.assertNotIn("person@example.test", audit_text)
        self.assertEqual(record["content"]["summary"], "Safe prospect summary")


if __name__ == "__main__":
    unittest.main()
