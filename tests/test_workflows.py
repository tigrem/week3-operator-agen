"""Durable workflow, checkpoint and lease tests for Step 5."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from operator_agent.workflows import (
    CheckpointIntegrityError,
    InvalidWorkflowError,
    LeaseExpiredError,
    NotOwnerError,
    UnknownStepError,
    UnknownWorkflowError,
    WorkflowManager,
    WorkflowStore,
    WorkflowVersionMismatchError,
)
from tests.support import FixedClock

OWNER = "owner-avery"


def simple_steps():
    return [
        {"id": "s1", "kind": "internal"},
        {"id": "s2", "kind": "approval"},
    ]


class WorkflowTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="trp2-workflows-")
        self.addCleanup(lambda: shutil.rmtree(tmp.name, ignore_errors=True))
        self.state_dir = Path(tmp.name)
        self.clock = FixedClock(datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone.utc))
        self.store = WorkflowStore(self.state_dir, clock=self.clock)
        self.manager = WorkflowManager(self.store, clock=self.clock)

    def create(self, workflow_id="wf-1", steps=None, version="1.0.0", **overrides):
        data = {
            "type": "sales",
            "version": version,
            "product_id": "delivery-harness",
            "owner_id": OWNER,
            "correlation_id": f"corr-{workflow_id}",
            "steps": simple_steps() if steps is None else steps,
        }
        data.update(overrides)
        return self.manager.create(workflow_id, **data)


class WorkflowCreationTests(WorkflowTestCase):
    def test_create_and_unknown_lookup(self):
        wf = self.create()
        self.assertEqual(wf["state"], "pending")
        self.assertEqual([s["step_id"] for s in wf["steps"]], ["s1", "s2"])
        with self.assertRaises(UnknownWorkflowError):
            self.store.get_workflow("wf-missing")

    def test_invalid_step_kind_and_duplicate_ids_rejected(self):
        with self.assertRaises(InvalidWorkflowError):
            self.create(steps=[{"id": "s1", "kind": "mystery"}])
        with self.assertRaises(InvalidWorkflowError):
            self.create(steps=[{"id": "s1", "kind": "internal"}, {"id": "s1", "kind": "internal"}])
        with self.assertRaises(InvalidWorkflowError):
            self.create(steps=[])

    def test_version_mismatch(self):
        self.create(version="1.0.0")
        with self.assertRaises(WorkflowVersionMismatchError):
            self.store.verify_version("wf-1", "2.0.0")

    def test_unknown_step_lookup(self):
        self.create()
        with self.assertRaises(UnknownStepError):
            self.store.get_step("wf-1", "nope")

    def test_invalid_state_transition_rejected(self):
        self.create()
        with self.assertRaises(InvalidWorkflowError):
            self.store.transition("wf-1", "completed", actor_id=OWNER, reason="bad")
        with self.assertRaises(InvalidWorkflowError):
            self.store.transition("wf-1", "waiting_approval", actor_id=OWNER, reason="bad")


class WorkflowExecutionTests(WorkflowTestCase):
    def test_internal_step_completes_and_checkpoint_saved(self):
        self.create()
        result = self.manager.advance("wf-1")
        step = self.store.get_step("wf-1", "s1")
        self.assertEqual(step["status"], "completed")
        self.assertEqual(step["attempts"], 1)
        self.assertEqual(step["result"]["status"], "completed")
        self.assertEqual(result["state"], "running")
        checkpoints = self.store.list_checkpoints("wf-1")
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(checkpoints[0]["step_id"], "s1")
        payload = checkpoints[0]["payload"]
        self.assertEqual(payload["completed_steps"], ["s1"])

    def test_second_advance_reaches_waiting_approval(self):
        self.create()
        self.manager.advance("wf-1")
        result = self.manager.advance("wf-1")
        self.assertEqual(result["state"], "waiting_approval")
        steps = {s["step_id"]: s for s in result["steps"]}
        self.assertEqual(steps["s1"]["status"], "completed")
        self.assertEqual(steps["s2"]["status"], "running")

    def test_record_approval_completes_workflow(self):
        self.create()
        self.manager.advance("wf-1")
        result = self.manager.advance("wf-1")
        self.assertEqual(result["state"], "waiting_approval")
        result = self.manager.record_approval("wf-1", "s2", "apr-1")
        self.assertEqual(result["state"], "completed")
        steps = {s["step_id"]: s for s in result["steps"]}
        self.assertEqual(steps["s2"]["status"], "completed")
        self.assertEqual(
            self.store.get_step("wf-1", "s2")["result"]["approval_id"], "apr-1"
        )
        self.assertTrue(self.store.list_checkpoints("wf-1"))

    def test_wrong_approval_step_rejected(self):
        self.create()
        self.manager.advance("wf-1")
        result = self.manager.advance("wf-1")
        with self.assertRaises(InvalidWorkflowError):
            self.manager.record_approval("wf-1", "s1", "apr-1")

    def test_fail_workflow_marks_failed(self):
        self.create()
        self.manager.advance("wf-1")
        with self.assertRaises(InvalidWorkflowError):
            self.manager.fail_workflow("wf-1", "s1", "boom")
        # make s2 running, then fail it
        self.store.set_step_status("wf-1", "s2", "running")
        result = self.manager.fail_workflow("wf-1", "s2", "approval step failed")
        self.assertEqual(result["state"], "failed")
        step = self.store.get_step("wf-1", "s2")
        self.assertEqual(step["status"], "failed")
        with self.assertRaises(InvalidWorkflowError):
            self.manager.fail_workflow("wf-1", "s2", "again")


class CheckpointTests(WorkflowTestCase):
    def test_checkpoint_persists_across_new_store_instance(self):
        self.create()
        self.manager.advance("wf-1")
        store2 = WorkflowStore(self.state_dir, clock=self.clock)
        checkpoints = store2.list_checkpoints("wf-1")
        self.assertEqual(len(checkpoints), 1)
        verified = store2.get_checkpoint("wf-1", 1)
        self.assertEqual(verified["payload"]["completed_steps"], ["s1"])

    def test_corrupted_checkpoint_rejected(self):
        self.create()
        self.manager.advance("wf-1")
        connection = sqlite3.connect(str(self.state_dir / "workflows.sqlite3"))
        try:
            row = connection.execute(
                "SELECT payload_json FROM checkpoints WHERE workflow_id = 'wf-1'"
            ).fetchone()
            connection.execute(
                "UPDATE checkpoints SET payload_json = ? WHERE workflow_id = 'wf-1'",
                ('{"tampered": true}',),
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(CheckpointIntegrityError):
            self.store.get_checkpoint("wf-1", 1)

    def test_missing_checkpoint_raises(self):
        self.create()
        with self.assertRaises(CheckpointIntegrityError):
            self.store.get_checkpoint("wf-1", 1)


class CrashHookTests(WorkflowTestCase):
    def test_crash_before_step_does_not_advance(self):
        self.create()
        crash = lambda wf_id, phase: phase == "before_step"
        with self.assertRaises(Exception):
            self.manager.advance("wf-1", crash_hook=crash)
        wf = self.store.get_workflow("wf-1")
        self.assertEqual(wf["state"], "running")
        steps = {s["step_id"]: s for s in wf["steps"]}
        self.assertEqual(steps["s1"]["status"], "running")

    def test_crash_after_step_success_prevents_duplicate(self):
        self.create()
        crash = lambda wf_id, phase: phase == "after_step_success"
        with self.assertRaises(Exception):
            self.manager.advance("wf-1", crash_hook=crash)
        # first step completed but checkpoint was not saved due to crash hook
        self.assertEqual(len(self.store.list_checkpoints("wf-1")), 0)
        # resume normally: the step must not run again
        result = self.manager.advance("wf-1")
        steps = {s["step_id"]: s for s in result["steps"]}
        self.assertEqual(steps["s1"]["status"], "completed")
        # no checkpoint was saved before the crash, and the step is not re-run
        self.assertEqual(len(self.store.list_checkpoints("wf-1")), 0)


class PauseCancelTests(WorkflowTestCase):
    def test_pause_requires_owner(self):
        self.create()
        with self.assertRaises(NotOwnerError):
            self.manager.pause("wf-1", "agent-outreach")
        result = self.manager.pause("wf-1", OWNER)
        self.assertEqual(result["state"], "paused")
        with self.assertRaises(NotOwnerError):
            self.manager.resume("wf-1", "agent-outreach")
        result = self.manager.resume("wf-1", OWNER)
        self.assertEqual(result["state"], "running")

    def test_cancel(self):
        self.create()
        result = self.manager.cancel("wf-1", OWNER, "done")
        self.assertEqual(result["state"], "cancelled")
        with self.assertRaises(InvalidWorkflowError):
            self.manager.pause("wf-1", OWNER)

    def test_resume_paused_continues_from_last_completed_step(self):
        self.create()
        self.manager.advance("wf-1")
        self.manager.pause("wf-1", OWNER)
        self.manager.resume("wf-1", OWNER)
        result = self.manager.advance("wf-1")
        steps = {s["step_id"]: s for s in result["steps"]}
        self.assertEqual(steps["s1"]["status"], "completed")
        self.assertEqual(steps["s2"]["status"], "running")


class LeaseTests(WorkflowTestCase):
    def test_claim_lease_and_heartbeat(self):
        self.create()
        lease = self.store.claim_lease("wf-1", worker_id="worker-1", lease_seconds=60)
        self.assertIsNotNone(lease)
        self.assertEqual(lease["step_id"], "s1")
        heartbeat = self.store.heartbeat(lease["lease_id"])
        self.assertIn("lease_until", heartbeat)
        with self.assertRaises(Exception):
            self.store.heartbeat("lease-missing")

    def test_expired_lease_reclaim(self):
        self.create()
        lease = self.store.claim_lease("wf-1", worker_id="worker-1", lease_seconds=60)
        from datetime import datetime as dt

        expired = self.store.reclaim_expired_leases(
            now=dt(2026, 12, 7, 9, 5, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(expired, [lease["lease_id"]])
        lease2 = self.store.claim_lease("wf-1", worker_id="worker-2", lease_seconds=60)
        self.assertIsNotNone(lease2)
        self.assertNotEqual(lease2["lease_id"], lease["lease_id"])

    def test_two_competing_workers_do_not_share_step(self):
        self.create(steps=[{"id": "s1", "kind": "internal"}])
        lease1 = self.store.claim_lease("wf-1", worker_id="w1", lease_seconds=60)
        lease2 = self.store.claim_lease("wf-1", worker_id="w2", lease_seconds=60)
        self.assertIsNotNone(lease1)
        self.assertIsNone(lease2)

    def test_release_lease(self):
        self.create()
        lease = self.store.claim_lease("wf-1", worker_id="w1", lease_seconds=60)
        self.store.release_lease(lease["lease_id"])
        lease2 = self.store.claim_lease("wf-1", worker_id="w2", lease_seconds=60)
        self.assertIsNotNone(lease2)


class LeaseRecoveryTests(WorkflowTestCase):
    def test_live_workflow_lease_blocks_competing_claim_until_expiry(self):
        self.create()
        self.manager.advance("wf-1")
        lease1 = self.store.claim_lease("wf-1", worker_id="w1", lease_seconds=60)
        self.assertIsNotNone(lease1)
        self.assertEqual(lease1["step_id"], "s2")
        # Workflow-level claims refuse while any live lease exists.
        self.assertIsNone(
            self.store.claim_lease("wf-1", worker_id="w2", lease_seconds=60)
        )
        # Explicit same-step claim also refuses.
        self.assertIsNone(
            self.store.claim_lease(
                "wf-1", worker_id="w2", lease_seconds=60, step_id="s2"
            )
        )
        self.clock.advance(61)
        lease2 = self.store.claim_lease("wf-1", worker_id="w2", lease_seconds=60)
        self.assertIsNotNone(lease2)
        self.assertNotEqual(lease2["lease_id"], lease1["lease_id"])
        self.assertEqual(lease2["step_id"], "s2")
        leases = {row["lease_id"]: row for row in self.store.list_leases()}
        self.assertEqual(leases[lease1["lease_id"]]["state"], "expired")
        self.assertEqual(leases[lease2["lease_id"]]["state"], "leased")
        audit = self.store.list_audit(workflow_id="wf-1")
        expired = [
            row
            for row in audit
            if row["event"] == "lease_expired"
            and row["record_id"] == lease1["lease_id"]
        ]
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["reason"], "lease_ttl_elapsed")
        self.assertTrue(expired[0]["details"]["ownership_change"])
        reclaimed = [
            row
            for row in audit
            if row["event"] == "lease_claimed"
            and row["record_id"] == lease2["lease_id"]
        ]
        self.assertEqual(len(reclaimed), 1)
        self.assertTrue(reclaimed[0]["details"]["ownership_change"])
        self.assertEqual(reclaimed[0]["details"]["worker_id"], "w2")

    def test_heartbeat_after_expiry_marks_expired_and_rejects(self):
        self.create()
        lease = self.store.claim_lease("wf-1", worker_id="w1", lease_seconds=60)
        self.clock.advance(61)
        with self.assertRaises(LeaseExpiredError):
            self.store.heartbeat(lease["lease_id"])
        row = next(
            item
            for item in self.store.list_leases()
            if item["lease_id"] == lease["lease_id"]
        )
        self.assertEqual(row["state"], "expired")
        audit = self.store.list_audit(workflow_id="wf-1")
        self.assertTrue(
            any(
                item["event"] == "lease_expired"
                and item["record_id"] == lease["lease_id"]
                and item["reason"] == "heartbeat_after_expiry"
                for item in audit
            )
        )

    def test_release_requires_lease_owner_and_is_audited(self):
        self.create()
        lease = self.store.claim_lease("wf-1", worker_id="w1", lease_seconds=60)
        with self.assertRaises(NotOwnerError):
            self.store.release_lease(lease["lease_id"], worker_id="w2")
        row = next(
            item
            for item in self.store.list_leases()
            if item["lease_id"] == lease["lease_id"]
        )
        self.assertEqual(row["state"], "leased")
        self.store.release_lease(lease["lease_id"], worker_id="w1")
        row = next(
            item
            for item in self.store.list_leases()
            if item["lease_id"] == lease["lease_id"]
        )
        self.assertEqual(row["state"], "released")
        events = [
            item["event"]
            for item in self.store.list_audit(workflow_id="wf-1")
            if item["record_id"] == lease["lease_id"]
        ]
        self.assertIn("lease_released", events)
        self.assertNotIn("lease_expired", events)

    def test_create_lease_validates_workflow_step_and_unique_ids(self):
        self.create()
        first = self.store.create_lease("wf-1", "s1", worker_id="w1")
        second = self.store.create_lease("wf-1", "s1", worker_id="w2")
        self.assertNotEqual(first["lease_id"], second["lease_id"])
        with self.assertRaises(UnknownWorkflowError):
            self.store.create_lease("wf-missing", None, worker_id="w1")
        with self.assertRaises(UnknownStepError):
            self.store.create_lease("wf-1", "nope", worker_id="w1")
        with self.assertRaises(InvalidWorkflowError):
            self.store.claim_lease("wf-1", worker_id="w1", lease_seconds=0)

    def test_reconcile_external_missing_ledger_fails_closed_and_audits(self):
        self.create(
            steps=[
                {
                    "id": "s1",
                    "kind": "external",
                    "action": "send_message",
                    "target": "person-elena",
                    "idempotency_key": "send_message:missing",
                },
                {"id": "s2", "kind": "internal"},
            ]
        )
        class EmptyControlPlane:
            def list_ledger(self):
                return []

        manager = WorkflowManager(self.store, control_plane_store=EmptyControlPlane())
        manager.advance("wf-1")
        self.assertEqual(self.store.get_workflow("wf-1")["state"], "waiting_external")
        recovered = manager.recover_workflow("wf-1")
        self.assertEqual(recovered["state"], "failed")
        step = self.store.get_step("wf-1", "s1")
        self.assertEqual(step["status"], "failed")
        self.assertEqual(step["result"]["reason"], "external_not_found")
        events = self.store.list_audit(workflow_id="wf-1")
        blocked = [row for row in events if row["event"] == "recovery_blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["details"]["reason"], "external_not_found")
        self.assertFalse(blocked[0]["details"]["resend"])

    def test_recover_paused_or_waiting_approval_is_blocked_not_advanced(self):
        self.create()  # s1 internal, s2 approval
        self.manager.advance("wf-1")
        self.manager.advance("wf-1")
        self.assertEqual(self.store.get_workflow("wf-1")["state"], "waiting_approval")
        recovered = self.manager.recover_workflow("wf-1")
        self.assertEqual(recovered["state"], "waiting_approval")
        self.assertEqual(
            self.store.get_step("wf-1", "s2")["status"], "running"
        )
        waiting_events = [
            row
            for row in self.store.list_audit(workflow_id="wf-1")
            if row["event"] == "recovery_blocked"
        ]
        self.assertTrue(waiting_events)
        self.assertTrue(all(row["details"]["resend"] is False for row in waiting_events))

        self.create(workflow_id="wf-2", steps=simple_steps())
        self.manager.pause("wf-2", OWNER)
        recovered = self.manager.recover_workflow("wf-2")
        self.assertEqual(recovered["state"], "paused")
        paused_events = [
            row
            for row in self.store.list_audit(workflow_id="wf-2")
            if row["event"] == "recovery_blocked"
        ]
        self.assertTrue(paused_events)
        self.assertTrue(all(row["details"]["resend"] is False for row in paused_events))
        self.assertEqual(
            self.store.get_step("wf-2", "s1")["status"], "pending"
        )


class AuditTests(WorkflowTestCase):
    def test_audit_rows_record_events_and_correlation(self):
        self.create()
        self.manager.advance("wf-1")
        rows = self.store.list_workflows()  # sanity
        connection = sqlite3.connect(str(self.state_dir / "workflows.sqlite3"))
        connection.row_factory = sqlite3.Row
        try:
            audit = connection.execute(
                "SELECT * FROM workflow_audit ORDER BY id"
            ).fetchall()
        finally:
            connection.close()
        events = [r["event"] for r in audit]
        self.assertIn("workflow_created", events)
        self.assertIn("step_completed", events)
        self.assertIn("checkpoint_saved", events)
        for row in audit:
            if row["correlation_id"] is not None:
                self.assertIn("corr-", row["correlation_id"])


class ExternalReconcileTests(WorkflowTestCase):
    class FakeControlPlane:
        def list_ledger(self):
            return [
                {
                    "idempotency_key": "wf-wf-1-s1",
                    "state": "confirmed",
                    "external_ref": "ref-1",
                }
            ]

    def test_external_step_reconciles_confirmed(self):
        self.create(steps=[
            {"id": "s1", "kind": "external", "action": "send_message", "target": "person-elena"},
            {"id": "s2", "kind": "internal"},
        ])
        manager = WorkflowManager(self.store, control_plane_store=self.FakeControlPlane())
        result = manager.advance("wf-1")
        self.assertEqual(result["state"], "waiting_external")
        result = manager.reconcile_external("wf-1")
        steps = {s["step_id"]: s for s in result["steps"]}
        self.assertEqual(steps["s1"]["status"], "completed")
        self.assertEqual(
            self.store.get_step("wf-1", "s1")["result"]["external_ref"], "ref-1"
        )
        # the following internal step also ran
        self.assertEqual(steps["s2"]["status"], "completed")

    def test_uncertain_external_does_not_resend(self):
        class FakeUncertain:
            def list_ledger(self):
                return [
                    {
                        "idempotency_key": "wf-wf-1-s1",
                        "state": "uncertain",
                        "external_ref": None,
                    }
                ]

        self.create(steps=[{"id": "s1", "kind": "external", "action": "send_message", "target": "person-elena"}])
        manager = WorkflowManager(self.store, control_plane_store=FakeUncertain())
        result = manager.advance("wf-1")
        result = manager.reconcile_external("wf-1")
        steps = {s["step_id"]: s for s in result["steps"]}
        self.assertEqual(steps["s1"]["status"], "failed")
        self.assertEqual(result["state"], "failed")


if __name__ == "__main__":
    unittest.main()
