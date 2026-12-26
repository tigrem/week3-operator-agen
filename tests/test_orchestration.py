"""LangGraph orchestration integration tests.

Covers durable SQLite checkpoints, owner-approval interrupt/resume, restart
recovery, idempotent replay after crash, bounded retries, policy
revalidation after resume (kill switch, opt-out, approval expiry), fail-closed
malformed decisions, and both registered products through the one graph.

All external boundaries are in-memory fakes; assertions inspect persisted
SQLite state, control-plane ledger/audit rows and transport/factory calls.
"""

from __future__ import annotations

import unittest

from operator_agent.orchestration import (
    DECISION_APPROVE,
    DECISION_REFUSE,
    OperatorOrchestrator,
    OrchestrationError,
)
from operator_agent.runtime.providers import FakeModelProvider
from tests.support import SimulatedCrash
from tests.test_runtime import (
    OWNER,
    RuntimeTestCase,
    message_inputs,
    order_inputs,
)


class OrchestrationTestCase(RuntimeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.checkpoint_path = self.state_dir / "langgraph-checkpoints.sqlite3"
        self.orch = self.open_orchestrator(self.harness, self.checkpoint_path)

    def open_orchestrator(self, harness, checkpoint_path=None, *, clock=None):
        orch = OperatorOrchestrator(
            runner=harness.runner,
            control_plane=harness.cp,
            runtime_store=harness.runtime_store,
            owner_id=OWNER,
            checkpoint_db_path=checkpoint_path or self.checkpoint_path,
            clock=clock or self.clock,
        )
        self.addCleanup(orch.close)
        return orch

    def first_touch(self, orch, *, workflow_key: str, message_id: str, max_retries: int = 0):
        return orch.start(
            workflow_key=workflow_key,
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            inputs=message_inputs(approval_id=None, message_id=message_id),
            prospect_id="person-elena",
            max_retries=max_retries,
        )


class ApprovalInterruptResumeTests(OrchestrationTestCase):
    def test_first_touch_interrupts_then_resume_delivers_exactly_once(self):
        result = self.first_touch(
            self.orch, workflow_key="lg-wf-1", message_id="msg-lg-1"
        )
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertEqual(result["reason"], "approval_required")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        payload = result["interrupt"][0]["value"]
        self.assertEqual(payload["type"], "owner_approval")
        self.assertEqual(payload["action"], "send_message")
        self.assertEqual(payload["target"], "person-elena")
        self.assertEqual(payload["request"]["message_id"], "msg-lg-1")
        self.assertNotIn("approval_id", payload["request"])
        # Planning ran (fake model draft), but nothing left the sandbox.
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.harness.cp.ledger_records(), ())

        resumed = self.orch.resume("lg-wf-1", {"decision": DECISION_APPROVE})
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["reason"], None)
        self.assertEqual(resumed["outcome"]["status"], "confirmed")
        self.assertEqual(resumed["outcome"]["action"], "send_message")
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.transport.sent[0]["request"]["subject"], "Hello")
        ledger = self.harness.cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        approval_events = [
            row
            for row in self.harness.cp.audit_records()
            if row["event"] == "approval_recorded"
        ]
        self.assertEqual(len(approval_events), 1)
        self.assertEqual(approval_events[0]["details"]["approved_by"], OWNER)
        # Durable checkpoint file exists and is non-empty.
        self.assertTrue(self.checkpoint_path.exists())
        self.assertGreater(self.checkpoint_path.stat().st_size, 0)

    def test_pilot_order_requires_approval_and_submits_once(self):
        result = self.orch.start(
            workflow_key="lg-order-1",
            agent_id="pilot-delivery",
            product_id="delivery-harness",
            capability="pilot_order",
            inputs=order_inputs(approval_id=None, pilot_id="pilot-lg-1"),
            max_retries=0,
        )
        self.assertEqual(result["status"], "awaiting_approval")
        payload = result["interrupt"][0]["value"]
        self.assertEqual(payload["action"], "submit_order")
        self.assertEqual(payload["target"], "pilot-lg-1")
        self.assertEqual(payload["request"]["pilot_id"], "pilot-lg-1")
        self.assertNotIn("approval_id", payload["request"])
        self.assertEqual(self.factory.calls, [])

        resumed = self.orch.resume("lg-order-1", {"decision": DECISION_APPROVE})
        self.assertEqual(resumed["status"], "completed", resumed)
        self.assertEqual(resumed["outcome"]["status"], "confirmed")
        self.assertTrue(resumed["outcome"]["order_id"].startswith("order-"))
        self.assertTrue(resumed["outcome"]["idempotency_key"])
        self.assertEqual(len(self.factory.submitted), 1)
        self.assertEqual(self.factory.submitted[0]["pilot_id"], "pilot-lg-1")
        self.assertEqual(self.factory.submitted[0]["client_name"], "Fernway Outfitters")

    def test_refuse_decision_blocks_without_any_external_effect(self):
        self.first_touch(self.orch, workflow_key="lg-refuse", message_id="msg-lg-refuse")
        resumed = self.orch.resume("lg-refuse", {"decision": DECISION_REFUSE})
        self.assertEqual(resumed["status"], "refused")
        self.assertEqual(resumed["reason"], "owner_refused")
        self.assertEqual(resumed["outcome"]["reason"], "owner_refused")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.harness.cp.ledger_records(), ())
        approval_events = [
            row
            for row in self.harness.cp.audit_records()
            if row["event"] == "approval_recorded"
        ]
        self.assertEqual(approval_events, [])

    def test_malformed_or_unknown_decisions_fail_closed(self):
        bad_decisions = (
            "approve",
            None,
            {"decision": "maybe"},
            {"decision": "approve", "expires_in_seconds": 0},
            {"decision": "approve", "expires_in_seconds": True},
            {"decision": "approve", "expires_in_seconds": 10**9},
            {"decision": "approve", "approval_id": "   "},
        )
        for index, bad in enumerate(bad_decisions):
            with self.subTest(bad=bad):
                key = f"lg-bad-{index}"
                self.first_touch(self.orch, workflow_key=key, message_id=f"msg-{key}")
                resumed = self.orch.resume(key, bad)
                self.assertEqual(resumed["status"], "blocked")
                self.assertEqual(resumed["reason"], "owner_decision_invalid")
                self.assertEqual(resumed["outcome"]["reason"], "owner_decision_invalid")
                self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.harness.cp.ledger_records(), ())
        approval_events = [
            row
            for row in self.harness.cp.audit_records()
            if row["event"] == "approval_recorded"
        ]
        self.assertEqual(approval_events, [])


class RestartAndReplayTests(OrchestrationTestCase):
    def test_pause_survives_restart_from_durable_sqlite_checkpoint(self):
        started = self.first_touch(self.orch, workflow_key="lg-restart", message_id="msg-lg-restart")
        self.assertEqual(started["status"], "awaiting_approval")
        self.orch.close()

        # Fresh process: new harness + new orchestrator over the same state
        # directory and the same checkpoint file.
        restarted = self.open(model_provider=self.model)
        orch2 = self.open_orchestrator(restarted, self.checkpoint_path)
        state = orch2.get_state("lg-restart")
        self.assertIsNotNone(state)
        self.assertEqual(state["workflow_key"], "lg-restart")
        resumed = orch2.resume("lg-restart", {"decision": DECISION_APPROVE})
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(len(self.transport.sent), 1)

    def test_crash_mid_send_replays_idempotently_without_duplicate_message(self):
        started = self.first_touch(
            self.orch, workflow_key="lg-crash", message_id="msg-lg-crash"
        )
        self.assertEqual(started["status"], "awaiting_approval")
        self.transport.crash_after_accept = True
        with self.assertRaises(SimulatedCrash):
            self.orch.resume("lg-crash", {"decision": DECISION_APPROVE})
        # The transport accepted the message once before the simulated crash.
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(len(self.transport.calls), 1)
        self.orch.close()

        restarted = self.open(model_provider=self.model)
        orch2 = self.open_orchestrator(restarted, self.checkpoint_path)
        resumed = orch2.continue_run("lg-crash")
        self.assertEqual(resumed["status"], "failed")
        self.assertEqual(resumed["reason"], "in_flight_unconfirmed")
        self.assertTrue(resumed["outcome"]["replayed"])
        self.assertEqual(resumed["outcome"]["status"], "uncertain")
        # Exactly one external call ever happened: the replay never re-sent.
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)
        ledger = restarted.cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "uncertain")

    def test_completed_workflow_replay_does_not_duplicate_effect(self):
        self.first_touch(self.orch, workflow_key="lg-done", message_id="msg-lg-done")
        done = self.orch.resume("lg-done", {"decision": DECISION_APPROVE})
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(self.transport.sent), 1)
        # Starting the same workflow key again hits the durable completed
        # checkpoint and must not send again.
        again = self.first_touch(self.orch, workflow_key="lg-done", message_id="msg-lg-done")
        self.assertEqual(again["status"], "completed")
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(len(self.transport.calls), 1)

    def test_bounded_retries_stop_and_fail_honestly(self):
        # Force the runner to fail deterministically on every attempt.
        class _Boom:
            def __init__(self, inner):
                self._inner = inner
                self.calls = 0

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def run(self, **kwargs):
                self.calls += 1
                raise RuntimeError("simulated transient failure")

        self.harness.runner = _Boom(self.harness.runner)
        orch = self.open_orchestrator(self.harness)
        result = orch.start(
            workflow_key="lg-retry",
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            inputs=message_inputs(approval_id=None, message_id="msg-lg-retry"),
            prospect_id="person-elena",
            max_retries=2,
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "execution_error")
        self.assertEqual(self.harness.runner.calls, 3)  # 1 + max_retries
        self.assertEqual(result["state"]["attempts"], 3)
        self.assertEqual(result["state"]["failures"], 3)
        self.assertEqual(self.transport.calls, [])

    def test_start_rejects_invalid_arguments(self):
        with self.assertRaises(OrchestrationError):
            self.orch.start(
                workflow_key=" ",
                agent_id="outreach",
                product_id="delivery-harness",
                capability="first_touch",
            )
        with self.assertRaises(OrchestrationError):
            self.orch.start(
                workflow_key="lg-bad-args",
                agent_id="outreach",
                product_id="delivery-harness",
                capability="first_touch",
                max_retries=99,
            )


class PolicyRevalidationAfterResumeTests(OrchestrationTestCase):
    def test_kill_switch_engaged_between_pause_and_resume_blocks_send(self):
        self.first_touch(self.orch, workflow_key="lg-kill", message_id="msg-lg-kill")
        self.harness.cp.engage_kill_switch(actor_id=OWNER, reason="incident")
        resumed = self.orch.resume("lg-kill", {"decision": DECISION_APPROVE})
        self.assertEqual(resumed["status"], "blocked")
        self.assertEqual(resumed["reason"], "kill_switch_active")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.harness.cp.ledger_records(), ())

    def test_kill_switch_before_start_blocks_without_interrupt(self):
        self.harness.cp.engage_kill_switch(actor_id=OWNER, reason="incident")
        result = self.first_touch(
            self.orch, workflow_key="lg-kill-pre", message_id="msg-lg-kill-pre"
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "kill_switch_active")
        self.assertNotIn("interrupt", result)
        self.assertEqual(self.transport.calls, [])

    def test_opt_out_between_pause_and_resume_blocks_send(self):
        self.first_touch(self.orch, workflow_key="lg-optout", message_id="msg-lg-optout")
        self.harness.cp.record_opt_out(
            "person-elena", source="prospect_reply", occurred_at=self.clock()
        )
        resumed = self.orch.resume("lg-optout", {"decision": DECISION_APPROVE})
        self.assertEqual(resumed["status"], "blocked")
        self.assertEqual(resumed["reason"], "policy_never")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.harness.cp.ledger_records(), ())
        approval = self.harness.cp._store.get_approval(
            resumed["state"]["approval_id"]
        )
        self.assertIsNone(approval["consumed_by_key"])

    def test_approval_expired_before_dispatch_blocks_send(self):
        # Orchestrator clock advances the harness clock after the approval
        # node computes its expiry, so dispatch evaluates against a later
        # wall-clock and must refuse the expired approval.
        harness_clock = self.clock
        calls = {"n": 0}

        def advancing_clock():
            calls["n"] += 1
            value = harness_clock()
            if calls["n"] == 1:
                harness_clock.advance(120)
            return value

        orch = self.open_orchestrator(self.harness, clock=advancing_clock)
        orch.start(
            workflow_key="lg-expired",
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            inputs=message_inputs(approval_id=None, message_id="msg-lg-expired"),
            prospect_id="person-elena",
            max_retries=0,
        )
        resumed = orch.resume(
            "lg-expired", {"decision": DECISION_APPROVE, "expires_in_seconds": 60}
        )
        self.assertEqual(resumed["status"], "blocked")
        self.assertEqual(resumed["reason"], "approval_expired")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.harness.cp.ledger_records(), ())


class SharedPathBothProductsTests(OrchestrationTestCase):
    def test_second_product_runs_through_the_same_graph_with_approval(self):
        result = self.orch.start(
            workflow_key="lg-fit-msg",
            agent_id="outreach",
            product_id="policy-fit-check",
            capability="first_touch",
            inputs=message_inputs(
                approval_id=None,
                message_id="msg-lg-fit",
                person_id="person-dylan",
                subject="Policy review",
                body="Hello Dylan, an owner-run written diagnostic is available.",
            ),
            prospect_id="person-dylan",
            max_retries=0,
        )
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertEqual(result["interrupt"][0]["value"]["product_id"], "policy-fit-check")
        resumed = self.orch.resume("lg-fit-msg", {"decision": DECISION_APPROVE})
        self.assertEqual(resumed["status"], "completed", resumed)
        self.assertEqual(resumed["outcome"]["status"], "confirmed")
        self.assertEqual(len(self.transport.sent), 1)
        sent = self.transport.sent[0]["request"]
        self.assertEqual(sent["to"], "person-dylan@example.test")
        self.assertTrue(sent["message_id"] == "msg-lg-fit")

    def test_second_product_diagnostic_plan_completes_without_approval(self):
        result = self.orch.start(
            workflow_key="lg-fit-diag",
            agent_id="outreach",
            product_id="policy-fit-check",
            capability="diagnostic_plan",
            inputs={"client_name": "Policy Client"},
            prospect_id="prospect-policy",
            max_retries=0,
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["outcome"]["action"], "diagnostic_plan")
        self.assertTrue(result["outcome"]["owner_run_only"])
        self.assertEqual(result["outcome"]["checklist"], ["prepare_checklist", "owner_review"])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.factory.calls, [])


if __name__ == "__main__":
    unittest.main()
