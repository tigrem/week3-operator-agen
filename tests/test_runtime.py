"""Runtime execution, claims-before-dispatch and recovery tests for Step 6.

All external boundaries are in-memory fakes; the runtime uses deterministic
fake model/tool providers and a fixed clock. Assertions inspect durable state
(SQLite rows, ledger, orders, workflows, traces, audit, costs) and observable
side effects (transport/factory calls), not just returned dictionaries.
"""

from __future__ import annotations

import copy
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from operator_agent.claims import ClaimStore
from operator_agent.control_plane import ControlPlane
from operator_agent.executor import SharedExecutor
from operator_agent.identifiers import (
    message_idempotency_key,
    order_identifiers,
    payload_hash,
)
from operator_agent.policy import RegistryRulePolicy
from operator_agent.registry import load_registry
from operator_agent.runtime import (
    RunError,
    RuntimeRunner,
    RuntimeStore,
)
from operator_agent.runtime.providers import (
    FakeModelProvider,
    FakeToolProvider,
    ProviderError,
)
from operator_agent.store import ControlPlaneStore
from operator_agent.workflows import WorkflowManager, WorkflowStore
from tests.support import (
    FakeFactoryChannel,
    FakeMailTransport,
    FixedClock,
    SimulatedCrash,
)

T0 = datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone.utc)
OWNER = "owner-avery"


class Harness:
    """Bundle of real Step 6 components wired to fake external boundaries."""

    def __init__(
        self,
        *,
        state_dir: Path,
        registry,
        clock: FixedClock,
        transport: FakeMailTransport,
        factory: FakeFactoryChannel,
        policy,
        control_plane,
        claims: ClaimStore,
        workflow_store: WorkflowStore,
        runtime_store: RuntimeStore,
        runner: RuntimeRunner,
    ) -> None:
        self.state_dir = state_dir
        self.registry = registry
        self.clock = clock
        self.transport = transport
        self.factory = factory
        self.policy = policy
        self.cp = control_plane
        self.claims = claims
        self.workflow_store = workflow_store
        self.runtime_store = runtime_store
        self.runner = runner


def make_harness(
    state_dir: str | Path,
    *,
    clock: FixedClock,
    transport: FakeMailTransport,
    factory: FakeFactoryChannel,
    model_provider=None,
    tool_provider=None,
    policy=None,
) -> Harness:
    state_dir = Path(state_dir)
    registry = load_registry()
    selected_policy = policy or RegistryRulePolicy(registry)
    control_plane = ControlPlane(
        state_dir,
        owner_id=OWNER,
        clock=clock,
        mail_transport=transport,
        factory_channel=factory,
        policy=selected_policy,
        registry=registry,
    )
    claims = ClaimStore(state_dir, registry=registry, clock=clock)
    workflow_store = WorkflowStore(state_dir, clock=clock)
    runtime_store = RuntimeStore(state_dir, clock=clock)
    runner = RuntimeRunner(
        registry=registry,
        clock=clock,
        control_plane=control_plane,
        runtime_store=runtime_store,
        workflow_store=workflow_store,
        claim_store=claims,
        model_provider=model_provider,
        tool_provider=tool_provider,
    )
    return Harness(
        state_dir=state_dir,
        registry=registry,
        clock=clock,
        transport=transport,
        factory=factory,
        policy=selected_policy,
        control_plane=control_plane,
        claims=claims,
        workflow_store=workflow_store,
        runtime_store=runtime_store,
        runner=runner,
    )


def message_inputs(
    *,
    person_id: str = "person-elena",
    message_id: str = "msg-1",
    subject: str = "Hello",
    body: str = "Hello Elena, supported scope limits apply.",
    approval_id: str | None = "apr-1",
    **extra,
) -> dict:
    data = {
        "message_id": message_id,
        "person_id": person_id,
        "to": f"{person_id}@example.test",
        "subject": subject,
        "body": body,
        **extra,
    }
    if approval_id is not None:
        data["approval_id"] = approval_id
    return data


def approve_message(harness: Harness, inputs: dict, *, approval_id: str | None = None) -> str:
    if approval_id is not None:
        inputs["approval_id"] = approval_id
    aid = inputs["approval_id"]
    snapshot = {k: v for k, v in inputs.items() if k != "approval_id"}
    harness.cp.record_approval(
        aid,
        action="send_message",
        target=inputs["person_id"],
        payload=snapshot,
        expires_at=harness.clock() + timedelta(hours=1),
        approved_by=OWNER,
    )
    return aid


def order_inputs(
    *,
    pilot_id: str = "pilot-fernway",
    approval_id: str = "apr-order",
    capability: str = "pilot_order",
    **extra,
) -> dict:
    data = {
        "pilot_id": pilot_id,
        "client_name": "Fernway Outfitters",
        "request_text": "Refund desk pilot for the test world.",
        "virtual_now": "2026-12-07T09:00:00Z",
        "approval_id": approval_id,
    }
    if capability == "pilot_order":
        data["world"] = {"mcp_url": "https://fernway-test.example/mcp"}
    data.update(extra)
    return data


def approve_order(
    harness: Harness,
    inputs: dict,
    *,
    approval_id: str | None = None,
    product_id: str = "delivery-harness",
    capability: str = "pilot_order",
) -> str:
    if approval_id is not None:
        inputs["approval_id"] = approval_id
    kind = "new_product" if capability == "pilot_order" else "change"
    snapshot = {
        "pilot_id": inputs["pilot_id"],
        "product_id": product_id,
        "kind": kind,
        "request_text": inputs["request_text"],
        "virtual_now": inputs["virtual_now"],
        "client_name": inputs["client_name"],
    }
    if kind == "new_product":
        snapshot["world"] = copy.deepcopy(
            inputs.get("world") or {"mcp_url": "https://fernway-test.example/mcp"}
        )
    harness.cp.record_approval(
        inputs["approval_id"],
        action="submit_order",
        target=inputs["pilot_id"],
        payload=snapshot,
        expires_at=harness.clock() + timedelta(hours=1),
        approved_by=OWNER,
    )
    return inputs["approval_id"]


def db_rows(state_dir: Path, db_name: str, query: str, params=()):
    connection = sqlite3.connect(str(Path(state_dir) / db_name))
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(query, params).fetchall()]
    finally:
        connection.close()


class RuntimeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="trp2-runtime-")
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        self.clock = FixedClock(T0)
        self.transport = FakeMailTransport()
        self.factory = FakeFactoryChannel()
        self.model = FakeModelProvider()
        self.harness = self.open(
            model_provider=self.model,
            tool_provider=None,
        )

    def open(self, *, model_provider=None, tool_provider=None, policy=None) -> Harness:
        return make_harness(
            self.state_dir,
            clock=self.clock,
            transport=self.transport,
            factory=self.factory,
            model_provider=model_provider,
            tool_provider=tool_provider,
            policy=policy,
        )

    def restart(self, *, model_provider=None, tool_provider=None) -> Harness:
        return self.open(model_provider=model_provider, tool_provider=tool_provider)


class PlanningSeparationTests(RuntimeTestCase):
    def test_plan_is_side_effect_free_for_both_products(self):
        h = self.open(
            model_provider=FakeModelProvider(),
            tool_provider=FakeToolProvider(load_registry()),
        )
        message_plan = h.runner.plan(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
        )
        self.assertEqual(message_plan["plan_status"], "planned")
        self.assertEqual(message_plan["plan"]["offer_version"], "v2")
        self.assertEqual(message_plan["plan"]["price_usd"], 3200)
        self.assertEqual(
            message_plan["plan"]["claim_ids"],
            ["EH-01", "EH-02", "EH-04", "EH-06", "EH-09", "EH-11"],
        )
        self.assertEqual(
            message_plan["plan"]["context_manifest"]["recipe_id"],
            "recipe-outreach",
        )
        self.assertTrue(message_plan["plan"]["requires_owner_approval"])
        self.assertTrue(message_plan["plan"]["test_mode_only"])

        order_plan = h.runner.plan(
            agent_id="pilot-delivery",
            product_id="delivery-harness",
            capability="pilot_order",
            inputs={"pilot_id": "pilot-1", "client_name": "Fernway"},
        )
        self.assertEqual(order_plan["plan_status"], "planned")
        self.assertEqual(order_plan["plan"]["offer_version"], "v2")
        self.assertEqual(order_plan["plan"]["price_usd"], 3200)
        self.assertEqual(order_plan["plan"]["pilot_id"], "pilot-1")

        diagnostic_plan = h.runner.plan(
            agent_id="outreach",
            product_id="policy-fit-check",
            capability="diagnostic_plan",
            prospect_id="prospect-policy",
            inputs={"client_name": "Policy Client"},
        )
        self.assertEqual(diagnostic_plan["plan_status"], "planned")
        self.assertEqual(diagnostic_plan["plan"]["offer_version"], "v1")
        self.assertEqual(diagnostic_plan["plan"]["price_usd"], 1500)
        self.assertTrue(diagnostic_plan["plan"]["owner_run_only"])
        self.assertEqual(
            diagnostic_plan["plan"]["checklist"],
            ["prepare_checklist", "owner_review"],
        )

        # Planning never touches external effects, durable workflow/runtime
        # state, claims decisions, model or tool providers.
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.factory.calls, [])
        self.assertEqual(h.runtime_store.list_runs(), [])
        self.assertEqual(h.workflow_store.list_workflows(), [])
        self.assertEqual(h.claims.list_decisions(), [])
        h2 = self.open(
            model_provider=FakeModelProvider(),
            tool_provider=FakeToolProvider(load_registry()),
        )
        self.assertEqual(h2.runtime_store.list_runs(), [])

    def test_unknown_product_or_agent_plan_rejected(self):
        result = self.harness.runner.plan(
            agent_id="outreach",
            product_id="missing-product",
            capability="first_touch",
            prospect_id="person-elena",
        )
        self.assertEqual(result["plan_status"], "rejected")
        self.assertEqual(result["reason"], "unknown_product")
        result = self.harness.runner.plan(
            agent_id="ghost",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
        )
        self.assertEqual(result["plan_status"], "rejected")
        self.assertEqual(result["reason"], "unknown_agent")

    def test_executor_is_registry_driven_with_no_product_branching(self):
        registry = load_registry()
        executor = SharedExecutor(registry=registry)
        self.assertEqual(
            executor.supported_capabilities,
            ("change_order", "diagnostic_plan", "pilot_order"),
        )
        result = executor.execute(
            "policy-fit-check",
            "diagnostic_plan",
            {"prospect_id": "p-1", "client_name": "Client"},
        )
        self.assertEqual(result.status, "planned")
        self.assertEqual(result.product_id, "policy-fit-check")


class MessageExecutionTests(RuntimeTestCase):
    def test_unapproved_message_is_blocked_and_audited(self):
        h = self.open(
            model_provider=self.model,
            tool_provider=FakeToolProvider(load_registry()),
        )
        inputs = message_inputs(approval_id=None)
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-unapproved",
            correlation_id="corr-unapproved",
            step_cost_usd=0.05,
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "approval_required")
        self.assertEqual(result.workflow_state, "failed")
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.transport.sent, [])
        self.assertEqual(h.factory.calls, [])
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.model.calls[0]["capability"], "first_touch")
        self.assertIn("EH-01", self.model.calls[0]["claim_ids"])
        self.assertTrue(self.model.calls[0]["claim_statements"])

        # Persisted runtime run/trace/audit/cost state.
        runs = h.runtime_store.list_runs()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "blocked")
        self.assertEqual(runs[0]["reason"], "approval_required")
        events = [event["event"] for event in h.runtime_store.get_trace("run-unapproved")]
        for expected in (
            "run_started",
            "tool_read_completed",
            "plan_completed",
            "model_draft_completed",
            "claims_validated",
            "workflow_created",
            "message_intent_prepared",
            "control_plane_outcome",
            "message_outcome",
        ):
            self.assertIn(expected, events)
        self.assertTrue(any(event["event"] == "run_blocked" for event in h.runtime_store.list_audit()))
        self.assertEqual(
            h.runtime_store.cost_total("outreach", "2026-12-07"), 0.05
        )

        # Control-plane policy decision and blocked audit persisted; no ledger
        # intent exists for a blocked action.
        decisions = h.cp._store.list_policy_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["tier"], "wait_for_approval")
        self.assertTrue(decisions[0]["allowed"])
        self.assertEqual(
            set(decisions[0]["rule_ids"]),
            {f"R-{i:02d}" for i in range(1, 16)},
        )
        audits = h.cp.audit_records()
        blocked = [row for row in audits if row["event"] == "action_blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason"], "approval_required")
        self.assertEqual(h.cp.ledger_records(), ())
        wf = h.workflow_store.get_workflow("wf-run-unapproved")
        self.assertEqual(wf["state"], "failed")
        steps = {step["step_id"]: step for step in wf["steps"]}
        self.assertEqual(steps["prepare"]["status"], "completed")
        self.assertEqual(steps["act"]["status"], "failed")
        self.assertFalse(
            h.workflow_store.get_step("wf-run-unapproved", "act")["result"]["resend"]
        )
        runtime_audit = h.runtime_store.list_audit()
        self.assertTrue(any(row["event"] == "run_blocked" for row in runtime_audit))
        self.assertTrue(
            any(row["event"] == "run_blocked" and row["run_id"] == "run-unapproved" for row in runtime_audit)
        )

    def test_approved_message_dispatches_once_and_persists_trace_cost_and_workflow(self):
        h = self.open(
            model_provider=self.model,
            tool_provider=FakeToolProvider(load_registry()),
        )
        inputs = message_inputs(approval_id="apr-msg-1", subject="Hello from test", body="Explicit approved body.")
        approve_message(h, inputs, approval_id="apr-msg-1")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-msg-1",
            correlation_id="corr-msg-1",
            step_cost_usd=0.05,
        )
        self.assertEqual(result.status, "completed")
        self.assertIsNone(result.reason)
        self.assertEqual(result.workflow_state, "completed")
        self.assertEqual(result.outcome["status"], "confirmed")
        self.assertEqual(result.outcome["action"], "send_message")
        self.assertEqual(result.policy_context["offer_version"], "v2")
        self.assertEqual(result.policy_context["price_usd"], 3200)

        self.assertEqual(len(h.transport.calls), 1)
        self.assertEqual(len(h.transport.sent), 1)
        sent = h.transport.sent[0]["request"]
        self.assertEqual(sent["message_id"], "msg-1")
        self.assertEqual(sent["person_id"], "person-elena")
        self.assertEqual(sent["to"], "person-elena@example.test")
        self.assertEqual(sent["subject"], "Hello from test")
        self.assertEqual(sent["body"], "Explicit approved body.")
        self.assertEqual(sent["idempotency_key"], message_idempotency_key("msg-1"))
        # Explicit caller fields win over the deterministic model draft.
        self.assertEqual(self.model.calls[0]["subject"], "Hello from test")
        self.assertEqual(self.model.calls[0]["body"], "Explicit approved body.")

        ledger = h.cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["external_ref"], "mail-1")
        self.assertEqual(ledger[0]["policy_decision"]["tier"], "wait_for_approval")
        self.assertEqual(ledger[0]["attempts"], 1)

        # Workflow checkpoints persisted and verifiable across a new store.
        wf = h.workflow_store.get_workflow("wf-run-msg-1")
        self.assertEqual(wf["state"], "completed")
        self.assertTrue(all(step["status"] == "completed" for step in wf["steps"]))
        checkpoints = WorkflowStore(self.state_dir, clock=self.clock).list_checkpoints(
            "wf-run-msg-1"
        )
        self.assertEqual([item["step_id"] for item in checkpoints], ["prepare", "act", "record"])
        for checkpoint in checkpoints:
            h.workflow_store.get_checkpoint("wf-run-msg-1", checkpoint["seq"])

        # Claims decisions recorded for the run correlation.
        claim_decisions = h.claims.list_decisions(correlation_id="corr-msg-1")
        self.assertEqual(len(claim_decisions), 6)
        self.assertTrue(all(row["outcome"] == "supported" for row in claim_decisions))
        self.assertTrue(all(row["action"] == "send_message" for row in claim_decisions))
        self.assertTrue(all(row["target"] == "person-elena" for row in claim_decisions))

        # Trace, audit, cost and run rows inspected on a fresh SQLite connection.
        run_rows = db_rows(
            self.state_dir,
            "runtime.sqlite3",
            "SELECT * FROM runtime_runs WHERE run_id = ?",
            ("run-msg-1",),
        )
        self.assertEqual(run_rows[0]["status"], "completed")
        trace_rows = db_rows(
            self.state_dir,
            "runtime.sqlite3",
            "SELECT event FROM runtime_trace WHERE run_id = ? ORDER BY seq",
            ("run-msg-1",),
        )
        trace_events = [row["event"] for row in trace_rows]
        for expected in (
            "run_started",
            "tool_read_completed",
            "plan_completed",
            "model_draft_completed",
            "claims_validated",
            "workflow_created",
            "message_intent_prepared",
            "control_plane_outcome",
            "message_outcome",
        ):
            self.assertIn(expected, trace_events)
        cost_rows = db_rows(self.state_dir, "runtime.sqlite3", "SELECT * FROM runtime_costs")
        self.assertEqual(len(cost_rows), 1)
        self.assertEqual(cost_rows[0]["simulated_cost_usd"], 0.05)
        audit_rows = db_rows(
            self.state_dir, "runtime.sqlite3", "SELECT * FROM runtime_audit WHERE run_id = ?", ("run-msg-1",)
        )
        self.assertTrue(any(row["event"] == "run_completed" for row in audit_rows))
        wf_audit = db_rows(self.state_dir, "workflows.sqlite3", "SELECT event FROM workflow_audit")
        self.assertTrue(any(row["event"] == "checkpoint_saved" for row in wf_audit))

    def test_message_without_supplied_fields_uses_deterministic_model_draft(self):
        h = self.open(model_provider=self.model)
        registry = load_registry()
        product = registry.product("delivery-harness").to_dict()
        claim_statements = [claim["statement"] for claim in product["claims"]]
        expected_subject = f"A test-mode pilot for {product['name']}"
        lines = [
            "Hello person-elena,",
            "",
            f"I am writing about the {product['name']} test-mode scope.",
        ]
        if claim_statements:
            lines.append("Supported scope: " + " ".join(claim_statements))
        lines.append(
            "This is a synthetic test-mode message; limits apply and no production "
            "outcome is claimed."
        )
        expected_body = "\n".join(lines)
        full_inputs = message_inputs(
            approval_id="apr-draft",
            subject=expected_subject,
            body=expected_body,
        )
        # The owner approves the exact final subject/body that the
        # deterministic model draft will produce, while the caller omits
        # both fields so the model must fill them.
        approve_message(h, full_inputs, approval_id="apr-draft")
        inputs = message_inputs(approval_id="apr-draft")
        inputs.pop("subject")
        inputs.pop("body")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-draft",
            correlation_id="corr-draft",
        )
        self.assertEqual(result.status, "completed", result.to_dict())
        self.assertEqual(len(self.model.calls), 1)
        sent = self.transport.sent[0]["request"]
        self.assertEqual(sent["subject"], expected_subject)
        self.assertEqual(sent["body"], expected_body)

    def test_explicit_subject_and_body_still_win_over_model_draft(self):
        inputs = message_inputs(approval_id="apr-explicit", subject="Caller subject", body="Caller body")
        approve_message(self.harness, inputs, approval_id="apr-explicit")
        result = self.harness.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-explicit",
            correlation_id="corr-explicit",
        )
        self.assertEqual(result.status, "completed", result.to_dict())
        sent = self.transport.sent[0]["request"]
        self.assertEqual(sent["subject"], "Caller subject")
        self.assertEqual(sent["body"], "Caller body")
        draft_event = next(
            event
            for event in result.trace
            if event["event"] == "model_draft_completed"
        )
        self.assertEqual(draft_event["details"]["simulated_cost_usd"], 0.0)

    def test_approval_body_binding_mismatch_is_blocked_and_approval_unconsumed(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(approval_id="apr-bind", body="Approved body")
        approve_message(h, inputs, approval_id="apr-bind")
        inputs["body"] = "Changed after approval"
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-bind",
            correlation_id="corr-bind",
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "approval_invalid")
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.transport.sent, [])
        self.assertEqual(h.cp.ledger_records(), ())
        approval = h.cp._store.get_approval("apr-bind")
        self.assertIsNone(approval["consumed_by_key"])
        blocked = [row for row in h.cp.audit_records() if row["event"] == "action_blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason"], "approval_invalid")
        wf = h.workflow_store.get_workflow("wf-run-bind")
        self.assertEqual(wf["state"], "failed")

    def test_expired_and_reused_approvals_are_rejected(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(approval_id="apr-exp", message_id="msg-exp")
        # Record approval already expired.
        snapshot = {k: v for k, v in inputs.items() if k != "approval_id"}
        h.cp.record_approval(
            "apr-exp",
            action="send_message",
            target="person-elena",
            payload=snapshot,
            expires_at=self.clock() - timedelta(seconds=1),
            approved_by=OWNER,
        )
        expired = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-exp",
            correlation_id="corr-exp",
        )
        self.assertEqual(expired.status, "blocked")
        self.assertEqual(expired.reason, "approval_expired")
        self.assertEqual(h.transport.calls, [])

        # Reusing a consumed approval for a different message is rejected.
        inputs2 = message_inputs(approval_id="apr-once", message_id="msg-once")
        approve_message(h, inputs2, approval_id="apr-once")
        first = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs2,
            run_id="run-once-1",
            correlation_id="corr-once-1",
        )
        self.assertEqual(first.status, "completed", first.to_dict())
        inputs3 = message_inputs(approval_id="apr-once", message_id="msg-once-2", person_id="person-dylan")
        reuse = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-dylan",
            inputs=inputs3,
            run_id="run-once-2",
            correlation_id="corr-once-2",
        )
        self.assertEqual(reuse.status, "blocked")
        self.assertEqual(reuse.reason, "approval_invalid")
        self.assertEqual(len(h.transport.sent), 1)

    def test_stale_offer_version_and_stale_price_are_blocked_by_policy(self):
        h = self.open(model_provider=self.model)
        for suffix, context, fragment in (
            ("version", {"offer_version": "v1", "price_usd": 2500}, "stale_offer_version"),
            ("price", {"offer_version": "v2", "price_usd": 2500}, "stale_price"),
            (
                "discount",
                {"quotes_discount": True},
                "discount_requires_owner_approval",
            ),
        ):
            inputs = message_inputs(approval_id=f"apr-{suffix}", message_id=f"msg-{suffix}")
            approve_message(h, inputs, approval_id=f"apr-{suffix}")
            result = h.runner.run(
                agent_id="outreach",
                product_id="delivery-harness",
                capability="first_touch",
                prospect_id="person-elena",
                inputs=inputs,
                run_id=f"run-{suffix}",
                correlation_id=f"corr-{suffix}",
                policy_context=context,
            )
            self.assertEqual(result.status, "blocked", result.to_dict())
            self.assertEqual(result.reason, "policy_never")
            self.assertEqual(h.transport.calls, [])
            decisions = [
                row
                for row in h.cp._store.list_policy_decisions()
                if row.get("target") == "person-elena"
            ]
            # Policy-blocked attempts persist a never decision with R-05.
            self.assertTrue(
                any("R-05" in row["rule_ids"] and row["tier"] == "never" for row in decisions)
            )
        self.assertEqual(h.transport.sent, [])

    def test_forbidden_claim_phrase_and_non_synthetic_recipient_blocked(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(
            approval_id="apr-phrase",
            message_id="msg-phrase",
            body="We offer guaranteed results for every desk.",
        )
        approve_message(h, inputs, approval_id="apr-phrase")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-phrase",
            correlation_id="corr-phrase",
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "policy_never")
        self.assertEqual(h.transport.calls, [])

        # Non-synthetic recipient domain is rejected by control-plane request
        # validation before policy; the runner converts it to a blocked
        # invalid_request rather than crashing.
        inputs2 = message_inputs(
            approval_id="apr-domain",
            message_id="msg-domain",
            person_id="person-dylan",
            to="buyer@real-company.com",
        )
        approve_message(h, inputs2, approval_id="apr-domain")
        result2 = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-dylan",
            inputs=inputs2,
            run_id="run-domain",
            correlation_id="corr-domain",
        )
        self.assertEqual(result2.status, "blocked")
        self.assertEqual(result2.reason, "invalid_request")
        self.assertEqual(h.transport.calls, [])

    def test_invalid_control_plane_order_world_and_malformed_claim_inputs_fail_closed(self):
        h = self.open(model_provider=self.model)
        bad_order = order_inputs(world="not-a-mapping")
        result = h.runner.run(
            agent_id="pilot-delivery",
            product_id="delivery-harness",
            capability="pilot_order",
            inputs=bad_order,
            run_id="run-bad-world",
            correlation_id="corr-bad-world",
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "invalid_world")
        self.assertEqual(h.factory.calls, [])
        self.assertEqual(h.factory.submit_attempts, [])

        bad_ctx = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=message_inputs(approval_id="apr-ctx", message_id="msg-ctx"),
            run_id="run-bad-ctx",
            correlation_id="corr-bad-ctx",
            policy_context={"claim_ids": "EH-01"},
        )
        self.assertEqual(bad_ctx.status, "blocked")
        self.assertEqual(bad_ctx.reason, "claims_invalid")
        self.assertEqual(h.transport.calls, [])

        malformed = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=message_inputs(approval_id="apr-ctx2", message_id="msg-ctx2"),
            run_id="run-bad-ctx2",
            correlation_id="corr-bad-ctx2",
            policy_context={"offer_version": "v2", "claim_ids": ["EH-01"], "limits_stated": "yes"},
        )
        # limits_stated malformed is caught by the policy as never, not crash.
        self.assertEqual(malformed.status, "blocked")
        self.assertEqual(malformed.reason, "policy_never")

    def test_model_error_and_consequential_tool_rejection(self):
        failing_model = FakeModelProvider(fail_with="synthetic failure")
        h = self.open(model_provider=failing_model)
        inputs = message_inputs(approval_id="apr-fail", message_id="msg-fail")
        approve_message(h, inputs, approval_id="apr-fail")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-model-fail",
            correlation_id="corr-model-fail",
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "model_error")
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.workflow_store.list_workflows(), [])
        self.assertTrue(
            any(event["event"] == "model_failed" for event in result.trace)
        )

        tool = FakeToolProvider(load_registry())
        with self.assertRaises(ProviderError):
            tool.call("send_message", {"to": "x@example.test"})
        with self.assertRaises(ValueError):
            FakeModelProvider(simulated_cost_usd=-1)


class CostBudgetTests(RuntimeTestCase):
    def test_step_cost_cap_blocks_second_run_before_model_call(self):
        h = self.open(model_provider=self.model)
        first_inputs = message_inputs(approval_id="apr-cost-1", message_id="msg-cost-1")
        approve_message(h, first_inputs, approval_id="apr-cost-1")
        first = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=first_inputs,
            run_id="run-cost-1",
            correlation_id="corr-cost-1",
            step_cost_usd=0.2,
        )
        self.assertEqual(first.status, "completed")
        self.assertEqual(h.runtime_store.cost_total("outreach", "2026-12-07"), 0.2)
        self.assertEqual(len(self.model.calls), 1)

        second_inputs = message_inputs(
            approval_id="apr-cost-2", message_id="msg-cost-2", person_id="person-dylan"
        )
        approve_message(h, second_inputs, approval_id="apr-cost-2")
        second = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-dylan",
            inputs=second_inputs,
            run_id="run-cost-2",
            correlation_id="corr-cost-2",
            step_cost_usd=0.2,
        )
        self.assertEqual(second.status, "blocked")
        self.assertEqual(second.reason, "budget_exceeded")
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(len(h.transport.sent), 1)
        self.assertEqual(h.runtime_store.cost_total("outreach", "2026-12-07"), 0.2)
        self.assertEqual(h.workflow_store.list_workflows()[0]["workflow_id"], "wf-run-cost-1")
        self.assertTrue(any(row["event"] == "budget_blocked" for row in second.trace))
        audit = h.runtime_store.list_audit()
        self.assertTrue(
            any(
                row["event"] == "run_blocked"
                and row["run_id"] == "run-cost-2"
                and row["details"]["reason"] == "budget_exceeded"
                for row in audit
            )
        )

    def test_model_simulated_cost_is_prechecked_before_model_call(self):
        costly_model = FakeModelProvider(simulated_cost_usd=0.25)
        h = self.open(model_provider=costly_model)
        inputs = message_inputs(approval_id="apr-costly", message_id="msg-costly")
        approve_message(h, inputs, approval_id="apr-costly")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-costly",
            correlation_id="corr-costly",
            step_cost_usd=0.1,
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "budget_exceeded")
        self.assertEqual(costly_model.calls, [])
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.runtime_store.cost_total("outreach", "2026-12-07"), 0.0)

    def test_model_returned_simulated_cost_is_charged_against_cap(self):
        h = self.open(model_provider=FakeModelProvider(simulated_cost_usd=0.05))
        inputs = message_inputs(approval_id="apr-model-cost", message_id="msg-model-cost")
        approve_message(h, inputs, approval_id="apr-model-cost")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-model-cost",
            correlation_id="corr-model-cost",
            step_cost_usd=0.05,
        )
        self.assertEqual(result.status, "completed", result.to_dict())
        self.assertEqual(h.runtime_store.cost_total("outreach", "2026-12-07"), 0.1)

    def test_invalid_cost_inputs_raise_run_error(self):
        for value in (-1, True, float("nan"), "0.1"):
            with self.assertRaises(RunError):
                self.harness.runner.run(
                    agent_id="outreach",
                    product_id="delivery-harness",
                    capability="first_touch",
                    prospect_id="person-elena",
                    step_cost_usd=value,
                )


class ControlRaceTests(RuntimeTestCase):
    class RacingPolicy:
        def __init__(self, inner, harness, mode: str) -> None:
            self.inner = inner
            self.harness = harness
            self.mode = mode
            self.armed = True

        def evaluate(self, action):
            result = self.inner.evaluate(action)
            if self.armed:
                self.armed = False
                if self.mode == "optout":
                    self.harness.cp.record_opt_out(
                        "person-elena",
                        source="inbound-email:race",
                        occurred_at=self.harness.clock(),
                    )
                else:
                    self.harness.cp.engage_kill_switch(
                        actor_id=OWNER, reason="owner kill switch during evaluation"
                    )
            return result

    def run_race(self, mode: str):
        h = self.open(model_provider=self.model)
        h.cp._policy = self.RacingPolicy(h.cp._policy, h, mode)
        inputs = message_inputs(approval_id=f"apr-race-{mode}", message_id=f"msg-race-{mode}")
        approve_message(h, inputs, approval_id=f"apr-race-{mode}")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id=f"run-race-{mode}",
            correlation_id=f"corr-race-{mode}",
        )
        return h, result

    def test_opt_out_race_after_policy_evaluation_blocks_send(self):
        h, result = self.run_race("optout")
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "opted_out")
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.transport.sent, [])
        self.assertEqual(h.cp.ledger_records(), ())
        blocked = [row for row in h.cp.audit_records() if row["event"] == "action_blocked"]
        self.assertEqual(blocked[-1]["reason"], "opted_out")
        approval = h.cp._store.get_approval("apr-race-optout")
        self.assertIsNone(approval["consumed_by_key"])
        self.assertEqual(h.workflow_store.get_workflow("wf-run-race-optout")["state"], "failed")

    def test_kill_switch_race_after_policy_evaluation_blocks_send(self):
        h, result = self.run_race("kill")
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "kill_switch_active")
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.cp.ledger_records(), ())
        blocked = [row for row in h.cp.audit_records() if row["event"] == "action_blocked"]
        self.assertEqual(blocked[-1]["reason"], "kill_switch_active")
        self.assertTrue(h.cp._store.kill_switch_active())

    def test_opt_out_and_kill_switch_before_run_prevent_all_effects(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(approval_id="apr-pre-opt", message_id="msg-pre-opt")
        approve_message(h, inputs, approval_id="apr-pre-opt")
        h.cp.record_opt_out("person-elena", source="inbound", occurred_at=self.clock())
        opted = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-pre-opt",
            correlation_id="corr-pre-opt",
        )
        self.assertEqual(opted.status, "blocked")
        self.assertEqual(opted.reason, "policy_never")
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(len(self.model.calls), 1)

        model_before = len(self.model.calls)
        h.cp.engage_kill_switch(actor_id=OWNER, reason="pre-run kill")
        inputs2 = message_inputs(approval_id="apr-pre-kill", message_id="msg-pre-kill")
        approve_message(h, inputs2, approval_id="apr-pre-kill")
        killed = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs2,
            run_id="run-pre-kill",
            correlation_id="corr-pre-kill",
        )
        self.assertEqual(killed.status, "blocked")
        self.assertEqual(killed.reason, "kill_switch_active")
        self.assertEqual(len(self.model.calls), model_before)
        self.assertEqual(h.transport.calls, [])
        self.assertNotIn(
            "wf-run-pre-kill",
            [wf["workflow_id"] for wf in h.workflow_store.list_workflows()],
        )
        self.assertTrue(any(event["event"] == "kill_switch_blocked" for event in killed.trace))


class ClaimsBeforeExecutionTests(RuntimeTestCase):
    def test_stale_expired_claim_blocks_message_before_dispatch(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(
            approval_id="apr-stale-claim", message_id="msg-stale-claim"
        )
        approve_message(h, inputs, approval_id="apr-stale-claim")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-stale-claim",
            correlation_id="corr-stale-claim",
            policy_context={"claim_ids": ["delivery-harness:price:v1"]},
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "claims_invalid")
        self.assertEqual(result.outcome["reason"], "claims_invalid")
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.transport.sent, [])
        self.assertEqual(h.workflow_store.list_workflows(), [])
        self.assertEqual(h.cp.ledger_records(), ())
        decisions = h.claims.list_decisions(correlation_id="corr-stale-claim")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["claim_id"], "delivery-harness:price:v1")
        self.assertEqual(decisions[0]["reason"], "expired")
        self.assertTrue(any(event["event"] == "claims_blocked" for event in result.trace))

    def test_unknown_superseded_conflicting_and_scope_mismatch_claims_blocked(self):
        # Each case starts from a fresh directory so registry claims are seeded
        # cleanly.
        cases = [
            ("unknown", ["NOPE"], "unknown_claim"),
            ("malformed", "EH-01", None),
        ]
        for mode, claim_ids, reason in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(
                prefix="trp2-claims-block-"
            ) as tmp:
                clock = FixedClock(T0)
                transport = FakeMailTransport()
                factory = FakeFactoryChannel()
                model = FakeModelProvider()
                h = make_harness(tmp, clock=clock, transport=transport, factory=factory, model_provider=model)
                inputs = message_inputs(approval_id=f"apr-{mode}", message_id=f"msg-{mode}")
                approve_message(h, inputs, approval_id=f"apr-{mode}")
                result = h.runner.run(
                    agent_id="outreach",
                    product_id="delivery-harness",
                    capability="first_touch",
                    prospect_id="person-elena",
                    inputs=inputs,
                    run_id=f"run-{mode}",
                    correlation_id=f"corr-{mode}",
                    policy_context={"claim_ids": claim_ids},
                )
                self.assertEqual(result.status, "blocked")
                self.assertEqual(result.reason, "claims_invalid")
                self.assertEqual(transport.calls, [])
                self.assertEqual(h.workflow_store.list_workflows(), [])
                if reason is not None:
                    decisions = h.claims.list_decisions(correlation_id=f"corr-{mode}")
                    self.assertEqual(decisions[0]["reason"], reason)

        with tempfile.TemporaryDirectory(prefix="trp2-claims-block-") as tmp:
            clock = FixedClock(T0)
            transport = FakeMailTransport()
            factory = FakeFactoryChannel()
            h = make_harness(tmp, clock=clock, transport=transport, factory=factory, model_provider=FakeModelProvider())
            # Supersede a seeded registry claim -> rejected as superseded.
            h.claims.supersede_claim(
                "delivery-harness:EH-01",
                new_claim_id="delivery-harness:EH-01:new",
                new_statement="Replacement statement",
                new_source_version="1.0.1",
                evidence={"evidence_ref": "owner-decision:supersede", "source_type": "owner_decision"},
            )
            # Equal-precedence conflicting owner claims -> rejected as conflicting.
            h.claims.record_claim(
                "conflict-a",
                claim_key="capability:conflict",
                claim_type="capability",
                statement="Conflict A",
                scope="product",
                product_id="delivery-harness",
                source="owner",
                source_version="1.0.0",
                evidence={"evidence_ref": "owner-decision:a", "source_type": "owner_decision"},
                observed_at=T0,
                confidence=0.8,
            )
            h.claims.record_claim(
                "conflict-b",
                claim_key="capability:conflict",
                claim_type="capability",
                statement="Conflict B",
                scope="product",
                product_id="delivery-harness",
                source="owner",
                source_version="1.0.0",
                evidence={"evidence_ref": "owner-decision:b", "source_type": "owner_decision"},
                observed_at=T0,
                confidence=0.8,
            )
            # Product-scoped claim belonging to another product -> scope mismatch.
            h.claims.record_claim(
                "policy-scoped-claim",
                claim_key="capability:policy-scoped",
                claim_type="capability",
                statement="Policy fit scoped claim",
                scope="product",
                product_id="policy-fit-check",
                source="owner",
                source_version="1.0.0",
                evidence={"evidence_ref": "owner-decision:scope", "source_type": "owner_decision"},
                observed_at=T0,
                confidence=0.8,
            )
            cases = [
                ("delivery-harness", "EH-01", "superseded", "outreach", "first_touch"),
                ("delivery-harness", "conflict-a", "conflicting", "outreach", "first_touch"),
                ("delivery-harness", "policy-scoped-claim", "scope_mismatch", "outreach", "first_touch"),
            ]
            for product_id, claim_id, expected_reason, agent_id, capability in cases:
                with self.subTest(claim=claim_id):
                    person = "person-elena" if product_id == "delivery-harness" else "person-dylan"
                    message_id = f"msg-{claim_id}"
                    aid = f"apr-{claim_id}"
                    inputs = message_inputs(
                        approval_id=aid, message_id=message_id, person_id=person
                    )
                    approve_message(h, inputs, approval_id=aid)
                    result = h.runner.run(
                        agent_id=agent_id,
                        product_id=product_id,
                        capability=capability,
                        prospect_id=person,
                        inputs=inputs,
                        run_id=f"run-{claim_id}",
                        correlation_id=f"corr-{claim_id}",
                        policy_context={"claim_ids": [claim_id]},
                    )
                    self.assertEqual(result.status, "blocked")
                    self.assertEqual(result.reason, "claims_invalid")
                    decisions = h.claims.list_decisions(correlation_id=f"corr-{claim_id}")
                    self.assertTrue(decisions)
                    self.assertIn(expected_reason, {d["reason"] for d in decisions})
            self.assertEqual(transport.calls, [])

    def test_claims_validated_before_pilot_order_dispatch(self):
        h = self.open(model_provider=self.model)
        inputs = order_inputs(approval_id="apr-order-stale")
        approve_order(h, inputs, approval_id="apr-order-stale")
        result = h.runner.run(
            agent_id="pilot-delivery",
            product_id="delivery-harness",
            capability="pilot_order",
            inputs=inputs,
            run_id="run-order-stale",
            correlation_id="corr-order-stale",
            policy_context={"claim_ids": ["delivery-harness:price:v1"]},
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "claims_invalid")
        self.assertEqual(h.factory.calls, [])
        self.assertEqual(h.factory.submit_attempts, [])
        self.assertEqual(h.factory.orders, {})
        self.assertEqual(h.cp.ledger_records(), ())
        self.assertEqual(h.workflow_store.list_workflows(), [])
        decisions = h.claims.list_decisions(correlation_id="corr-order-stale")
        self.assertEqual(decisions[0]["action"], "submit_order")
        self.assertEqual(decisions[0]["reason"], "expired")

    def test_runner_auto_seeds_claims_index(self):
        with tempfile.TemporaryDirectory(prefix="trp2-claims-autoseed-") as tmp:
            clock = FixedClock(T0)
            transport = FakeMailTransport()
            factory = FakeFactoryChannel()
            registry = load_registry()
            policy = RegistryRulePolicy(registry)
            cp = ControlPlane(
                tmp,
                owner_id=OWNER,
                clock=clock,
                mail_transport=transport,
                factory_channel=factory,
                policy=policy,
                registry=registry,
            )
            claims = ClaimStore(tmp, registry=registry, clock=clock)
            self.assertEqual(claims.list_claims(), [])
            runner = RuntimeRunner(
                registry=registry,
                clock=clock,
                control_plane=cp,
                runtime_store=RuntimeStore(tmp, clock=clock),
                workflow_store=WorkflowStore(tmp, clock=clock),
                claim_store=claims,
            )
            self.assertGreater(len(claims.list_claims()), 0)
            ids = {claim["claim_id"] for claim in claims.list_claims()}
            self.assertIn("delivery-harness:EH-01", ids)
            self.assertIn("policy-fit-check:PC-01", ids)
            self.assertIn("delivery-harness:price:v2", ids)
            self.assertIsNotNone(runner)


class OrderAndProductExecutionTests(RuntimeTestCase):
    def test_delivery_harness_pilot_order_through_runner(self):
        h = self.open(model_provider=self.model)
        inputs = order_inputs(approval_id="apr-pilot-1", pilot_id="pilot-1")
        approve_order(h, inputs, approval_id="apr-pilot-1")
        result = h.runner.run(
            agent_id="pilot-delivery",
            product_id="delivery-harness",
            capability="pilot_order",
            inputs=inputs,
            run_id="run-pilot-1",
            correlation_id="corr-pilot-1",
            step_cost_usd=0.01,
        )
        self.assertEqual(result.status, "completed", result.to_dict())
        self.assertEqual(result.outcome["status"], "confirmed")
        self.assertEqual(result.outcome["action"], "submit_order")
        self.assertEqual(result.workflow_state, "completed")
        self.assertEqual(len(h.factory.submit_attempts), 1)
        self.assertEqual(len(h.factory.submitted), 1)
        self.assertEqual(len(h.factory.orders), 1)
        submitted = h.factory.submitted[0]
        self.assertEqual(submitted["product_id"], "delivery-harness")
        self.assertEqual(submitted["kind"], "new_product")
        self.assertEqual(submitted["world"], {"mcp_url": "https://fernway-test.example/mcp"})
        expected_key = order_identifiers(
            pilot_id="pilot-1",
            product_id="delivery-harness",
            kind="new_product",
            approval_id="apr-pilot-1",
        )["idempotency_key"]
        self.assertEqual(result.outcome["idempotency_key"], expected_key)
        ledger = h.cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["action"], "submit_order")
        self.assertEqual(ledger[0]["policy_decision"]["tier"], "wait_for_approval")
        self.assertIn("R-06", ledger[0]["policy_decision"]["rule_ids"])
        order = h.cp._store.get_order(result.outcome["order_id"])
        self.assertEqual(order["submission_state"], "confirmed")
        self.assertEqual(order["factory_state"]["state"], "queued")
        wf = h.workflow_store.get_workflow("wf-run-pilot-1")
        self.assertEqual(wf["state"], "completed")
        steps = {step["step_id"]: step for step in wf["steps"]}
        self.assertEqual(steps["act"]["spec"]["idempotency_key"], expected_key)
        events = [event["event"] for event in result.trace]
        self.assertIn("order_intent_prepared", events)
        self.assertIn("order_outcome", events)
        self.assertTrue(
            any(row["event"] == "run_completed" for row in h.runtime_store.list_audit())
        )
        claim_decisions = h.claims.list_decisions(correlation_id="corr-pilot-1")
        self.assertEqual(len(claim_decisions), 6)
        self.assertTrue(all(row["action"] == "submit_order" for row in claim_decisions))
        self.assertTrue(all(row["outcome"] == "supported" for row in claim_decisions))

    def test_policy_fit_check_diagnostic_plan_through_same_runner(self):
        h = self.open(model_provider=self.model)
        result = h.runner.run(
            agent_id="outreach",
            product_id="policy-fit-check",
            capability="diagnostic_plan",
            prospect_id="prospect-policy",
            inputs={"client_name": "Policy Client"},
            run_id="run-diagnostic-1",
            correlation_id="corr-diagnostic-1",
            step_cost_usd=0.01,
        )
        self.assertEqual(result.status, "completed", result.to_dict())
        self.assertEqual(result.outcome["action"], "diagnostic_plan")
        self.assertEqual(result.outcome["status"], "confirmed")
        self.assertTrue(result.outcome["owner_run_only"])
        self.assertEqual(
            result.outcome["checklist"], ["prepare_checklist", "owner_review"]
        )
        self.assertEqual(result.workflow_state, "completed")
        self.assertEqual(h.transport.calls, [])
        self.assertEqual(h.factory.calls, [])
        self.assertEqual(h.cp.ledger_records(), ())
        self.assertEqual(self.model.calls, [])
        wf = h.workflow_store.get_workflow("wf-run-diagnostic-1")
        self.assertEqual(wf["state"], "completed")
        self.assertTrue(all(step["status"] == "completed" for step in wf["steps"]))
        claim_decisions = h.claims.list_decisions(correlation_id="corr-diagnostic-1")
        self.assertEqual(
            {row["claim_id"] for row in claim_decisions},
            {"policy-fit-check:PC-01", "policy-fit-check:PC-02", "policy-fit-check:PC-03"},
        )
        self.assertTrue(all(row["outcome"] == "supported" for row in claim_decisions))
        self.assertEqual(
            h.runtime_store.cost_total("outreach", "2026-12-07"), 0.01
        )

    def test_policy_fit_check_message_uses_its_own_offer_and_claims(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(
            approval_id="apr-policy-msg",
            message_id="msg-policy",
            person_id="person-dylan",
            subject="Policy review",
            body="Hello Dylan, an owner-run written diagnostic is available.",
        )
        approve_message(h, inputs, approval_id="apr-policy-msg")
        result = h.runner.run(
            agent_id="outreach",
            product_id="policy-fit-check",
            capability="first_touch",
            prospect_id="person-dylan",
            inputs=inputs,
            run_id="run-policy-msg",
            correlation_id="corr-policy-msg",
        )
        self.assertEqual(result.status, "completed", result.to_dict())
        self.assertEqual(result.outcome["status"], "confirmed")
        self.assertEqual(result.policy_context["offer_version"], "v1")
        self.assertEqual(result.policy_context["price_usd"], 1500)
        self.assertEqual(result.plan["plan"]["claim_ids"], ["PC-01", "PC-02", "PC-03"])
        self.assertEqual(len(h.transport.sent), 1)
        claim_decisions = h.claims.list_decisions(correlation_id="corr-policy-msg")
        self.assertEqual(
            {row["claim_id"] for row in claim_decisions},
            {"policy-fit-check:PC-01", "policy-fit-check:PC-02", "policy-fit-check:PC-03"},
        )
        self.assertTrue(all(row["outcome"] == "supported" for row in claim_decisions))

    def test_malformed_runtime_inputs_raise_run_error(self):
        for kwargs in (
            {"inputs": ["not", "a", "mapping"]},
            {"policy_context": ["not", "a", "mapping"]},
            {"inputs": {"policy_context": "bad"}},
            {"agent_id": "ghost", "product_id": "delivery-harness"},
            {"agent_id": "outreach", "product_id": "ghost"},
        ):
            params = {
                "agent_id": "outreach",
                "product_id": "delivery-harness",
                "capability": "first_touch",
                "prospect_id": "person-elena",
            }
            params.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(RunError):
                self.harness.runner.run(**params)

    def test_conflicting_policy_context_keys_fail_closed(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(
            approval_id="apr-conflict-ctx",
            message_id="msg-conflict-ctx",
            policy_context={"offer_version": "v2"},
        )
        approve_message(h, inputs, approval_id="apr-conflict-ctx")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-conflict-ctx",
            correlation_id="corr-conflict-ctx",
            policy_context={"offer_version": "v1"},
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "invalid_policy_context")
        self.assertEqual(h.transport.calls, [])


class RecoveryTests(RuntimeTestCase):
    def test_message_crash_after_accept_is_not_resent_on_recovery(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(approval_id="apr-crash", message_id="msg-crash")
        approve_message(h, inputs, approval_id="apr-crash")
        self.transport.crash_after_accept = True
        with self.assertRaises(SimulatedCrash):
            h.runner.run(
                agent_id="outreach",
                product_id="delivery-harness",
                capability="first_touch",
                prospect_id="person-elena",
                inputs=inputs,
                run_id="run-crash",
                correlation_id="corr-crash",
            )
        # Crash state persisted: running run, waiting external workflow, in-flight ledger.
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(h.cp.ledger_records()[0]["state"], "in_flight")
        self.assertEqual(h.runtime_store.get_run("run-crash")["status"], "running")
        self.assertEqual(
            h.workflow_store.get_workflow("wf-run-crash")["state"], "waiting_external"
        )
        act_step = h.workflow_store.get_step("wf-run-crash", "act")
        self.assertEqual(act_step["status"], "running")

        # Restart from disk with fresh store/control-plane/runner objects.
        h2 = self.restart(model_provider=FakeModelProvider())
        recovered = h2.runner.recover(worker_id="recovery-worker-1")
        self.assertEqual(len(recovered["control_plane_results"]), 1)
        result = recovered["control_plane_results"][0]
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["reason"], "in_flight_unconfirmed")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(self.transport.sent), 1)
        ledger = h2.cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "uncertain")
        wf = h2.workflow_store.get_workflow("wf-run-crash")
        self.assertEqual(wf["state"], "failed")
        self.assertEqual(
            h2.workflow_store.get_step("wf-run-crash", "act")["status"], "failed"
        )
        run = h2.runtime_store.get_run("run-crash")
        self.assertEqual(run["status"], "recovered")
        self.assertEqual(run["reason"], "workflow_failed")
        audit_events = [row["event"] for row in h2.runtime_store.list_audit()]
        self.assertIn("control_plane_recovery", audit_events)
        self.assertIn("workflow_recovered", audit_events)
        self.assertIn("run_recovered", audit_events)
        wf_audit = h2.workflow_store.list_audit(workflow_id="wf-run-crash")
        events = [row["event"] for row in wf_audit]
        self.assertIn("recovery_started", events)
        self.assertIn("external_reconciled", events)
        self.assertIn("recovery_completed", events)
        # Second recovery has nothing left and still never resends.
        second = h2.runner.recover()
        self.assertEqual(second["control_plane_results"], [])
        self.assertEqual(second["workflows"], [])
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(len(h2.cp.ledger_records()), 1)

    def test_order_crash_after_accept_reconciles_via_status_without_resubmit(self):
        h = self.open(model_provider=self.model)
        inputs = order_inputs(approval_id="apr-order-crash-a", pilot_id="pilot-crash-a")
        approve_order(h, inputs, approval_id="apr-order-crash-a")
        self.factory.submit_crash_once = "after_accept"
        with self.assertRaises(SimulatedCrash):
            h.runner.run(
                agent_id="pilot-delivery",
                product_id="delivery-harness",
                capability="pilot_order",
                inputs=inputs,
                run_id="run-order-a",
                correlation_id="corr-order-a",
            )
        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertEqual(len(self.factory.submitted), 1)
        self.assertEqual(len(self.factory.orders), 1)
        self.assertEqual(h.cp.ledger_records()[0]["state"], "in_flight")
        self.assertEqual(
            h.workflow_store.get_workflow("wf-run-order-a")["state"], "waiting_external"
        )

        h2 = self.restart(model_provider=FakeModelProvider())
        recovered = h2.runner.recover()
        self.assertEqual(len(recovered["control_plane_results"]), 1)
        self.assertEqual(recovered["control_plane_results"][0]["status"], "confirmed")
        # Exactly one submitted order; no resubmission.
        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertEqual(len(self.factory.submitted), 1)
        self.assertEqual(len(self.factory.orders), 1)
        ledger = h2.cp.ledger_records()
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["external_ref"], ledger[0]["order_id"])
        wf = h2.workflow_store.get_workflow("wf-run-order-a")
        self.assertEqual(wf["state"], "completed")
        steps = {step["step_id"]: step for step in wf["steps"]}
        self.assertTrue(all(step["status"] == "completed" for step in steps.values()))
        run = h2.runtime_store.get_run("run-order-a")
        self.assertEqual(run["status"], "recovered")
        self.assertEqual(run["reason"], "workflow_completed")
        cp_audit = [row for row in h2.cp.audit_records() if row["event"] == "recovery_reconciled"]
        self.assertEqual(cp_audit[-1]["reason"], "confirmed_via_status")
        self.assertFalse(cp_audit[-1]["details"]["resubmitted"])
        second = h2.runner.recover()
        self.assertEqual(second["control_plane_results"], [])
        self.assertEqual(second["workflows"], [])
        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertEqual(len(self.factory.status_attempts), 1)

    def test_order_crash_before_accept_retries_same_order_once_and_confirms(self):
        h = self.open(model_provider=self.model)
        inputs = order_inputs(approval_id="apr-order-crash-b", pilot_id="pilot-crash-b")
        approve_order(h, inputs, approval_id="apr-order-crash-b")
        self.factory.submit_crash_once = "before_accept"
        with self.assertRaises(SimulatedCrash):
            h.runner.run(
                agent_id="pilot-delivery",
                product_id="delivery-harness",
                capability="pilot_order",
                inputs=inputs,
                run_id="run-order-b",
                correlation_id="corr-order-b",
            )
        self.assertEqual(len(self.factory.submit_attempts), 1)
        self.assertEqual(len(self.factory.submitted), 0)
        self.assertEqual(len(self.factory.orders), 0)
        self.assertEqual(h.cp.ledger_records()[0]["state"], "in_flight")

        h2 = self.restart(model_provider=FakeModelProvider())
        recovered = h2.runner.recover()
        self.assertEqual(len(recovered["control_plane_results"]), 1)
        self.assertEqual(recovered["control_plane_results"][0]["status"], "confirmed")
        self.assertEqual(len(self.factory.submit_attempts), 2)
        self.assertEqual(len(self.factory.submitted), 1)
        self.assertEqual(len(self.factory.orders), 1)
        first_order_id = self.factory.submit_attempts[0]["order_id"]
        second_order_id = self.factory.submit_attempts[1]["order_id"]
        self.assertEqual(first_order_id, second_order_id)
        ledger = h2.cp.ledger_records()
        self.assertEqual(ledger[0]["state"], "confirmed")
        self.assertEqual(ledger[0]["attempts"], 2)
        wf = h2.workflow_store.get_workflow("wf-run-order-b")
        self.assertEqual(wf["state"], "completed")
        self.assertEqual(h2.runtime_store.get_run("run-order-b")["status"], "recovered")
        # No further recovery effects.
        h2.runner.recover()
        self.assertEqual(len(self.factory.submit_attempts), 2)
        self.assertEqual(len(self.factory.submitted), 1)

    def test_intent_without_approval_is_not_auto_executed_on_recovery(self):
        h = self.open(model_provider=self.model)
        inputs = message_inputs(approval_id=None, message_id="msg-intent")
        business = dict(inputs)
        key = message_idempotency_key("msg-intent")
        now = "2026-12-07T09:00:00Z"
        store = ControlPlaneStore(self.state_dir)
        with store.transaction() as tx:
            tx.insert_intent(
                {
                    "idempotency_key": key,
                    "action": "send_message",
                    "target": "person-elena",
                    "request": business,
                    "payload_hash": payload_hash(business),
                    "policy_decision": {"tier": "wait_for_approval", "rule_ids": ["R-06"], "allowed": True},
                    "approval_id": None,
                    "correlation_id": "corr-intent",
                    "created_at": now,
                    "updated_at": now,
                }
            )
        manager = WorkflowManager(h.workflow_store, clock=self.clock, control_plane_store=h.cp._store)
        manager.create(
            "wf-intent",
            type="first_touch",
            version="1.0.0",
            product_id="delivery-harness",
            owner_id=OWNER,
            correlation_id="corr-intent",
            steps=[
                {"id": "prepare", "kind": "internal"},
                {"id": "act", "kind": "external", "action": "send_message", "target": "person-elena", "idempotency_key": key},
                {"id": "record", "kind": "internal"},
            ],
        )
        manager.advance("wf-intent")
        manager.advance("wf-intent")
        self.assertEqual(h.workflow_store.get_workflow("wf-intent")["state"], "waiting_external")

        delayed = h.runner.recover()
        self.assertEqual(len(delayed["control_plane_results"]), 1)
        outcome = delayed["control_plane_results"][0]
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["reason"], "approval_required")
        self.assertEqual(self.transport.calls, [])
        ledger = h.cp.ledger_records()
        self.assertEqual(ledger[0]["state"], "failed")
        wf = h.workflow_store.get_workflow("wf-intent")
        self.assertEqual(wf["state"], "failed")
        wf_audit = h.workflow_store.list_audit(workflow_id="wf-intent")
        reconciled = [row for row in wf_audit if row["event"] == "external_reconciled"]
        self.assertTrue(reconciled)
        self.assertEqual(reconciled[-1]["details"]["outcome"], "failed")
        self.assertFalse(reconciled[-1]["details"]["resend"])
        self.assertTrue(any(row["event"] == "recovery_completed" for row in wf_audit))

    def test_paused_and_waiting_approval_work_is_not_auto_executed(self):
        h = self.open(model_provider=self.model)
        # Paused workflow with a queued ledger intent for the same key.
        key = message_idempotency_key("msg-paused")
        business = {
            "message_id": "msg-paused",
            "person_id": "person-elena",
            "to": "person-elena@example.test",
            "subject": "Subject",
            "body": "Body",
        }
        store = ControlPlaneStore(self.state_dir)
        with store.transaction() as tx:
            tx.insert_intent(
                {
                    "idempotency_key": key,
                    "action": "send_message",
                    "target": "person-elena",
                    "request": business,
                    "payload_hash": payload_hash(business),
                    "policy_decision": {"tier": "wait_for_approval", "rule_ids": ["R-06"], "allowed": True},
                    "approval_id": "apr-paused",
                    "correlation_id": "corr-paused",
                    "created_at": "2026-12-07T09:00:00Z",
                    "updated_at": "2026-12-07T09:00:00Z",
                }
            )
        manager = WorkflowManager(h.workflow_store, clock=self.clock, control_plane_store=h.cp._store)
        manager.create(
            "wf-paused",
            type="first_touch",
            version="1.0.0",
            product_id="delivery-harness",
            owner_id=OWNER,
            correlation_id="corr-paused",
            steps=[
                {"id": "act", "kind": "external", "action": "send_message", "target": "person-elena", "idempotency_key": key},
            ],
        )
        manager.pause("wf-paused", OWNER)
        # Waiting-approval workflow with another queued ledger intent.
        key2 = message_idempotency_key("msg-waiting")
        business2 = {**business, "message_id": "msg-waiting"}
        with store.transaction() as tx:
            tx.insert_intent(
                {
                    "idempotency_key": key2,
                    "action": "send_message",
                    "target": "person-elena",
                    "request": business2,
                    "payload_hash": payload_hash(business2),
                    "policy_decision": {"tier": "wait_for_approval", "rule_ids": ["R-06"], "allowed": True},
                    "approval_id": "apr-waiting",
                    "correlation_id": "corr-waiting",
                    "created_at": "2026-12-07T09:00:00Z",
                    "updated_at": "2026-12-07T09:00:00Z",
                }
            )
        manager.create(
            "wf-waiting",
            type="first_touch",
            version="1.0.0",
            product_id="delivery-harness",
            owner_id=OWNER,
            correlation_id="corr-waiting",
            steps=[
                {"id": "approve", "kind": "approval"},
                {"id": "act", "kind": "external", "action": "send_message", "target": "person-elena", "idempotency_key": key2},
            ],
        )
        manager.advance("wf-waiting")
        self.assertEqual(h.workflow_store.get_workflow("wf-waiting")["state"], "waiting_approval")

        recovered = h.runner.recover()
        self.assertEqual(recovered["control_plane_results"], [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(h.cp.ledger_records()[0]["state"], "intent")
        self.assertEqual(h.cp.ledger_records()[1]["state"], "intent")
        self.assertEqual(h.workflow_store.get_workflow("wf-paused")["state"], "paused")
        self.assertEqual(
            h.workflow_store.get_workflow("wf-waiting")["state"], "waiting_approval"
        )
        # Recovery audited both blocked workflows, with no resend.
        for workflow_id in ("wf-paused", "wf-waiting"):
            events = [row["event"] for row in h.workflow_store.list_audit(workflow_id=workflow_id)]
            self.assertIn("recovery_blocked", events)
            blocked = [
                row for row in h.workflow_store.list_audit(workflow_id=workflow_id)
                if row["event"] == "recovery_blocked"
            ]
            self.assertTrue(blocked)
            self.assertFalse(blocked[-1]["details"].get("resend", False))

    def test_internal_step_recovery_reuses_checkpoint_and_drains(self):
        h = self.open(model_provider=self.model)
        manager = WorkflowManager(h.workflow_store, clock=self.clock, control_plane_store=h.cp._store)
        manager.create(
            "wf-internal",
            type="diagnostic_plan",
            version="1.0.0",
            product_id="policy-fit-check",
            owner_id=OWNER,
            correlation_id="corr-internal",
            steps=[
                {"id": "s1", "kind": "internal"},
                {"id": "s2", "kind": "internal"},
                {"id": "s3", "kind": "internal"},
            ],
        )
        manager.advance("wf-internal")
        # Simulate a crash in the middle of s2 (running, not completed).
        h.workflow_store.set_step_status("wf-internal", "s2", "running", attempts=1)
        self.assertEqual(h.workflow_store.get_workflow("wf-internal")["state"], "running")
        recovered = h.runner.recover()
        wf = h.workflow_store.get_workflow("wf-internal")
        self.assertEqual(wf["state"], "completed")
        steps = {step["step_id"]: step for step in wf["steps"]}
        self.assertEqual(steps["s1"]["status"], "completed")
        self.assertEqual(steps["s2"]["status"], "completed")
        self.assertTrue(
            h.workflow_store.get_step("wf-internal", "s2")["result"].get("recovered")
        )
        self.assertEqual(steps["s3"]["status"], "completed")
        # s1 checkpoint still unique and verified; no duplicate checkpoint seq.
        checkpoints = h.workflow_store.list_checkpoints("wf-internal")
        self.assertEqual(len(checkpoints), 3)
        self.assertEqual([c["step_id"] for c in checkpoints], ["s1", "s2", "s3"])
        self.assertEqual(len(self.transport.calls), 0)

    def test_recover_skips_workflow_owned_by_another_live_lease(self):
        h = self.open(model_provider=self.model)
        manager = WorkflowManager(h.workflow_store, clock=self.clock, control_plane_store=h.cp._store)
        manager.create(
            "wf-leased",
            type="diagnostic_plan",
            version="1.0.0",
            product_id="policy-fit-check",
            owner_id=OWNER,
            correlation_id="corr-leased",
            steps=[
                {"id": "s1", "kind": "internal"},
                {"id": "s2", "kind": "internal"},
            ],
        )
        manager.advance("wf-leased")
        lease = h.workflow_store.claim_lease(
            "wf-leased", worker_id="other-worker", lease_seconds=60
        )
        self.assertIsNotNone(lease)
        self.assertEqual(lease["step_id"], "s2")
        recovered = h.runner.recover(worker_id="recovery-worker")
        self.assertEqual(recovered["workflows"], [])
        self.assertEqual(h.workflow_store.get_workflow("wf-leased")["state"], "running")
        events = [row["event"] for row in h.workflow_store.list_audit(workflow_id="wf-leased")]
        self.assertIn("lease_claimed", events)
        # Recovery skipped audit recorded in runtime store.
        self.assertTrue(
            any(
                row["event"] == "workflow_recovery_skipped"
                and row["details"]["workflow_id"] == "wf-leased"
                and row["details"]["reason"] == "lease_not_acquired"
                for row in h.runtime_store.list_audit()
            )
        )
        # After the lease expires the next recovery reclaims and completes it.
        self.clock.advance(61)
        recovered2 = h.runner.recover(worker_id="recovery-worker-2")
        self.assertTrue(any(item.get("workflow_id") == "wf-leased" for item in recovered2["workflows"]))
        self.assertEqual(h.workflow_store.get_workflow("wf-leased")["state"], "completed")
        self.assertTrue(
            any(
                row["event"] == "leases_reclaimed"
                and lease["lease_id"] in row["details"]["lease_ids"]
                for row in h.runtime_store.list_audit()
            )
        )


class RecoveryFailClosedTests(RuntimeTestCase):
    """Recovery never auto-executes held, denied, or blocked work.

    Every test asserts persisted state (ledger, workflow rows, audit) and
    observable side effects (transport calls), not just returned values.
    """

    def _insert_intent(
        self,
        *,
        key: str,
        message_id: str,
        correlation_id: str,
        approval_id: str | None = None,
    ) -> None:
        business = message_inputs(approval_id=None, message_id=message_id)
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
                        "tier": "wait_for_approval",
                        "rule_ids": ["R-06"],
                        "allowed": True,
                    },
                    "approval_id": approval_id,
                    "correlation_id": correlation_id,
                    "created_at": "2026-12-07T09:00:00Z",
                    "updated_at": "2026-12-07T09:00:00Z",
                }
            )

    def _create_waiting_workflow(
        self, h: Harness, *, workflow_id: str, key: str, correlation_id: str
    ) -> WorkflowManager:
        manager = WorkflowManager(
            h.workflow_store, clock=self.clock, control_plane_store=h.cp._store
        )
        manager.create(
            workflow_id,
            type="first_touch",
            version="1.0.0",
            product_id="delivery-harness",
            owner_id=OWNER,
            correlation_id=correlation_id,
            steps=[
                {
                    "id": "act",
                    "kind": "external",
                    "action": "send_message",
                    "target": "person-elena",
                    "idempotency_key": key,
                },
                {"id": "record", "kind": "internal"},
            ],
        )
        manager.advance(workflow_id)
        self.assertEqual(
            h.workflow_store.get_workflow(workflow_id)["state"], "waiting_external"
        )
        return manager

    def test_pending_workflow_is_examined_but_never_started_or_sent(self):
        h = self.open(model_provider=self.model)
        key = message_idempotency_key("msg-pending")
        self._insert_intent(key=key, message_id="msg-pending", correlation_id="corr-pending")
        manager = WorkflowManager(
            h.workflow_store, clock=self.clock, control_plane_store=h.cp._store
        )
        manager.create(
            "wf-pending",
            type="first_touch",
            version="1.0.0",
            product_id="delivery-harness",
            owner_id=OWNER,
            correlation_id="corr-pending",
            steps=[
                {"id": "prepare", "kind": "internal"},
                {
                    "id": "act",
                    "kind": "external",
                    "action": "send_message",
                    "target": "person-elena",
                    "idempotency_key": key,
                },
                {"id": "record", "kind": "internal"},
            ],
        )

        recovered = h.runner.recover()
        # The queued intent is held: never reconciled, never dispatched.
        self.assertEqual(recovered["control_plane_results"], [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(h.cp.ledger_records()[0]["state"], "intent")
        # The workflow is examined and left exactly as it was.
        self.assertEqual(
            recovered["workflows"], [{"workflow_id": "wf-pending", "state": "pending"}]
        )
        wf = h.workflow_store.get_workflow("wf-pending")
        self.assertEqual(wf["state"], "pending")
        steps = {step["step_id"]: step for step in wf["steps"]}
        self.assertTrue(all(step["status"] == "pending" for step in steps.values()))
        audit = h.workflow_store.list_audit(workflow_id="wf-pending")
        started = [row for row in audit if row["event"] == "recovery_started"]
        self.assertTrue(started)
        self.assertEqual(started[-1]["details"].get("action"), "none")
        # Idempotent: a second pass still changes nothing.
        again = h.runner.recover()
        self.assertEqual(again["control_plane_results"], [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(h.cp.ledger_records()[0]["state"], "intent")

    def test_failed_workflow_is_never_re_executed_on_recovery(self):
        h = self.open(model_provider=self.model)
        key = message_idempotency_key("msg-failed")
        self._insert_intent(
            key=key,
            message_id="msg-failed",
            correlation_id="corr-failed",
            approval_id="apr-failed",
        )
        manager = self._create_waiting_workflow(
            h, workflow_id="wf-failed", key=key, correlation_id="corr-failed"
        )
        manager.fail_workflow("wf-failed", "act", "owner stopped after review")
        self.assertEqual(h.workflow_store.get_workflow("wf-failed")["state"], "failed")

        recovered = h.runner.recover()
        # Terminal workflow: skipped entirely, and its key stays held.
        self.assertEqual(recovered["control_plane_results"], [])
        self.assertEqual(recovered["workflows"], [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(h.cp.ledger_records()[0]["state"], "intent")
        wf = h.workflow_store.get_workflow("wf-failed")
        self.assertEqual(wf["state"], "failed")
        events = [
            row["event"] for row in h.workflow_store.list_audit(workflow_id="wf-failed")
        ]
        self.assertNotIn("recovery_started", events)
        self.assertFalse(
            [
                row
                for row in h.runtime_store.list_audit()
                if row["details"].get("workflow_id") == "wf-failed"
            ]
        )

    def test_cancelled_workflow_is_never_auto_executed_on_recovery(self):
        h = self.open(model_provider=self.model)
        key = message_idempotency_key("msg-cancelled")
        self._insert_intent(
            key=key, message_id="msg-cancelled", correlation_id="corr-cancelled"
        )
        manager = self._create_waiting_workflow(
            h, workflow_id="wf-cancelled", key=key, correlation_id="corr-cancelled"
        )
        manager.cancel("wf-cancelled", OWNER, "owner cancelled before send")
        self.assertEqual(
            h.workflow_store.get_workflow("wf-cancelled")["state"], "cancelled"
        )

        recovered = h.runner.recover()
        self.assertEqual(recovered["control_plane_results"], [])
        self.assertEqual(recovered["workflows"], [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(h.cp.ledger_records()[0]["state"], "intent")
        self.assertEqual(
            h.workflow_store.get_workflow("wf-cancelled")["state"], "cancelled"
        )
        events = [
            row["event"]
            for row in h.workflow_store.list_audit(workflow_id="wf-cancelled")
        ]
        self.assertNotIn("recovery_started", events)

    def test_recovery_with_kill_switch_engaged_never_sends(self):
        h = self.open(model_provider=self.model)
        key = message_idempotency_key("msg-kill")
        self._insert_intent(key=key, message_id="msg-kill", correlation_id="corr-kill")
        self._create_waiting_workflow(
            h, workflow_id="wf-kill", key=key, correlation_id="corr-kill"
        )
        h.cp.engage_kill_switch(actor_id=OWNER, reason="incident pause")

        recovered = h.runner.recover()
        self.assertEqual(len(recovered["control_plane_results"]), 1)
        outcome = recovered["control_plane_results"][0]
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["reason"], "kill_switch_active")
        # No transport call, durable row moved intent -> failed.
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(h.cp.ledger_records()[0]["state"], "failed")
        blocked = [
            row for row in h.cp.audit_records() if row["event"] == "action_blocked"
        ]
        self.assertTrue(
            any(row["reason"] == "kill_switch_active" for row in blocked)
        )
        self.assertEqual(h.workflow_store.get_workflow("wf-kill")["state"], "failed")
        # Idempotent: nothing left to reconcile, still no send.
        again = h.runner.recover()
        self.assertEqual(again["control_plane_results"], [])
        self.assertEqual(self.transport.calls, [])

    def test_recovery_after_opt_out_fails_closed_without_sending(self):
        h = self.open(model_provider=self.model)
        key = message_idempotency_key("msg-optout")
        self._insert_intent(
            key=key, message_id="msg-optout", correlation_id="corr-optout"
        )
        self._create_waiting_workflow(
            h, workflow_id="wf-optout", key=key, correlation_id="corr-optout"
        )
        h.cp.record_opt_out(
            "person-elena", source="owner_request", occurred_at=self.clock()
        )

        recovered = h.runner.recover()
        self.assertEqual(len(recovered["control_plane_results"]), 1)
        outcome = recovered["control_plane_results"][0]
        self.assertEqual(outcome["status"], "failed")
        # R-02 evaluates to never during recovery re-evaluation.
        self.assertEqual(outcome["reason"], "policy_never")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(h.cp.ledger_records()[0]["state"], "failed")
        blocked = [
            row for row in h.cp.audit_records() if row["event"] == "action_blocked"
        ]
        self.assertTrue(any(row["reason"] == "policy_never" for row in blocked))
        self.assertEqual(h.workflow_store.get_workflow("wf-optout")["state"], "failed")

    def test_runtime_observability_redacts_message_content_and_secrets(self):
        h = self.open(model_provider=self.model)
        subject = "Confidential subject marker-9c4e"
        body = "Confidential body marker-9c4e; api_key=sk-live-marker-9c4e"
        inputs = message_inputs(
            approval_id="apr-redact", message_id="msg-redact",
            subject=subject, body=body,
        )
        approve_message(h, inputs, approval_id="apr-redact")
        result = h.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id="person-elena",
            inputs=inputs,
            run_id="run-redact",
            correlation_id="corr-redact",
            step_cost_usd=0.01,
        )
        self.assertEqual(result.status, "completed", result.to_dict())

        # Positive control: the content really exists at the external boundary
        # and in the durable request payload, so the redaction assertions
        # below are meaningful rather than vacuous.
        self.assertIn(subject, str(h.transport.sent))
        ledger = h.cp.ledger_records()
        self.assertEqual(len(ledger), 1)
        self.assertIn(body, str(ledger[0]["request"]))

        # A crashed second run plus recovery adds recovery observability rows.
        inputs2 = message_inputs(
            approval_id="apr-redact-2", message_id="msg-redact-2",
            person_id="person-dylan", subject=subject, body=body,
        )
        approve_message(h, inputs2, approval_id="apr-redact-2")
        self.transport.crash_after_accept = True
        with self.assertRaises(SimulatedCrash):
            h.runner.run(
                agent_id="outreach",
                product_id="delivery-harness",
                capability="first_touch",
                prospect_id="person-dylan",
                inputs=inputs2,
                run_id="run-redact-crash",
                correlation_id="corr-redact-crash",
            )
        h2 = self.restart(model_provider=FakeModelProvider())
        h2.runner.recover(worker_id="recovery-worker-redact")

        # No runtime table ever persists subject, body, or the secret marker.
        for table in ("runtime_runs", "runtime_trace", "runtime_costs", "runtime_audit"):
            rows = db_rows(
                self.state_dir, "runtime.sqlite3", f"SELECT * FROM {table}"
            )
            if table != "runtime_costs":
                self.assertTrue(rows, f"expected persisted rows in {table}")
            blob = str(rows)
            self.assertNotIn(subject, blob, f"{table} persisted the subject")
            self.assertNotIn(body, blob, f"{table} persisted the body/secret")
            self.assertNotIn("marker-9c4e", blob, f"{table} persisted content")

        # Recovery audit exists and carries identifiers/reasons only.
        audit_events = [row["event"] for row in h2.runtime_store.list_audit()]
        self.assertIn("control_plane_recovery", audit_events)
        self.assertIn("run_recovered", audit_events)
        self.assertNotIn("marker-9c4e", str(h2.runtime_store.list_audit()))
        # Control-plane audit likewise records reasons, never the payload.
        cp_audit = h2.cp.audit_records()
        self.assertIn(
            "recovery_reconciled", [row["event"] for row in cp_audit]
        )
        self.assertNotIn("marker-9c4e", str(cp_audit))


if __name__ == "__main__":
    unittest.main()
