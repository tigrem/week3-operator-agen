"""Step 3 runtime tests beyond the Step 2 safety regression suite.

Coverage: fail-closed policy handling, owner-only controls, idempotency
conflicts, transport rejection/ambiguity, durable persistence inspected on a
fresh SQLite connection, Factory contract validation and order edge cases.
All external boundaries remain in-memory fakes; nothing here calls a real
transport, Factory endpoint, model provider or credential.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from operator_agent.control_plane import ControlPlane
from operator_agent.factory_adapter import (
    FactoryContractError,
    FactoryContractV1Adapter,
)
from operator_agent.identifiers import (
    message_idempotency_key,
    order_identifiers,
    payload_hash,
)
from operator_agent.store import (
    ControlPlaneStore,
    DuplicateApproval,
    InvalidStateTransition,
    OrderNotFound,
)
from tests.support import (
    FakeFactoryChannel,
    FakeMailTransport,
    FixedClock,
    RecordingPolicy,
    SimulatedCrash,
)
from tests.test_control_plane_safety import (
    OWNER_ID,
    T0,
    message_request,
    order_request,
)

APPROVAL_WAIT = {"tier": "wait_for_approval", "rule_ids": ["R-06"]}


class _RebindingPolicy(RecordingPolicy):
    """Policy boundary returning a configurable raw response (or raising)."""

    def __init__(self, response=None, exc: Exception | None = None) -> None:
        super().__init__()
        self._response = response
        self._exc = exc

    def evaluate(self, action):
        self.calls.append(dict(action))
        if self._exc is not None:
            raise self._exc
        return self._response


class _RejectingMailTransport:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.sent: list[dict] = []

    def send(self, request):
        self.calls.append(dict(request))
        return {"accepted": False, "message_id": None}


class _RaisingMailTransport:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send(self, request):
        self.calls.append(dict(request))
        raise RuntimeError("synthetic transport outage")


class _MalformedMailTransport:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send(self, request):
        self.calls.append(dict(request))
        return {"accepted": True}


class _RuntimeHarness(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="trp2-step3-")
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        self.clock = FixedClock(T0)
        self.transport = FakeMailTransport()
        self.factory = FakeFactoryChannel()
        self.policy = RecordingPolicy()

    def open_control_plane(self, **overrides) -> ControlPlane:
        params = {
            "owner_id": OWNER_ID,
            "clock": self.clock,
            "mail_transport": self.transport,
            "factory_channel": self.factory,
            "policy": self.policy,
        }
        params.update(overrides)
        return ControlPlane(self.state_dir, **params)

    def approve(self, cp, approval_id, action, target, payload, *, ttl=3600):
        cp.record_approval(
            approval_id,
            action=action,
            target=target,
            payload=payload,
            expires_at=self.clock() + timedelta(seconds=ttl),
            approved_by=OWNER_ID,
        )


class PolicyFailClosedTests(_RuntimeHarness):
    def test_empty_policy_response_blocks_with_policy_never(self):
        self.policy = _RebindingPolicy(response={})
        cp = self.open_control_plane()
        result = cp.dispatch_message(message_request(message_id="msg-empty-policy"))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "policy_never")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(cp.ledger_records(), ())
        events = [row for row in cp.audit_records() if row["event"] == "policy_evaluated"]
        self.assertEqual(events[-1]["reason"], "never")
        self.assertTrue(events[-1]["details"]["invalid_policy_response"])

    def test_unknown_policy_tier_blocks_without_external_call(self):
        self.policy = _RebindingPolicy(response={"tier": "auto_approve", "rule_ids": ["R-07"]})
        cp = self.open_control_plane()
        result = cp.dispatch_message(message_request(message_id="msg-unknown-tier"))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "policy_never")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(cp.ledger_records(), ())

    def test_policy_exception_blocks_fail_closed(self):
        self.policy = _RebindingPolicy(exc=RuntimeError("policy service down"))
        cp = self.open_control_plane()
        result = cp.submit_pilot_order(
            {**order_request(pilot_id="pilot-fernway"), "approval_id": "apr-any"}
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "policy_never")
        self.assertEqual(self.factory.calls, [])
        self.assertEqual(cp.ledger_records(), ())

    def test_non_list_rule_ids_blocks_fail_closed(self):
        self.policy = _RebindingPolicy(response={"tier": "act", "rule_ids": "R-07"})
        cp = self.open_control_plane()
        result = cp.dispatch_message(message_request(message_id="msg-bad-rules"))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "policy_never")
        self.assertEqual(self.transport.calls, [])


class OwnerOnlyControlsTests(_RuntimeHarness):
    def test_non_owner_cannot_record_approval_and_is_audited(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-05",))
        cp = self.open_control_plane()
        request = message_request(message_id="msg-approval-attempt")
        with self.assertRaises(PermissionError):
            cp.record_approval(
                "apr-intruder",
                action="send_message",
                target="person-elena",
                payload=request,
                expires_at=self.clock() + timedelta(minutes=5),
                approved_by="agent-outreach",
            )
        self.assertTrue(
            any(
                row["event"] == "action_blocked"
                and row["action"] == "record_approval"
                and row["target"] == "agent-outreach"
                and row["reason"] == "not_owner"
                for row in cp.audit_records()
            )
        )
        # No approval exists, so a wait_for_approval action is blocked.
        result = cp.dispatch_message(
            {**request, "approval_id": "apr-intruder"}
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "approval_invalid")
        self.assertEqual(self.transport.calls, [])

    def test_duplicate_approval_id_is_rejected_by_store(self):
        cp = self.open_control_plane()
        request = message_request(message_id="msg-dupe-approval")
        self.approve(cp, "apr-dupe", "send_message", "person-elena", request)
        with self.assertRaises(DuplicateApproval):
            self.approve(cp, "apr-dupe", "send_message", "person-elena", request)
        self.assertEqual(
            sum(
                1
                for row in cp.audit_records()
                if row["event"] == "approval_recorded"
            ),
            1,
        )

    def test_non_owner_cannot_engage_kill_switch(self):
        cp = self.open_control_plane()
        with self.assertRaises(PermissionError):
            cp.engage_kill_switch(actor_id="agent-conversation", reason="not allowed")
        self.assertFalse(cp._store.kill_switch_active())
        self.assertTrue(
            any(
                row["event"] == "action_blocked"
                and row["action"] == "engage_kill_switch"
                and row["target"] == "agent-conversation"
                and row["reason"] == "not_owner"
                for row in cp.audit_records()
            )
        )

    def test_kill_switch_blocks_before_policy_and_transport(self):
        cp = self.open_control_plane()
        cp.engage_kill_switch(actor_id=OWNER_ID, reason="operator safety drill")
        result = cp.dispatch_message(message_request(message_id="msg-killed-early"))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "kill_switch_active")
        self.assertEqual(self.policy.calls, [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.factory.calls, [])
        self.assertEqual(cp.ledger_records(), ())


class MessageDispatchEdgeTests(_RuntimeHarness):
    def test_rejected_transport_response_is_failed_not_confirmed(self):
        self.transport = _RejectingMailTransport()
        cp = self.open_control_plane()
        result = cp.dispatch_message(message_request(message_id="msg-rejected"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "transport_rejected")
        self.assertIsNone(result["external_ref"])
        self.assertFalse(result["replayed"])
        ledger = cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "failed")
        self.assertIsNone(ledger[0]["external_ref"])
        self.assertTrue(
            any(
                row["event"] == "action_failed"
                and row["action"] == "send_message"
                and row["reason"] == "transport_rejected"
                for row in cp.audit_records()
            )
        )
        replay = cp.dispatch_message(message_request(message_id="msg-rejected"))
        self.assertEqual(replay["reason"], "transport_rejected")
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_transport_exception_is_uncertain_and_not_auto_resent(self):
        self.transport = _RaisingMailTransport()
        cp = self.open_control_plane()
        request = message_request(message_id="msg-transport-raises")
        result = cp.dispatch_message(request)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["reason"], "transport_error")
        self.assertIsNone(result["external_ref"])
        self.assertEqual(len(self.transport.calls), 1)

        recovered = self.open_control_plane()
        self.assertEqual(recovered.recover_in_flight(), [])
        replay = recovered.dispatch_message(request)
        self.assertEqual(replay["status"], "uncertain")
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_malformed_transport_response_is_uncertain(self):
        self.transport = _MalformedMailTransport()
        cp = self.open_control_plane()
        result = cp.dispatch_message(message_request(message_id="msg-malformed-response"))
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["reason"], "transport_response_invalid")
        self.assertIsNone(result["external_ref"])
        self.assertEqual(len(self.transport.calls), 1)
        ledger = cp.ledger_records()
        self.assertEqual(ledger[0]["state"], "uncertain")
        self.assertIsNone(ledger[0]["external_ref"])

    def test_same_message_id_with_changed_payload_is_blocked_as_conflict(self):
        cp = self.open_control_plane()
        original = message_request(message_id="msg-conflict", body="Original approved text.")
        first = cp.dispatch_message(original)
        self.assertEqual(first["status"], "confirmed")
        changed = message_request(message_id="msg-conflict", body="Changed price is $10.")
        second = cp.dispatch_message(changed)
        self.assertEqual(second["status"], "blocked")
        self.assertEqual(second["reason"], "idempotency_conflict")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(cp.ledger_records()), 1)
        self.assertTrue(
            any(
                row["event"] == "action_blocked"
                and row["reason"] == "idempotency_conflict"
                for row in cp.audit_records()
            )
        )

    def test_non_sandbox_recipient_is_rejected_before_policy_or_transport(self):
        cp = self.open_control_plane()
        with self.assertRaises(ValueError):
            cp.dispatch_message(
                message_request(message_id="msg-real-domain", to="elena@realcompany.com")
            )
        self.assertEqual(self.policy.calls, [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(cp.ledger_records(), ())

    def test_unknown_request_field_is_rejected(self):
        cp = self.open_control_plane()
        with self.assertRaises(ValueError):
            cp.dispatch_message(
                {**message_request(message_id="msg-extra-field"), "bcc": "hidden@example.test"}
            )
        self.assertEqual(self.transport.calls, [])


class PersistenceAndStoreInvariantTests(_RuntimeHarness):
    def test_state_is_visible_on_fresh_sqlite_connection_and_new_control_plane(self):
        cp = self.open_control_plane()
        request = message_request(message_id="msg-fresh-connection", person_id="person-elena")
        result = cp.dispatch_message(request)
        self.assertEqual(result["status"], "confirmed")

        connection = sqlite3.connect(str(self.state_dir / "control_plane.sqlite3"))
        connection.row_factory = sqlite3.Row
        try:
            ledger_rows = connection.execute("SELECT * FROM ledger").fetchall()
            audit_events = [row["event"] for row in connection.execute("SELECT event FROM audit_events ORDER BY id")]
            policy_rows = connection.execute("SELECT * FROM policy_decisions").fetchall()
            opt_rows = connection.execute("SELECT * FROM opt_outs").fetchall()
            kill_rows = connection.execute("SELECT * FROM kill_switch").fetchall()
        finally:
            connection.close()

        self.assertEqual(len(ledger_rows), 1)
        self.assertEqual(ledger_rows[0]["state"], "confirmed")
        self.assertEqual(ledger_rows[0]["external_ref"], result["external_ref"])
        self.assertEqual(len(policy_rows), 1)
        self.assertEqual(policy_rows[0]["allowed"], 1)
        self.assertEqual(len(opt_rows), 0)
        self.assertEqual(len(kill_rows), 1)
        self.assertEqual(kill_rows[0]["engaged"], 0)
        self.assertIn("intent_recorded", audit_events)
        self.assertIn("external_result_confirmed", audit_events)
        self.assertLess(
            audit_events.index("policy_evaluated"),
            audit_events.index("intent_recorded"),
        )
        self.assertLess(
            audit_events.index("intent_recorded"),
            audit_events.index("external_result_confirmed"),
        )

        # A brand new ControlPlane object and fresh store see the same state.
        store = ControlPlaneStore(self.state_dir)
        self.assertEqual(store.get_ledger(result["idempotency_key"])["state"], "confirmed")
        reopened = self.open_control_plane()
        replay = reopened.dispatch_message(request)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["external_ref"], result["external_ref"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_invalid_ledger_transition_is_rejected_by_store(self):
        store = ControlPlaneStore(self.state_dir)
        now = "2026-12-07T09:00:00Z"
        with store.transaction() as tx:
            tx.insert_intent(
                {
                    "idempotency_key": "send_message:test-key",
                    "action": "send_message",
                    "target": "person-elena",
                    "request": message_request(),
                    "payload_hash": "hash",
                    "policy_decision": {"tier": "act", "rule_ids": ["R-07"], "allowed": True},
                    "approval_id": None,
                    "correlation_id": "corr-1",
                    "created_at": now,
                    "updated_at": now,
                }
            )
        with store.transaction() as tx:
            with self.assertRaises(InvalidStateTransition):
                tx.transition(
                    "send_message:test-key",
                    from_state="intent",
                    to_state="confirmed",
                    now=now,
                )
            with self.assertRaises(InvalidStateTransition):
                tx.transition(
                    "send_message:test-key",
                    from_state="in_flight",
                    to_state="confirmed",
                    now=now,
                )
        with store.transaction() as tx:
            tx.transition(
                "send_message:test-key",
                from_state="intent",
                to_state="in_flight",
                now=now,
                expected_attempts=0,
            )
        with store.transaction() as tx:
            with self.assertRaises(InvalidStateTransition):
                tx.transition(
                    "send_message:test-key",
                    from_state="in_flight",
                    to_state="in_flight",
                    now=now,
                )
        # Unknown idempotency keys are also refused.
        with store.transaction() as tx:
            with self.assertRaises(InvalidStateTransition):
                tx.increment_attempts("send_message:missing", now=now)

    def test_opt_out_rows_are_append_only_across_instances(self):
        cp = self.open_control_plane()
        cp.record_opt_out(
            "person-dylan", source="inbound-email:1", occurred_at=self.clock()
        )
        cp.record_opt_out(
            "person-dylan", source="inbound-email:2", occurred_at=self.clock()
        )
        reopened = self.open_control_plane()
        reopened.record_opt_out(
            "person-dylan", source="inbound-email:3", occurred_at=self.clock()
        )
        store = ControlPlaneStore(self.state_dir)
        self.assertEqual(len(store.list_opt_outs()), 3)
        self.assertEqual(len(cp.ledger_records()), 0)

    def test_persisted_message_intent_recovers_and_dispatches_once(self):
        now = "2026-12-07T09:00:00Z"
        business = message_request(
            message_id="msg-recovered-intent", person_id="person-elena"
        )
        key = message_idempotency_key(business["message_id"])
        store = ControlPlaneStore(self.state_dir)
        with store.transaction() as tx:
            tx.insert_intent(
                {
                    "idempotency_key": key,
                    "action": "send_message",
                    "target": "person-elena",
                    "request": business,
                    "payload_hash": payload_hash(business),
                    "policy_decision": {
                        "tier": "act",
                        "rule_ids": ["R-07"],
                        "allowed": True,
                    },
                    "approval_id": None,
                    "correlation_id": "corr-intent-recovery",
                    "created_at": now,
                    "updated_at": now,
                }
            )
        cp = self.open_control_plane()
        recovered = cp.recover_in_flight()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["status"], "confirmed")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)
        ledger = cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["attempts"], 1)
        self.assertEqual(ledger[0]["external_ref"], recovered[0]["external_ref"])
        self.assertEqual(cp.recover_in_flight(), [])

    def test_persisted_message_intent_that_is_opted_out_fails_without_deadlock(self):
        now = "2026-12-07T09:00:00Z"
        business = message_request(
            message_id="msg-recovered-optout", person_id="person-dylan"
        )
        key = message_idempotency_key(business["message_id"])
        cp = self.open_control_plane()
        cp.record_opt_out(
            "person-dylan", source="inbound-email:optout-race", occurred_at=self.clock()
        )
        store = ControlPlaneStore(self.state_dir)
        with store.transaction() as tx:
            tx.insert_intent(
                {
                    "idempotency_key": key,
                    "action": "send_message",
                    "target": "person-dylan",
                    "request": business,
                    "payload_hash": payload_hash(business),
                    "policy_decision": {
                        "tier": "act",
                        "rule_ids": ["R-07"],
                        "allowed": True,
                    },
                    "approval_id": None,
                    "correlation_id": "corr-intent-optout",
                    "created_at": now,
                    "updated_at": now,
                }
            )
        recovered = cp.recover_in_flight()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["status"], "failed")
        self.assertEqual(recovered[0]["reason"], "opted_out")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(cp.ledger_records()[0]["state"], "failed")

    def test_persisted_order_intent_fails_gate_without_hanging_or_submitting(self):
        now = "2026-12-07T09:00:00Z"
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        business = order_request(pilot_id="pilot-intent-only")
        ids = order_identifiers(
            pilot_id=business["pilot_id"],
            product_id=business["product_id"],
            kind=business["kind"],
            approval_id="apr-missing",
        )
        store = ControlPlaneStore(self.state_dir)
        with store.transaction() as tx:
            tx.insert_intent(
                {
                    "idempotency_key": ids["idempotency_key"],
                    "action": "submit_order",
                    "target": business["pilot_id"],
                    "request": business,
                    "payload_hash": payload_hash(business),
                    "policy_decision": {
                        "tier": "wait_for_approval",
                        "rule_ids": ["R-06"],
                        "allowed": True,
                    },
                    "approval_id": "apr-missing",
                    "correlation_id": "corr-order-intent",
                    "order_id": ids["order_id"],
                    "created_at": now,
                    "updated_at": now,
                }
            )
            tx.insert_order(
                {
                    "order_id": ids["order_id"],
                    "idempotency_key": ids["idempotency_key"],
                    "run_id": ids["run_id"],
                    "pilot_id": business["pilot_id"],
                    "product_id": business["product_id"],
                    "kind": business["kind"],
                    "payload": business,
                    "created_at": now,
                    "updated_at": now,
                }
            )
        cp = self.open_control_plane()
        recovered = cp.recover_in_flight()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["status"], "failed")
        self.assertEqual(recovered[0]["reason"], "approval_invalid")
        self.assertEqual(self.factory.calls, [])
        self.assertEqual(self.factory.submit_attempts, [])
        self.assertEqual(cp.ledger_records()[0]["state"], "failed")


class OrderEdgeTests(_RuntimeHarness):
    def test_order_without_approval_is_blocked_even_when_policy_tier_is_act(self):
        cp = self.open_control_plane()
        result = cp.submit_pilot_order(order_request(pilot_id="pilot-no-approval"))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "approval_required")
        self.assertEqual(self.factory.calls, [])
        self.assertEqual(cp.ledger_records(), ())
        self.assertIsNotNone(result["order_id"])

    def test_expired_order_approval_is_blocked_before_factory(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        cp = self.open_control_plane()
        order = order_request(pilot_id="pilot-expired")
        self.approve(cp, "apr-expired-order", "submit_order", "pilot-expired", order, ttl=-5)
        result = cp.submit_pilot_order({**order, "approval_id": "apr-expired-order"})
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "approval_expired")
        self.assertEqual(self.factory.calls, [])
        self.assertEqual(cp.ledger_records(), ())

    def test_approval_for_another_order_payload_is_invalid(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        cp = self.open_control_plane()
        order = order_request(pilot_id="pilot-fernway")
        self.approve(cp, "apr-order-scope", "submit_order", "pilot-fernway", order)
        altered = {**order, "request_text": "Scope expanded to custom work.", "approval_id": "apr-order-scope"}
        result = cp.submit_pilot_order(altered)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "approval_invalid")
        self.assertEqual(self.factory.calls, [])

    def test_new_product_requires_world_and_sandbox_url(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        cp = self.open_control_plane()
        missing_world = order_request(pilot_id="pilot-missing-world")
        del missing_world["world"]
        with self.assertRaises(ValueError):
            cp.submit_pilot_order({**missing_world, "approval_id": "apr-x"})
        with self.assertRaises(ValueError):
            cp.submit_pilot_order(
                {
                    **order_request(
                        pilot_id="pilot-real-world",
                        mcp_url="https://customer.mcp.realcompany.com/mcp",
                    ),
                    "approval_id": "apr-x",
                }
            )
        self.assertEqual(self.factory.calls, [])

    def test_change_order_does_not_need_world_and_submits_product_id(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        order = order_request(
            pilot_id="pilot-copperleaf",
            kind="change",
            request_text="Add an approved change order to the test-world release.",
            client_name="Copperleaf Pantry",
        )
        cp = self.open_control_plane()
        self.approve(cp, "apr-change", "submit_order", "pilot-copperleaf", order)
        result = cp.submit_pilot_order({**order, "approval_id": "apr-change"})
        self.assertEqual(result["status"], "confirmed")
        submitted = self.factory.submitted[0]
        self.assertEqual(submitted["kind"], "change")
        self.assertEqual(submitted["product_id"], "delivery-harness")
        self.assertNotIn("approval_id", submitted)
        self.assertNotIn("world", submitted)
        self.assertIn("order_id", submitted)
        self.assertIn("run_id", submitted)

    def test_describe_contract_version_mismatch_fails_closed_without_submit(self):
        class WrongVersionFactory(FakeFactoryChannel):
            def describe(self):
                info = super().describe()
                info["contract_version"] = "2"
                return info

        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        self.factory = WrongVersionFactory()
        order = order_request(pilot_id="pilot-wrong-contract")
        cp = self.open_control_plane()
        self.approve(cp, "apr-wrong-contract", "submit_order", "pilot-wrong-contract", order)
        result = cp.submit_pilot_order({**order, "approval_id": "apr-wrong-contract"})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "factory_contract_error")
        self.assertEqual(self.factory.submit_attempts, [])
        self.assertEqual(self.factory.orders, {})
        self.assertEqual([call["method"] for call in self.factory.calls], ["describe"])
        ledger = cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "failed")

    def test_unknown_order_retry_that_is_rejected_is_failed_with_same_order_id(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        self.factory.submit_crash_once = "before_accept"
        order = order_request(pilot_id="pilot-retry-rejected")
        cp_first = self.open_control_plane()
        self.approve(cp_first, "apr-retry-rejected", "submit_order", "pilot-retry-rejected", order)
        with self.assertRaises(SimulatedCrash):
            cp_first.submit_pilot_order({**order, "approval_id": "apr-retry-rejected"})
        self.assertEqual(len(self.factory.submit_attempts), 1)

        self.factory.accept_next = False
        cp_after = self.open_control_plane()
        recovered = cp_after.recover_in_flight()
        self.assertEqual(len(recovered), 1)
        result = recovered[0]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "factory_rejected")
        self.assertFalse(result["live"])
        self.assertEqual(len(self.factory.submit_attempts), 2)
        self.assertEqual(
            self.factory.submit_attempts[0]["order_id"],
            self.factory.submit_attempts[1]["order_id"],
        )
        self.assertEqual(
            self.factory.submit_attempts[0]["run_id"],
            self.factory.submit_attempts[1]["run_id"],
        )
        self.assertEqual(self.factory.orders, {})
        ledger = cp_after.ledger_records()
        self.assertEqual(ledger[0]["state"], "failed")
        self.assertIsNone(ledger[0]["external_ref"])

    def test_recovery_does_not_resubmit_unknown_order_while_kill_switch_active(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        self.factory.submit_crash_once = "before_accept"
        order = order_request(pilot_id="pilot-killed-recovery")
        cp = self.open_control_plane()
        self.approve(cp, "apr-killed-recovery", "submit_order", "pilot-killed-recovery", order)
        with self.assertRaises(SimulatedCrash):
            cp.submit_pilot_order({**order, "approval_id": "apr-killed-recovery"})
        self.assertEqual(len(self.factory.submit_attempts), 1)

        cp.engage_kill_switch(actor_id=OWNER_ID, reason="operator safety drill")
        recovered = self.open_control_plane().recover_in_flight()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["status"], "uncertain")
        self.assertEqual(recovered[0]["reason"], "kill_switch_active")
        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertEqual(self.factory.orders, {})
        self.assertGreaterEqual(len(self.factory.status_attempts), 1)

    def test_refresh_unknown_order_raises_order_not_found(self):
        cp = self.open_control_plane()
        with self.assertRaises(OrderNotFound):
            cp.refresh_order_status("order-does-not-exist")
        self.assertEqual(self.factory.calls, [])

    def test_refresh_reports_failed_factory_state_without_changing_submission(self):
        self.policy = RecordingPolicy(tier="wait_for_approval", rule_ids=("R-06",))
        order = order_request(pilot_id="pilot-fernway")
        cp = self.open_control_plane()
        self.approve(cp, "apr-refresh-failed", "submit_order", "pilot-fernway", order)
        result = cp.submit_pilot_order({**order, "approval_id": "apr-refresh-failed"})
        self.assertEqual(result["status"], "confirmed")
        self.factory.set_status(result["order_id"], {"state": "failed", "note": "test-world failed"})
        refreshed = cp.refresh_order_status(result["order_id"])
        self.assertEqual(refreshed["status"], "confirmed")
        self.assertFalse(refreshed["live"])
        self.assertEqual(refreshed["factory_state"]["state"], "failed")
        self.assertEqual(len(self.factory.submit_attempts), 1)
        ledger = cp.ledger_records()
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["external_ref"], result["order_id"])


class FactoryAdapterUnitTests(unittest.TestCase):
    def test_adapter_verifies_contract_version(self):
        class WrongVersion:
            def describe(self):
                return {"contract_version": "2"}

            def submit_order(self, order):
                raise AssertionError("must not be called")

            def order_status(self, order_id):
                raise AssertionError("must not be called")

        adapter = FactoryContractV1Adapter(WrongVersion())
        with self.assertRaises(FactoryContractError):
            adapter.describe()

    def test_adapter_requires_all_three_methods(self):
        with self.assertRaises(TypeError):
            FactoryContractV1Adapter(object())

    def test_adapter_rejects_malformed_submit_and_forbidden_fields(self):
        channel = FakeFactoryChannel()
        adapter = FactoryContractV1Adapter(channel)
        base = {
            "order_id": "order-1",
            "run_id": "run-1",
            "kind": "new_product",
            "request_text": "Pilot request",
            "virtual_now": "2026-12-07T09:00:00Z",
            "world": {"mcp_url": "https://pilot.example/mcp"},
        }
        for bad in (
            {**base, "approval_id": "apr-1"},
            {**base, "world": {"mcp_url": "https://real.company.com/mcp"}},
            {**base, "kind": "change"},
            {**base, "kind": "cancel"},
            {**base, "order_id": ""},
            {**base, "world": None},
        ):
            with self.assertRaises(FactoryContractError):
                adapter.submit_order(bad)
        self.assertEqual(channel.calls, [])

        change = {k: v for k, v in base.items() if k != "world"}
        change["kind"] = "change"
        with self.assertRaises(FactoryContractError):
            adapter.submit_order(change)
        change["product_id"] = "delivery-harness"
        response = adapter.submit_order(change)
        self.assertTrue(response["accepted"])
        self.assertEqual(len(channel.submitted), 1)

        with self.assertRaises(FactoryContractError):
            adapter.submit_order({**base, "world": {"mcp_url": "https://user:pw@pilot.example/mcp"}})
        self.assertEqual(len(channel.calls), 1)

    def test_adapter_validates_order_status_response(self):
        class _ChannelStub:
            def describe(self):
                return {"contract_version": "1"}

            def submit_order(self, order):
                raise AssertionError("must not be called")

        class WrongId(_ChannelStub):
            def order_status(self, order_id):
                return {"order_id": "different-id", "state": "queued"}

        class BadState(_ChannelStub):
            def order_status(self, order_id):
                return {"order_id": order_id, "state": "surprise"}

        with self.assertRaises(FactoryContractError):
            FactoryContractV1Adapter(WrongId()).order_status("order-1")
        with self.assertRaises(FactoryContractError):
            FactoryContractV1Adapter(BadState()).order_status("order-1")
        with self.assertRaises(ValueError):
            FactoryContractV1Adapter(FakeFactoryChannel()).order_status("")


if __name__ == "__main__":
    unittest.main()
