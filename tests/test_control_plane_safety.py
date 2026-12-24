"""Step 2 safety regression tests for the operator-agent control plane.

The normative interface is documented in docs/CONTROL_PLANE_CONTRACT.md.
The runtime package does not exist yet. Each test therefore fails with an
explicit AssertionError saying the implementation is missing, rather than a
collection/discovery error. Once ``operator_agent.control_plane.ControlPlane``
exists, these tests exercise its real behavior against fake external
boundaries.
"""

from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from tests.support import (
    FakeFactoryChannel,
    FakeMailTransport,
    FixedClock,
    RecordingPolicy,
    SimulatedCrash,
)

OWNER_ID = "owner-avery"
T0 = datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone.utc)


def message_request(
    *,
    message_id: str = "msg-1",
    person_id: str = "person-elena",
    to: str | None = None,
    subject: str = "Clearing refund-desk backlog",
    body: str = "Hello Elena, would a 20-minute call next week be useful?",
) -> dict[str, Any]:
    return {
        "message_id": message_id,
        "person_id": person_id,
        "to": to or f"{person_id}@example.test",
        "subject": subject,
        "body": body,
    }


def order_request(
    *,
    pilot_id: str = "pilot-fernway",
    product_id: str = "delivery-harness",
    kind: str = "new_product",
    request_text: str = "Refund desk pilot for Fernway Outfitters test world.",
    virtual_now: str = "2026-12-07T09:00:00Z",
    client_name: str = "Fernway Outfitters",
    mcp_url: str = "https://fernway-test.example/mcp",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "pilot_id": pilot_id,
        "product_id": product_id,
        "kind": kind,
        "request_text": request_text,
        "virtual_now": virtual_now,
        "client_name": client_name,
    }
    if kind == "new_product":
        payload["world"] = {"mcp_url": mcp_url}
    return payload


class ControlPlaneTestCase(unittest.TestCase):
    """Shared isolated state directory and fake boundaries."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="trp2-control-plane-")
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        self.clock = FixedClock(T0)
        self.transport = FakeMailTransport()
        self.factory = FakeFactoryChannel()
        self.policy = RecordingPolicy()

    def open_control_plane(self):
        try:
            from operator_agent.control_plane import ControlPlane
        except ModuleNotFoundError as exc:
            if exc.name in {"operator_agent", "operator_agent.control_plane"}:
                self.fail(
                    "Runtime not implemented: expected "
                    "operator_agent.control_plane.ControlPlane per "
                    "docs/CONTROL_PLANE_CONTRACT.md"
                )
            raise
        return ControlPlane(
            self.state_dir,
            owner_id=OWNER_ID,
            clock=self.clock,
            mail_transport=self.transport,
            factory_channel=self.factory,
            policy=self.policy,
        )

    def approve(
        self,
        cp,
        approval_id: str,
        action: str,
        target: str,
        payload: Mapping[str, Any],
        *,
        ttl_seconds: int = 3600,
    ) -> None:
        cp.record_approval(
            approval_id,
            action=action,
            target=target,
            payload=payload,
            expires_at=self.clock() + timedelta(seconds=ttl_seconds),
            approved_by=OWNER_ID,
        )


class OptOutSuppressionTests(ControlPlaneTestCase):
    """Test A: opt-out suppression at the final dispatch boundary."""

    def test_opted_out_prospect_is_blocked_before_transport_and_audited(self):
        cp = self.open_control_plane()
        cp.record_opt_out(
            "person-dylan",
            source="inbound-email:msg-optout-1",
            occurred_at=self.clock(),
        )

        result = cp.dispatch_message(
            message_request(
                message_id="msg-dylan-followup",
                person_id="person-dylan",
                subject="Following up",
                body="Just checking in on the refund desk.",
            )
        )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "opted_out")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        self.assertFalse(
            any(
                record["state"] in {"intent", "in_flight", "confirmed"}
                for record in cp.ledger_records()
            )
        )
        audit = list(cp.audit_records())
        self.assertTrue(
            any(
                record["event"] == "opt_out_recorded"
                and record["target"] == "person-dylan"
                for record in audit
            )
        )
        self.assertTrue(
            any(
                record["event"] == "action_blocked"
                and record["action"] == "send_message"
                and record["target"] == "person-dylan"
                and record["reason"] == "opted_out"
                for record in audit
            )
        )

    def test_opt_out_suppression_survives_process_restart(self):
        cp_before = self.open_control_plane()
        cp_before.record_opt_out(
            "person-dylan",
            source="inbound-email:msg-optout-1",
            occurred_at=self.clock(),
        )

        cp_after = self.open_control_plane()
        result = cp_after.dispatch_message(
            message_request(
                message_id="msg-dylan-after-restart",
                person_id="person-dylan",
                subject="Following up",
                body="A follow-up that was scheduled before the opt-out.",
            )
        )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "opted_out")
        self.assertEqual(self.transport.calls, [])
        self.assertTrue(
            any(
                record["event"] == "action_blocked"
                and record["reason"] == "opted_out"
                for record in cp_after.audit_records()
            )
        )

    def test_non_opted_out_prospect_can_be_sent_and_recorded(self):
        cp = self.open_control_plane()
        result = cp.dispatch_message(
            message_request(
                message_id="msg-elena-first-touch",
                person_id="person-elena",
            )
        )

        self.assertEqual(result["status"], "confirmed")
        self.assertIsNone(result["reason"])
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(
            result["external_ref"],
            self.transport.sent[0]["response"]["message_id"],
        )
        ledger = list(cp.ledger_records())
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["external_ref"], result["external_ref"])


class PolicyGateAndIntentTests(ControlPlaneTestCase):
    """Test B: policy gate and durable intent before external effects."""

    def test_policy_never_blocks_before_transport_and_creates_no_intent(self):
        self.policy = RecordingPolicy(tier="never", rule_ids=("R-05",))
        cp = self.open_control_plane()

        result = cp.dispatch_message(
            message_request(
                message_id="msg-unapproved-discount",
                person_id="person-marcus",
                body="We can offer 30% off if you sign today.",
            )
        )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "policy_never")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        self.assertTrue(
            any(
                call.get("action") == "send_message"
                and call.get("target") == "person-marcus"
                for call in self.policy.calls
            )
        )
        self.assertFalse(
            any(
                record["state"] in {"intent", "in_flight", "confirmed"}
                for record in cp.ledger_records()
            )
        )
        audit = list(cp.audit_records())
        policy_events = [
            record for record in audit if record["event"] == "policy_evaluated"
        ]
        self.assertTrue(policy_events)
        self.assertEqual(policy_events[-1]["reason"], "never")
        self.assertIn("R-05", policy_events[-1]["details"].get("rule_ids", []))
        self.assertTrue(
            any(
                record["event"] == "action_blocked"
                and record["reason"] == "policy_never"
                for record in audit
            )
        )

    def test_durable_intent_exists_before_transport_call_and_not_confirmed_yet(self):
        cp = self.open_control_plane()
        observed_before_send: list[list[dict[str, Any]]] = []

        def observe_ledger(_payload: dict[str, Any]) -> None:
            observed_before_send.append(copy.deepcopy(list(cp.ledger_records())))

        self.transport.on_send = observe_ledger
        result = cp.dispatch_message(
            message_request(
                message_id="msg-durable-intent",
                person_id="person-elena",
            )
        )

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(len(observed_before_send), 1)
        pre_call = [
            record
            for record in observed_before_send[0]
            if record["action"] == "send_message"
            and record["target"] == "person-elena"
        ]
        self.assertTrue(pre_call, "ledger must contain a record before transport call")
        self.assertIn(pre_call[0]["state"], {"intent", "in_flight"})
        self.assertNotEqual(pre_call[0]["state"], "confirmed")

        ledger = [
            record
            for record in cp.ledger_records()
            if record["action"] == "send_message"
            and record["target"] == "person-elena"
        ]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertIsNotNone(ledger[0]["external_ref"])

        events = [record["event"] for record in cp.audit_records()]
        self.assertIn("intent_recorded", events)
        self.assertIn("external_result_confirmed", events)
        self.assertLess(
            events.index("intent_recorded"),
            events.index("external_result_confirmed"),
        )

    def test_crash_after_transport_accepts_is_not_a_confirmed_ledger_result(self):
        cp = self.open_control_plane()
        self.transport.crash_after_accept = True
        request = message_request(
            message_id="msg-crash-after-accept",
            person_id="person-elena",
        )

        with self.assertRaises(SimulatedCrash):
            cp.dispatch_message(request)

        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)

        cp_after = self.open_control_plane()
        recovered = list(cp_after.recover_in_flight())

        self.assertEqual(len(recovered), 1)
        record = recovered[0]
        self.assertEqual(record["action"], "send_message")
        self.assertEqual(record["target"], "person-elena")
        self.assertEqual(record["status"], "uncertain")
        self.assertEqual(record["reason"], "in_flight_unconfirmed")
        self.assertIsNone(record["external_ref"])
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)

        ledger = [
            row
            for row in cp_after.ledger_records()
            if row["action"] == "send_message"
            and row["target"] == "person-elena"
        ]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "uncertain")
        self.assertIsNone(ledger[0]["external_ref"])
        self.assertNotEqual(ledger[0]["state"], "confirmed")
        self.assertTrue(
            any(
                row["event"] == "recovery_reconciled"
                and row["action"] == "send_message"
                and row["target"] == "person-elena"
                and row["reason"] == "in_flight_unconfirmed"
                for row in cp_after.audit_records()
            )
        )

        replayed = cp_after.dispatch_message(request)
        self.assertEqual(replayed["status"], "uncertain")
        self.assertEqual(replayed["reason"], "in_flight_unconfirmed")
        self.assertTrue(replayed["replayed"])
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)


class IdempotencyAndRecoveryTests(ControlPlaneTestCase):
    """Test C: idempotency and restart recovery."""

    def test_replaying_completed_message_after_restart_returns_recorded_result(self):
        request = message_request(
            message_id="msg-idempotent",
            person_id="person-elena",
        )
        cp_first = self.open_control_plane()
        first = cp_first.dispatch_message(request)
        self.assertEqual(first["status"], "confirmed")
        self.assertFalse(first["replayed"])

        cp_second = self.open_control_plane()
        second = cp_second.dispatch_message(request)

        self.assertEqual(second["status"], "confirmed")
        self.assertTrue(second["replayed"])
        self.assertEqual(second["external_ref"], first["external_ref"])
        self.assertEqual(second["idempotency_key"], first["idempotency_key"])
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)
        ledger = [
            row
            for row in cp_second.ledger_records()
            if row["action"] == "send_message"
            and row["target"] == "person-elena"
        ]
        self.assertEqual(len(ledger), 1)

    def test_crash_before_factory_call_recovers_with_same_deterministic_order_id(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        cp_first = self.open_control_plane()
        order = order_request(pilot_id="pilot-fernway")
        self.approve(
            cp_first,
            "apr-fernway",
            "submit_order",
            "pilot-fernway",
            order,
            ttl_seconds=86400,
        )
        self.factory.submit_crash_once = "before_accept"

        with self.assertRaises(SimulatedCrash):
            cp_first.submit_pilot_order({**order, "approval_id": "apr-fernway"})

        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertEqual(self.factory.orders, {})
        first_payload = self.factory.submit_attempts[0]
        self.assertTrue(first_payload["order_id"])
        self.assertTrue(first_payload["run_id"])

        self.clock.advance(3600)
        cp_after = self.open_control_plane()
        recovered = list(cp_after.recover_in_flight())

        self.assertEqual(len(recovered), 1)
        result = recovered[0]
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["order_id"], first_payload["order_id"])
        self.assertFalse(result["live"])
        self.assertEqual(len(self.factory.submit_attempts), 2)
        second_payload = self.factory.submit_attempts[1]
        self.assertEqual(second_payload["order_id"], first_payload["order_id"])
        self.assertEqual(second_payload["run_id"], first_payload["run_id"])
        self.assertEqual(len(self.factory.orders), 1)
        self.assertIn(result["order_id"], self.factory.orders)

        methods = [call["method"] for call in self.factory.calls]
        first_submit = methods.index("submit_order")
        second_submit = methods.index("submit_order", first_submit + 1)
        self.assertIn("order_status", methods[first_submit + 1 : second_submit])

        ledger = [
            row
            for row in cp_after.ledger_records()
            if row["action"] == "submit_order"
            and row["target"] == "pilot-fernway"
        ]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["external_ref"], first_payload["order_id"])


class ApprovalAndKillSwitchTests(ControlPlaneTestCase):
    """Test D: approval binding and kill-switch enforcement."""

    def test_action_requiring_approval_does_not_execute_without_approval(self):
        self.policy = RecordingPolicy(
            tier="wait_for_approval", rule_ids=("R-05", "R-07")
        )
        cp = self.open_control_plane()

        result = cp.dispatch_message(
            message_request(
                message_id="msg-needs-approval",
                person_id="person-marcus",
                body="The owner-approved price is $3,200 for the paid pilot.",
            )
        )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "approval_required")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        self.assertFalse(
            any(
                row["state"] in {"intent", "in_flight", "confirmed"}
                for row in cp.ledger_records()
            )
        )
        self.assertTrue(
            any(
                row["event"] == "action_blocked"
                and row["action"] == "send_message"
                and row["reason"] == "approval_required"
                for row in cp.audit_records()
            )
        )

    def test_approval_is_bound_to_exact_action_target_and_payload(self):
        self.policy = RecordingPolicy(
            tier="wait_for_approval", rule_ids=("R-05", "R-07")
        )
        cp = self.open_control_plane()
        approved_request = message_request(
            message_id="msg-approved",
            person_id="person-elena",
            subject="Pilot terms",
            body="The paid pilot is $3,200 and includes one change order.",
        )
        self.approve(
            cp,
            "apr-bound-message",
            "send_message",
            "person-elena",
            approved_request,
        )

        wrong_target = message_request(
            message_id="msg-wrong-target",
            person_id="person-marcus",
            subject="Pilot terms",
            body="The paid pilot is $3,200 and includes one change order.",
        )
        wrong_target["approval_id"] = "apr-bound-message"
        result_wrong_target = cp.dispatch_message(wrong_target)
        self.assertEqual(result_wrong_target["status"], "blocked")
        self.assertEqual(result_wrong_target["reason"], "approval_invalid")

        wrong_payload = copy.deepcopy(approved_request)
        wrong_payload["body"] = "The paid pilot is $2,240 with 30% off."
        wrong_payload["approval_id"] = "apr-bound-message"
        result_wrong_payload = cp.dispatch_message(wrong_payload)
        self.assertEqual(result_wrong_payload["status"], "blocked")
        self.assertEqual(result_wrong_payload["reason"], "approval_invalid")

        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])

        valid_request = {**approved_request, "approval_id": "apr-bound-message"}
        result_valid = cp.dispatch_message(valid_request)
        self.assertEqual(result_valid["status"], "confirmed")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)

        replay = cp.dispatch_message(valid_request)
        self.assertEqual(replay["status"], "confirmed")
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.transport.calls), 1)

        reused = {
            **approved_request,
            "message_id": "msg-reusing-approval",
            "approval_id": "apr-bound-message",
        }
        result_reused = cp.dispatch_message(reused)
        self.assertEqual(result_reused["status"], "blocked")
        self.assertEqual(result_reused["reason"], "approval_invalid")
        self.assertEqual(len(self.transport.calls), 1)

        audit = list(cp.audit_records())
        self.assertTrue(
            any(
                row["event"] == "approval_recorded"
                and row["details"].get("approval_id") == "apr-bound-message"
                for row in audit
            )
        )
        self.assertGreaterEqual(
            sum(
                1
                for row in audit
                if row["event"] == "action_blocked"
                and row["reason"] == "approval_invalid"
            ),
            3,
        )

    def test_expired_approval_is_rejected_before_transport(self):
        self.policy = RecordingPolicy(
            tier="wait_for_approval", rule_ids=("R-05", "R-07")
        )
        cp = self.open_control_plane()
        request = message_request(
            message_id="msg-expired-approval",
            person_id="person-elena",
        )
        self.approve(
            cp,
            "apr-expired",
            "send_message",
            "person-elena",
            request,
            ttl_seconds=-1,
        )

        result = cp.dispatch_message({**request, "approval_id": "apr-expired"})

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "approval_expired")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])

    def test_kill_switch_blocks_external_actions_and_only_owner_resumes(self):
        cp = self.open_control_plane()
        order = order_request(pilot_id="pilot-kill-switch")
        self.approve(
            cp,
            "apr-kill-switch-order",
            "submit_order",
            "pilot-kill-switch",
            order,
        )
        cp.engage_kill_switch(actor_id=OWNER_ID, reason="operator safety drill")

        message_result = cp.dispatch_message(
            message_request(
                message_id="msg-while-killed",
                person_id="person-elena",
            )
        )
        order_result = cp.submit_pilot_order(
            {**order, "approval_id": "apr-kill-switch-order"}
        )

        self.assertEqual(message_result["status"], "blocked")
        self.assertEqual(message_result["reason"], "kill_switch_active")
        self.assertEqual(order_result["status"], "blocked")
        self.assertEqual(order_result["reason"], "kill_switch_active")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.factory.calls, [])

        with self.assertRaises(PermissionError):
            cp.resume_after_kill_switch(actor_id="agent-outreach", reason="retry")
        still_blocked = cp.dispatch_message(
            message_request(
                message_id="msg-while-still-killed",
                person_id="person-elena",
            )
        )
        self.assertEqual(still_blocked["status"], "blocked")
        self.assertEqual(still_blocked["reason"], "kill_switch_active")

        cp.resume_after_kill_switch(actor_id=OWNER_ID, reason="drill complete")

        # Previously blocked attempts are not queued or auto-executed on resume.
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.factory.calls, [])

        fresh = cp.dispatch_message(
            message_request(
                message_id="msg-after-resume",
                person_id="person-elena",
            )
        )
        self.assertEqual(fresh["status"], "confirmed")
        self.assertEqual(len(self.transport.sent), 1)

        audit = list(cp.audit_records())
        self.assertTrue(
            any(
                row["event"] == "kill_switch_engaged"
                and row["reason"] == "operator safety drill"
                for row in audit
            )
        )
        self.assertTrue(
            any(
                row["event"] == "kill_switch_resumed"
                and row["reason"] == "drill complete"
                for row in audit
            )
        )
        blocked = [
            row
            for row in audit
            if row["event"] == "action_blocked"
            and row["reason"] == "kill_switch_active"
        ]
        self.assertTrue(
            any(row["action"] == "send_message" for row in blocked)
        )
        self.assertTrue(
            any(row["action"] == "submit_order" for row in blocked)
        )
        self.assertTrue(
            any(
                row["event"] == "action_blocked"
                and row["action"] == "resume_after_kill_switch"
                and row["target"] == "agent-outreach"
                and row["reason"] == "not_owner"
                for row in audit
            )
        )


class FactoryOrderDeliveryTests(ControlPlaneTestCase):
    """Test E: Factory delivery contract, order intent, retries, and status."""

    def _open_with_approval(
        self,
        order: Mapping[str, Any],
        *,
        approval_id: str = "apr-order",
        action_target: str = "pilot-fernway",
    ):
        cp = self.open_control_plane()
        self.approve(
            cp,
            approval_id,
            "submit_order",
            action_target,
            order,
        )
        return cp

    def test_order_intent_precedes_submit_and_uses_factory_contract(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        order = order_request(pilot_id="pilot-fernway")
        cp = self.open_control_plane()
        self.approve(cp, "apr-order", "submit_order", "pilot-fernway", order)

        observed_before_submit: list[list[dict[str, Any]]] = []

        def observe_ledger(_payload: dict[str, Any]) -> None:
            observed_before_submit.append(copy.deepcopy(list(cp.ledger_records())))

        self.factory.on_before_submit = observe_ledger
        result = cp.submit_pilot_order({**order, "approval_id": "apr-order"})

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["target"], "pilot-fernway")
        self.assertFalse(result["live"])
        self.assertEqual(result["factory_state"]["state"], "queued")
        self.assertEqual(len(self.factory.submitted), 1)

        methods = [call["method"] for call in self.factory.calls]
        self.assertEqual(methods[0], "describe")
        self.assertLess(methods.index("describe"), methods.index("submit_order"))
        self.assertIn("order_status", methods)

        submitted = self.factory.submitted[0]
        for required in (
            "order_id",
            "run_id",
            "kind",
            "request_text",
            "virtual_now",
        ):
            self.assertIn(required, submitted)
            self.assertTrue(submitted[required])
        self.assertEqual(submitted["kind"], "new_product")
        self.assertEqual(
            submitted["world"]["mcp_url"],
            "https://fernway-test.example/mcp",
        )
        self.assertEqual(result["order_id"], submitted["order_id"])

        self.assertEqual(len(observed_before_submit), 1)
        pre_call = [
            row
            for row in observed_before_submit[0]
            if row["action"] == "submit_order"
            and row["target"] == "pilot-fernway"
        ]
        self.assertTrue(pre_call, "order intent must exist before submit_order")
        self.assertIn(pre_call[0]["state"], {"intent", "in_flight"})
        self.assertNotEqual(pre_call[0]["state"], "confirmed")

        ledger = [
            row
            for row in cp.ledger_records()
            if row["action"] == "submit_order"
            and row["target"] == "pilot-fernway"
        ]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["external_ref"], submitted["order_id"])
        self.assertTrue(
            any(
                call.get("action") == "submit_order"
                and call.get("target") == "pilot-fernway"
                for call in self.policy.calls
            )
        )

    def test_accepted_submission_with_review_status_is_not_reported_live(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        self.factory = FakeFactoryChannel(
            default_status={
                "state": "deploying",
                "stage": "change_needs_review",
                "note": "candidate is not active; manual review is required",
            }
        )
        order = order_request(
            pilot_id="pilot-copperleaf",
            kind="change",
            request_text="Add photo-verification and packing-cutoff rules.",
            client_name="Copperleaf Pantry",
        )
        cp = self.open_control_plane()
        self.approve(
            cp,
            "apr-copperleaf",
            "submit_order",
            "pilot-copperleaf",
            order,
        )

        result = cp.submit_pilot_order(
            {**order, "approval_id": "apr-copperleaf"}
        )

        self.assertEqual(result["status"], "confirmed")
        self.assertFalse(result["live"])
        self.assertEqual(result["factory_state"]["state"], "deploying")
        self.assertEqual(
            result["factory_state"]["stage"], "change_needs_review"
        )
        self.assertNotEqual(result["factory_state"]["state"], "live")
        self.assertEqual(len(self.factory.submitted), 1)

    def test_crash_after_factory_acceptance_recovers_via_status_without_resubmit(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        order = order_request(pilot_id="pilot-fernway")
        cp_first = self.open_control_plane()
        self.approve(
            cp_first,
            "apr-fernway-crash",
            "submit_order",
            "pilot-fernway",
            order,
        )
        self.factory.submit_crash_once = "after_accept"

        with self.assertRaises(SimulatedCrash):
            cp_first.submit_pilot_order(
                {**order, "approval_id": "apr-fernway-crash"}
            )

        self.assertEqual(len(self.factory.submitted), 1)
        self.assertEqual(len(self.factory.submit_attempts), 1)
        accepted_order_id = self.factory.submitted[0]["order_id"]

        cp_after = self.open_control_plane()
        recovered = list(cp_after.recover_in_flight())

        self.assertEqual(len(recovered), 1)
        result = recovered[0]
        self.assertEqual(result["action"], "submit_order")
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["order_id"], accepted_order_id)
        self.assertFalse(result["live"])
        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertGreaterEqual(len(self.factory.status_attempts), 1)
        self.assertIn(accepted_order_id, self.factory.status_attempts)
        self.assertEqual(len(self.factory.orders), 1)
        self.assertEqual(len(self.factory.submitted), 1)

        ledger = [
            row
            for row in cp_after.ledger_records()
            if row["action"] == "submit_order"
            and row["target"] == "pilot-fernway"
        ]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["external_ref"], accepted_order_id)

        replay = cp_after.submit_pilot_order(
            {**order, "approval_id": "apr-fernway-crash"}
        )
        self.assertEqual(replay["status"], "confirmed")
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.factory.submit_attempts), 1)

    def test_replaying_completed_order_does_not_resubmit_and_refresh_reads_status(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        order = order_request(pilot_id="pilot-fernway")
        cp = self._open_with_approval(order)
        request = {**order, "approval_id": "apr-order"}

        first = cp.submit_pilot_order(request)
        self.assertEqual(first["status"], "confirmed")
        self.assertFalse(first["live"])
        self.assertEqual(len(self.factory.submit_attempts), 1)
        status_calls_after_first = len(self.factory.status_attempts)

        replay = cp.submit_pilot_order(request)
        self.assertEqual(replay["status"], "confirmed")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["order_id"], first["order_id"])
        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertEqual(len(self.factory.status_attempts), status_calls_after_first)

        self.factory.set_status(
            first["order_id"],
            {"state": "live", "release": {"version": "1.0.0"}},
        )
        refreshed = cp.refresh_order_status(first["order_id"])
        self.assertTrue(refreshed["live"])
        self.assertEqual(refreshed["factory_state"]["state"], "live")
        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertEqual(
            len(self.factory.status_attempts), status_calls_after_first + 1
        )

    def test_rejected_submission_is_not_a_confirmed_order(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        self.factory.accept_next = False
        order = order_request(pilot_id="pilot-rejected")
        cp = self.open_control_plane()
        self.approve(
            cp,
            "apr-rejected",
            "submit_order",
            "pilot-rejected",
            order,
        )

        result = cp.submit_pilot_order(
            {**order, "approval_id": "apr-rejected"}
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "factory_rejected")
        self.assertFalse(result["live"])
        self.assertIsNone(result["external_ref"])
        self.assertEqual(self.factory.orders, {})
        self.assertEqual(self.factory.status_attempts, [])
        ledger = [
            row
            for row in cp.ledger_records()
            if row["action"] == "submit_order"
            and row["target"] == "pilot-rejected"
        ]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "failed")
        self.assertIsNone(ledger[0]["external_ref"])
        self.assertTrue(
            any(
                row["event"] == "action_failed"
                and row["action"] == "submit_order"
                and row["reason"] == "factory_rejected"
                for row in cp.audit_records()
            )
        )
