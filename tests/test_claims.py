"""Durable claims/evidence index tests for Step 6."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from operator_agent.claims import (
    ClaimConflictError,
    ClaimStore,
    InvalidClaimError,
    SOURCE_PRECEDENCE,
    UnknownClaimError,
    UnsafeClaimContentError,
)
from operator_agent.registry import load_registry
from tests.support import FixedClock

T0 = datetime(2026, 12, 24, 9, 0, 0, tzinfo=timezone.utc)
EARLY = datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone.utc)
EVIDENCE = {
    "evidence_ref": "owner-decision:2026-12-24#claim",
    "source_type": "owner_decision",
}


class ClaimsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="trp2-claims-")
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        self.clock = FixedClock(T0)
        self.registry = load_registry()
        self.store = ClaimStore(self.state_dir, registry=self.registry, clock=self.clock)

    def record(self, claim_id: str, **overrides):
        values = {
            "claim_key": f"key:{claim_id}",
            "claim_type": "capability",
            "statement": f"Statement for {claim_id}",
            "scope": "product",
            "product_id": "delivery-harness",
            "source": "owner",
            "source_version": "1.0.0",
            "evidence": EVIDENCE,
            "observed_at": T0,
            "confidence": 0.9,
        }
        values.update(overrides)
        return self.store.record_claim(claim_id, **values)

    def validate(self, product_id, claim_ids, *, action="send_message", target="person-elena", correlation_id=None):
        return self.store.validate_claims(
            product_id,
            claim_ids,
            action=action,
            target=target,
            now=self.clock(),
            correlation_id=correlation_id,
        )

    def sqlite_rows(self, table: str):
        connection = sqlite3.connect(str(self.state_dir / "claims.sqlite3"))
        connection.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        finally:
            connection.close()


class SeedingTests(ClaimsTestCase):
    def test_seed_is_idempotent_and_works_at_early_and_later_clocks(self):
        for clock_value in (EARLY, T0):
            with tempfile.TemporaryDirectory(prefix="trp2-claims-seed-") as tmp:
                clock = FixedClock(clock_value)
                store = ClaimStore(tmp, registry=self.registry, clock=clock)
                seeded = store.seed_from_registry(correlation_id="seed-corr")
                self.assertGreater(len(seeded), 0)
                self.assertIn("delivery-harness:EH-01", seeded)
                self.assertIn("delivery-harness:price:v2", seeded)
                self.assertIn("delivery-harness:price:v1", seeded)
                self.assertIn("policy-fit-check:PC-01", seeded)

                self.assertEqual(store.seed_from_registry(), [])

                claim = store.get_claim("delivery-harness:EH-01")
                self.assertEqual(claim["source"], "registry")
                self.assertEqual(claim["status"], "active")
                self.assertEqual(claim["source_version"].split(":")[0], "1.0.0")
                self.assertEqual(len(claim["source_version"].split(":")[1]), 12)
                evidence = store.list_evidence("delivery-harness:EH-01")
                self.assertEqual(len(evidence), 1)
                self.assertTrue(evidence[0]["evidence_id"].startswith("ev-"))
                self.assertEqual(
                    evidence[0]["evidence_ref"],
                    "delivery-harness:halden_harness/contract.py; halden_harness/relay.py; tests/test_contract.py; tests/test_relay_protocol.py; tests/test_relay_http.py",
                )

                supported = store.validate_claims(
                    "delivery-harness",
                    ["EH-01"],
                    action="send_message",
                    target="person-elena",
                    now=clock(),
                )
                self.assertTrue(supported["allowed"])
                prefixed = store.validate_claims(
                    "delivery-harness",
                    ["delivery-harness:EH-01"],
                    action="send_message",
                    target="person-elena",
                    now=clock(),
                )
                self.assertTrue(prefixed["allowed"])

                stale = store.validate_claims(
                    "delivery-harness",
                    ["delivery-harness:price:v1"],
                    action="send_message",
                    target="person-elena",
                    now=clock(),
                )
                self.assertFalse(stale["allowed"])
                self.assertEqual(stale["rejected"][0]["reason"], "expired")

                resolved = store.resolve_key("delivery-harness", "price_current", now=clock())
                self.assertEqual(resolved["claim_id"], "delivery-harness:price:v2")

                connection = sqlite3.connect(str(Path(tmp) / "claims.sqlite3"))
                try:
                    claims = connection.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
                    evidence_count = connection.execute(
                        "SELECT COUNT(*) FROM claim_evidence"
                    ).fetchone()[0]
                    audit = connection.execute(
                        "SELECT COUNT(*) FROM claim_audit"
                    ).fetchone()[0]
                finally:
                    connection.close()
                self.assertEqual(claims, len(seeded))
                self.assertGreaterEqual(evidence_count, claims)
                self.assertGreaterEqual(audit, claims)

    def test_seeded_registry_claim_carries_limits_and_version_metadata(self):
        self.store.seed_from_registry()
        claim = self.store.get_claim("delivery-harness:EH-01:limits")
        self.assertEqual(claim["claim_type"], "limit")
        self.assertIn("not live-validated", claim["statement"])
        price = self.store.get_claim("delivery-harness:price:v2")
        self.assertIn("3200", price["statement"])
        self.assertEqual(price["valid_from"], "2026-12-07T00:00:00Z")
        self.assertIsNone(price["valid_until"])


class RecordAndEvidenceValidationTests(ClaimsTestCase):
    def test_claim_requires_evidence_and_rejects_malformed_inputs(self):
        with self.assertRaises(InvalidClaimError):
            self.record("no-evidence", evidence=None)
        with self.assertRaises(InvalidClaimError):
            self.record("empty-evidence", evidence=[])
        with self.assertRaises(InvalidClaimError):
            self.record("bad-evidence-shape", evidence={"evidence_ref": "x"})
        with self.assertRaises(InvalidClaimError):
            self.record("bad-confidence", confidence=1.5)
        with self.assertRaises(InvalidClaimError):
            self.record("bool-confidence", confidence=True)
        with self.assertRaises(InvalidClaimError):
            self.record("bad-type", claim_type="rumor")
        with self.assertRaises(InvalidClaimError):
            self.record("bad-scope", scope="global")
        with self.assertRaises(InvalidClaimError):
            self.record("bad-source", source="blog")
        with self.assertRaises(InvalidClaimError):
            self.record("bad-product", product_id="missing-product")
        with self.assertRaises(InvalidClaimError):
            self.record("future-observed", observed_at=T0 + timedelta(minutes=1))
        with self.assertRaises(InvalidClaimError):
            self.record("reversed-validity", valid_from=T0, valid_until=T0 - timedelta(hours=1))
        self.assertEqual(self.sqlite_rows("claims"), [])
        self.assertEqual(self.sqlite_rows("claim_evidence"), [])

    def test_duplicate_id_and_unsafe_content_rejected(self):
        self.record("c-1", evidence=[
            {"evidence_ref": "file:one", "source_type": "registry"},
            {"evidence_ref": "file:two", "source_type": "owner_decision"},
        ])
        with self.assertRaises(InvalidClaimError):
            self.record("c-1")
        with self.assertRaises(UnsafeClaimContentError):
            self.record(
                "c-secret",
                statement="The secret is -----BEGIN PRIVATE KEY----- not safe",
            )
        evidence = self.store.list_evidence("c-1")
        self.assertEqual(len(evidence), 2)
        self.assertEqual(
            len({item["evidence_id"] for item in evidence}),
            2,
        )
        self.assertTrue(all(item["evidence_id"].startswith("ev-") for item in evidence))
        row = self.sqlite_rows("claims")[0]
        self.assertEqual(row["claim_id"], "c-1")
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["confidence"], 0.9)

    def test_add_evidence_is_stable_and_audited(self):
        self.record("c-1")
        first = self.store.add_evidence(
            "c-1", evidence_ref="owner-decision:2", source_type="owner_decision"
        )
        again = self.store.add_evidence(
            "c-1", evidence_ref="owner-decision:2", source_type="owner_decision"
        )
        self.assertEqual(first["evidence_id"], again["evidence_id"])
        self.assertEqual(len(self.store.list_evidence("c-1")), 2)
        self.assertTrue(
            any(row["event"] == "evidence_added" for row in self.store.list_audit())
        )


class LifecycleTests(ClaimsTestCase):
    def test_supersession_invalidation_expiry_and_decisions(self):
        self.record("c-1", claim_key="cap:x", statement="Old statement")
        new = self.store.supersede_claim(
            "c-1",
            new_claim_id="c-2",
            new_statement="New statement",
            new_source_version="1.1.0",
            evidence={"evidence_ref": "owner-decision:new", "source_type": "owner_decision"},
            correlation_id="corr-super",
        )
        self.assertEqual(new["claim_id"], "c-2")
        old = self.store.get_claim("c-1")
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], "c-2")
        old_result = self.validate(
            "delivery-harness", ["c-1"], correlation_id="corr-old"
        )
        self.assertFalse(old_result["allowed"])
        self.assertEqual(old_result["rejected"][0]["reason"], "superseded")
        new_result = self.validate(
            "delivery-harness", ["c-2"], correlation_id="corr-new"
        )
        self.assertTrue(new_result["allowed"])
        self.assertEqual(
            self.store.resolve_key("delivery-harness", "cap:x")["claim_id"], "c-2"
        )

        invalidated = self.store.invalidate_claim("c-2", "owner retraction")
        self.assertEqual(invalidated["status"], "invalidated")
        self.assertEqual(invalidated["invalidated_reason"], "owner retraction")
        invalid_result = self.validate("delivery-harness", ["c-2"])
        self.assertEqual(invalid_result["rejected"][0]["reason"], "invalidated")
        with self.assertRaises(UnknownClaimError):
            self.store.resolve_key("delivery-harness", "cap:x")

        self.record("c-3", claim_key="cap:expire")
        expired = self.store.expire_claim("c-3", "no longer true")
        self.assertEqual(expired["status"], "expired")
        self.assertEqual(
            self.validate("delivery-harness", ["c-3"])["rejected"][0]["reason"],
            "expired",
        )

        self.record(
            "c-4",
            claim_key="cap:stale",
            observed_at=T0,
            valid_from=T0 - timedelta(days=2),
            valid_until=T0 - timedelta(hours=1),
        )
        stale = self.validate("delivery-harness", ["c-4"])
        self.assertEqual(stale["rejected"][0]["reason"], "expired")
        self.assertIn("c-4", self.store.expire_due(now=T0, correlation_id="corr-expire"))
        self.assertEqual(self.store.get_claim("c-4")["status"], "expired")
        self.assertEqual(self.store.expire_due(now=T0), [])

        self.record(
            "c-5",
            claim_key="cap:future",
            observed_at=T0,
            valid_from=T0 + timedelta(hours=1),
            valid_until=T0 + timedelta(hours=2),
        )
        future = self.validate("delivery-harness", ["c-5"])
        self.assertEqual(future["rejected"][0]["reason"], "not_yet_valid")
        with self.assertRaises(UnknownClaimError):
            self.store.resolve_key("delivery-harness", "cap:future")

        audit_events = [row["event"] for row in self.store.list_audit()]
        for event in (
            "claim_recorded",
            "claim_superseded",
            "claim_invalidated",
            "claim_expired",
        ):
            self.assertIn(event, audit_events)

        decisions = self.store.list_decisions(correlation_id="corr-old")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["outcome"], "rejected")
        self.assertEqual(decisions[0]["reason"], "superseded")
        self.assertEqual(decisions[0]["action"], "send_message")
        self.assertEqual(decisions[0]["target"], "person-elena")


class PrecedenceAndConflictTests(ClaimsTestCase):
    def test_source_precedence_is_deterministic_and_never_overridden_by_lower(self):
        self.assertEqual(
            SOURCE_PRECEDENCE,
            ("registry", "owner", "memory", "conversation", "untrusted"),
        )
        self.record("u-1", claim_key="cap:p", statement="Untrusted", source="untrusted")
        self.record("conv-1", claim_key="cap:p", statement="Conversation", source="conversation")
        self.record("m-1", claim_key="cap:p", statement="Memory", source="memory")
        self.record("o-1", claim_key="cap:p", statement="Owner", source="owner")

        self.assertTrue(self.validate("delivery-harness", ["o-1"])["allowed"])
        for lower, _rank in (("m-1", 2), ("conv-1", 3), ("u-1", 4)):
            result = self.validate("delivery-harness", [lower])
            self.assertFalse(result["allowed"])
            self.assertEqual(result["rejected"][0]["reason"], "conflicting")
        self.assertEqual(
            self.store.resolve_key("delivery-harness", "cap:p")["claim_id"], "o-1"
        )

        self.record("r-1", claim_key="cap:p", statement="Registry", source="registry")
        self.assertTrue(self.validate("delivery-harness", ["r-1"])["allowed"])
        owner_result = self.validate("delivery-harness", ["o-1"])
        self.assertEqual(owner_result["rejected"][0]["reason"], "conflicting")
        self.assertEqual(
            self.store.resolve_key("delivery-harness", "cap:p")["claim_id"], "r-1"
        )

    def test_equal_precedence_conflict_rejects_both_and_resolve_raises(self):
        self.record("a-1", claim_key="cap:conflict", statement="Version A", source="owner")
        self.record("a-2", claim_key="cap:conflict", statement="Version B", source="owner")
        result = self.validate("delivery-harness", ["a-1", "a-2"])
        self.assertFalse(result["allowed"])
        self.assertEqual(len(result["rejected"]), 2)
        self.assertEqual({item["reason"] for item in result["rejected"]}, {"conflicting"})
        with self.assertRaises(ClaimConflictError):
            self.store.resolve_key("delivery-harness", "cap:conflict")

    def test_same_statement_same_source_resolves_newest_deterministically(self):
        self.record(
            "s-1",
            claim_key="cap:same",
            statement="Same value",
            source="owner",
            observed_at=T0 - timedelta(hours=1),
        )
        self.record(
            "s-2",
            claim_key="cap:same",
            statement="Same value",
            source="owner",
            observed_at=T0,
        )
        result = self.validate("delivery-harness", ["s-1", "s-2"])
        self.assertTrue(result["allowed"])
        resolved = self.store.resolve_key("delivery-harness", "cap:same")
        self.assertEqual(resolved["claim_id"], "s-2")

    def test_scope_mismatch_unknown_and_business_scope(self):
        self.record("p-delivery", claim_key="cap:scope", product_id="delivery-harness")
        mismatch = self.validate("policy-fit-check", ["p-delivery"])
        self.assertFalse(mismatch["allowed"])
        self.assertEqual(mismatch["rejected"][0]["reason"], "scope_mismatch")

        unknown = self.validate("delivery-harness", ["does-not-exist"])
        self.assertFalse(unknown["allowed"])
        self.assertEqual(unknown["rejected"][0]["reason"], "unknown_claim")
        self.assertEqual(unknown["rejected"][0]["evidence"], [])

        self.record(
            "b-1",
            claim_type="fact",
            scope="business",
            product_id=None,
            claim_key="fact:global",
            statement="Global business fact",
            source="owner",
        )
        self.assertTrue(self.validate("delivery-harness", ["b-1"])["allowed"])
        self.assertTrue(self.validate("policy-fit-check", ["b-1"])["allowed"])

    def test_invalid_claim_ids_input_and_traceable_decision_rows(self):
        self.record("v-1", claim_key="cap:ok")
        with self.assertRaises(InvalidClaimError):
            self.validate("delivery-harness", "v-1")
        with self.assertRaises(InvalidClaimError):
            self.validate("delivery-harness", [""])

        result = self.validate(
            "delivery-harness",
            ["v-1", "missing", "v-1"],
            action="submit_order",
            target="pilot-1",
            correlation_id="corr-decisions",
        )
        self.assertFalse(result["allowed"])
        self.assertEqual(len(result["supported"]), 1)
        self.assertEqual(len(result["rejected"]), 1)
        decisions = self.store.list_decisions(correlation_id="corr-decisions")
        self.assertEqual(len(decisions), 2)
        outcomes = {row["claim_id"]: row["outcome"] for row in decisions}
        self.assertEqual(outcomes, {"v-1": "supported", "missing": "rejected"})
        self.assertTrue(all(row["action"] == "submit_order" for row in decisions))
        self.assertTrue(all(row["target"] == "pilot-1" for row in decisions))
        self.assertTrue(all(row["decided_at"] == "2026-12-24T09:00:00Z" for row in decisions))
        positive = next(row for row in decisions if row["claim_id"] == "v-1")
        self.assertEqual(positive["details"]["claim"]["claim_id"], "v-1")
        self.assertEqual(positive["details"]["claim"]["claim_type"], "capability")
        self.assertEqual(positive["details"]["claim"]["source"], "owner")
        self.assertEqual(positive["details"]["claim"]["status"], "active")
        self.assertEqual(
            {row["outcome"] for row in self.sqlite_rows("claim_decisions")},
            {"supported", "rejected"},
        )

    def test_canonical_claim_id_maps_raw_prefixed_and_unknown(self):
        self.store.seed_from_registry()
        self.assertEqual(
            self.store.canonical_claim_id("delivery-harness", "EH-01"),
            "delivery-harness:EH-01",
        )
        self.assertEqual(
            self.store.canonical_claim_id("delivery-harness", "delivery-harness:EH-01"),
            "delivery-harness:EH-01",
        )
        self.assertEqual(
            self.store.canonical_claim_id("delivery-harness", "NOPE"),
            "NOPE",
        )
        with self.assertRaises(InvalidClaimError):
            self.store.canonical_claim_id("delivery-harness", "")


if __name__ == "__main__":
    unittest.main()
