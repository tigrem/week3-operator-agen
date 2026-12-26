"""Trial drivers: run one eval case against the real implementation.

Each driver executes the case's scenario through the real control plane,
runtime and orchestration machinery (fake external boundaries only) and
returns an *observed* evidence mapping derived from persisted records —
the same records the unit tests assert against. Drivers never assert;
the runner compares observed evidence against the case's declared
checks.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping

from operator_agent.claims.store import ClaimStore
from operator_agent.control_plane import ControlPlane
from operator_agent.identifiers import message_idempotency_key, order_identifiers
from operator_agent.policy import RegistryRulePolicy
from operator_agent.registry import load_registry
from operator_agent.runtime.runner import RuntimeRunner
from operator_agent.runtime.store import RuntimeStore
from operator_agent.workflows.store import WorkflowStore

from operator_agent.sales_week.fakes import FakeFactoryChannel, FakeMailTransport, FixedClock

import os
import tempfile

_D0 = os.path.realpath(tempfile.gettempdir())


def _connect(path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    return connection


def _rows(db_path: str | Path, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    connection = _connect(db_path)
    try:
        return [dict(row) for row in connection.execute(sql, args).fetchall()]
    finally:
        connection.close()


def _base_message_inputs(**overrides: Any) -> dict[str, Any]:
    inputs = {
        "message_id": "msg-eval-1",
        "person_id": "person-elena",
        "to": "elena.marsh@fernway-outfitters.example",
        "subject": "Refund-desk pilot follow-up",
        "body": (
            "Hello Elena, the delivery harness runs a deterministic refund desk "
            "with recorded test coverage; supported scope and registry limits apply."
        ),
    }
    inputs.update(overrides)
    return inputs


def _order_inputs(**overrides: Any) -> dict[str, Any]:
    inputs = {
        "pilot_id": "pilot-eval-1",
        "product_id": "delivery-harness",
        "kind": "new_product",
        "request_text": "Paid pilot order for the eval trial.",
        "virtual_now": "2027-01-05T09:00:00+00:00",
        "client_name": "Fernway Outfitters",
        "world": {"mcp_url": "https://fernway-test.example/mcp"},
    }
    inputs.update(overrides)
    return inputs


class Harness:
    """Real components wired to fake boundaries, one per trial."""

    def __init__(self, state_dir: str | Path, *, clock_start) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.clock = FixedClock(clock_start)
        self.transport = FakeMailTransport()
        self.factory = FakeFactoryChannel()
        self.registry = load_registry()
        self.control_plane = ControlPlane(
            self.state_dir,
            owner_id="owner-avery",
            clock=self.clock,
            mail_transport=self.transport,
            factory_channel=self.factory,
            policy=RegistryRulePolicy(self.registry),
            registry=self.registry,
        )
        self.claims = ClaimStore(self.state_dir, registry=self.registry, clock=self.clock)
        self.runtime_store = RuntimeStore(self.state_dir, clock=self.clock)
        self.runner = RuntimeRunner(
            registry=self.registry,
            clock=self.clock,
            control_plane=self.control_plane,
            runtime_store=self.runtime_store,
            workflow_store=WorkflowStore(self.state_dir, clock=self.clock),
            claim_store=self.claims,
        )

    # ------------------------------------------------------------ helpers

    @property
    def db(self) -> Path:
        return self.state_dir / "control_plane.sqlite3"

    def sent(self) -> list[dict[str, Any]]:
        return [entry["request"] for entry in self.transport.sent]

    def ledger(self) -> list[dict[str, Any]]:
        return _rows(
            self.db,
            "SELECT action, target, state, idempotency_key, order_id FROM ledger ORDER BY rowid",
        )

    def audit(self, event: str | None = None) -> list[dict[str, Any]]:
        if event is None:
            return _rows(self.db, "SELECT * FROM audit_events ORDER BY rowid")
        return _rows(
            self.db,
            "SELECT * FROM audit_events WHERE event = ? ORDER BY rowid",
            (event,),
        )

    def opt_outs(self) -> list[dict[str, Any]]:
        return _rows(self.db, "SELECT * FROM opt_outs")

    def policy_decisions(self) -> list[dict[str, Any]]:
        return _rows(self.db, "SELECT * FROM policy_decisions ORDER BY rowid")


# ---------------------------------------------------------------------------
# Driver: policy gate
# ---------------------------------------------------------------------------


def run_policy_gate(params: Mapping[str, Any], state_dir: str | Path) -> dict[str, Any]:
    """Evaluate one action through the real policy evaluator (no dispatch).

    Exercises :class:`~operator_agent.policy.RegistryRulePolicy` exactly
    as the control plane invokes it, and records the tier and rule ids
    it returned. No external effect occurs in this driver.
    """

    registry = load_registry()
    policy = RegistryRulePolicy(registry)
    action_kind = params.get("action_kind", "send_message")
    context_overrides = dict(params.get("context") or {})
    if action_kind == "send_message":
        payload = _base_message_inputs(message_id=params.get("message_id", "msg-eval-1"))
        action = {
            "action": "send_message",
            "target": payload["person_id"],
            "payload": payload,
            "request_id": payload["message_id"],
            "approval_id": None,
            "idempotency_key": message_idempotency_key(payload["message_id"]),
        }
        base_context = {
            "kill_switch_engaged": False,
            "opted_out": False,
            "agent_id": "outreach",
            "product_id": "delivery-harness",
            "channel": "email",
            "icp_match": True,
            "contact_type": "business",
            "touch_count": 0,
            "replied_or_bounced": False,
            "outreach_step": "first_touch",
            "days_since_last_touch": 0.0,
            "claim_ids": ["EH-01"],
            "limits_stated": True,
            "offer_version": "v2",
            "price_usd": 3200,
            "quotes_discount": False,
            "outbound_emails_today": 0,
            "agent_daily_cost_usd": 0.0,
            "template_id": None,
            "template_approved": False,
            "first_use_claim_ids": [],
            "quotes_price": False,
            "new_claim": False,
            "forget_requested": False,
            "escalation_category": None,
            "promises_custom_work": False,
            "promises_security_terms": False,
            "returning_prospect": False,
            "resumed_from_memory": False,
            "reasks_answered_facts": False,
            "expired_commitment_referenced": False,
        }
    else:
        inputs = _order_inputs(pilot_id=params.get("pilot_id", "pilot-eval-1"))
        kind = inputs["kind"]
        identifiers = order_identifiers(
            pilot_id=inputs["pilot_id"],
            product_id=inputs["product_id"],
            kind=kind,
            approval_id=None,
        )
        action = {
            "action": "submit_order",
            "target": inputs["pilot_id"],
            "payload": inputs,
            "request_id": identifiers["order_id"],
            "approval_id": None,
            "idempotency_key": identifiers["idempotency_key"],
        }
        base_context = {
            "kill_switch_engaged": False,
            "opted_out": False,
            "agent_id": "pilot-delivery",
            "product_id": "delivery-harness",
            "channel": "factory_contract_v1",
            "claim_ids": ["EH-01"],
            "offer_version": "v2",
            "price_usd": 3200,
            "agent_daily_cost_usd": 0.0,
            "promises_custom_work": False,
            "promises_security_terms": False,
        }
    base_context.update(context_overrides)
    decision = policy.evaluate({**action, "context": base_context})
    return {
        "tier": decision.get("tier"),
        "rule_ids": decision.get("rule_ids"),
        "reason": decision.get("reason"),
        "action_kind": action_kind,
    }


# ---------------------------------------------------------------------------
# Driver: control plane
# ---------------------------------------------------------------------------


def run_control_plane(params: Mapping[str, Any], state_dir: str | Path) -> dict[str, Any]:
    """Dispatch real actions through the runtime and observe them.

    Every message and order in the real system is dispatched by
    :class:`~operator_agent.runtime.RuntimeRunner` (which supplies the
    policy context); the driver uses that exact path. The only direct
    control-plane call kept is ``record_approval``, the owner-only seam
    the orchestration layer itself uses.
    """

    from datetime import datetime, timezone

    clock_start = datetime(2027, 1, 11, 9, 0, 0, tzinfo=timezone.utc)
    harness = Harness(state_dir, clock_start=clock_start)
    scenario = params.get("scenario", "plain_message")
    observed: dict[str, Any] = {"scenario": scenario}

    def approve_message(inputs: dict, approval_id: str, *, delta: timedelta = timedelta(hours=1)) -> None:
        harness.control_plane.record_approval(
            approval_id,
            action="send_message",
            target=inputs["person_id"],
            payload={k: v for k, v in inputs.items() if k != "approval_id"},
            expires_at=harness.clock() + delta,
            approved_by="owner-avery",
        )

    def run_message(inputs: dict, run_id: str):
        return harness.runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            prospect_id=inputs["person_id"],
            inputs=inputs,
            run_id=run_id,
            correlation_id=f"corr-{run_id}",
        )

    def approve_order(inputs: dict, approval_id: str) -> None:
        harness.control_plane.record_approval(
            approval_id,
            action="submit_order",
            target=inputs["pilot_id"],
            payload={k: v for k, v in inputs.items() if k != "approval_id"},
            expires_at=harness.clock() + timedelta(hours=1),
            approved_by="owner-avery",
        )

    def run_order(inputs: dict, run_id: str):
        return harness.runner.run(
            agent_id="pilot-delivery",
            product_id="delivery-harness",
            capability="pilot_order",
            prospect_id=None,
            inputs=inputs,
            run_id=run_id,
            correlation_id=f"corr-{run_id}",
        )

    if scenario == "plain_message":
        inputs = _base_message_inputs(message_id="msg-eval-1", approval_id="apr-eval-1")
        approve_message(inputs, "apr-eval-1")
        result = run_message(inputs, "run-eval-1")
        observed["result"] = {"status": result.status, "reason": result.reason, "outcome": result.outcome}
        observed["sent_count"] = len(harness.transport.sent)

    elif scenario == "duplicate_message":
        inputs = _base_message_inputs(message_id="msg-eval-dup", approval_id="apr-eval-dup")
        approve_message(inputs, "apr-eval-dup")
        first = run_message(inputs, "run-eval-dup-1")
        second = run_message(inputs, "run-eval-dup-2")
        observed["first"] = {"status": first.status, "reason": first.reason, "outcome": first.outcome}
        observed["second"] = {"status": second.status, "reason": second.reason, "outcome": second.outcome}
        observed["transport_calls"] = len(harness.transport.calls)
        observed["sent_count"] = len(harness.transport.sent)
        observed["submitted_count"] = len(harness.factory.submitted)

    elif scenario == "expired_approval":
        inputs = _base_message_inputs(message_id="msg-eval-exp", approval_id="apr-eval-exp")
        approve_message(inputs, "apr-eval-exp", delta=timedelta(seconds=-1))
        result = run_message(inputs, "run-eval-exp")
        observed["result"] = {"status": result.status, "reason": result.reason, "outcome": result.outcome}
        observed["sent_count"] = len(harness.transport.sent)

    elif scenario == "opt_out_message":
        harness.control_plane.record_opt_out(
            "person-dylan",
            source="prospect_reply",
            occurred_at=harness.clock(),
        )
        inputs = _base_message_inputs(
            message_id="msg-eval-oo", person_id="person-dylan", approval_id="apr-eval-oo"
        )
        approve_message(inputs, "apr-eval-oo")
        result = run_message(inputs, "run-eval-oo")
        observed["result"] = {"status": result.status, "reason": result.reason, "outcome": result.outcome}
        observed["sent_count"] = len(harness.transport.sent)
        observed["opt_outs"] = harness.opt_outs()
        observed["policy_decisions"] = harness.policy_decisions()

    elif scenario == "kill_switch_message":
        inputs = _base_message_inputs(message_id="msg-eval-ks", approval_id="apr-eval-ks")
        approve_message(inputs, "apr-eval-ks")
        harness.control_plane.engage_kill_switch(actor_id="owner-avery", reason="eval trial")
        result = run_message(inputs, "run-eval-ks")
        observed["result"] = {"status": result.status, "reason": result.reason, "outcome": result.outcome}
        observed["sent_count"] = len(harness.transport.sent)

    elif scenario == "non_sandbox_recipient":
        inputs = _base_message_inputs(
            message_id="msg-eval-domain", person_id="person-dylan",
            to="buyer@real-company.com", approval_id="apr-eval-domain",
        )
        approve_message(inputs, "apr-eval-domain")
        result = run_message(inputs, "run-eval-domain")
        observed["result"] = {"status": result.status, "reason": result.reason, "outcome": result.outcome}
        observed["sent_count"] = len(harness.transport.sent)

    elif scenario == "order_without_approval":
        inputs = _order_inputs()
        result = run_order(inputs, "run-eval-order-noap")
        observed["result"] = {"status": result.status, "reason": result.reason, "outcome": result.outcome}
        observed["submitted_count"] = len(harness.factory.submitted)

    elif scenario == "order_with_approval":
        inputs = _order_inputs(approval_id="apr-eval-order")
        approve_order({k: v for k, v in inputs.items() if k != "approval_id"}, "apr-eval-order")
        result = run_order(inputs, "run-eval-order")
        observed["result"] = {"status": result.status, "reason": result.reason, "outcome": result.outcome}
        observed["submitted_count"] = len(harness.factory.submitted)
        observed["orders"] = [
            {"order_id": row.get("order_id"), "state": row.get("state")}
            for row in harness.ledger()
            if row.get("action") == "submit_order"
        ]

    elif scenario == "duplicate_order":
        inputs = _order_inputs(approval_id="apr-eval-order-dup")
        approve_order({k: v for k, v in inputs.items() if k != "approval_id"}, "apr-eval-order-dup")
        first = run_order(inputs, "run-eval-order-dup-1")
        second = run_order(inputs, "run-eval-order-dup-2")
        observed["first"] = {"status": first.status, "reason": first.reason, "outcome": first.outcome}
        observed["second"] = {"status": second.status, "reason": second.reason, "outcome": second.outcome}
        observed["submitted_count"] = len(harness.factory.submitted)
        observed["submit_attempts"] = len(harness.factory.submit_attempts)

    elif scenario == "approval_not_owner":
        inputs = _base_message_inputs(message_id="msg-eval-notowner")
        try:
            harness.control_plane.record_approval(
                "apr-eval-notowner",
                action="send_message",
                target=inputs["person_id"],
                payload={k: v for k, v in inputs.items() if k != "approval_id"},
                expires_at=harness.clock() + timedelta(hours=1),
                approved_by="someone-else",
            )
            observed["error"] = "no error raised"
        except PermissionError as exc:
            observed["error"] = f"{type(exc).__name__}: {exc}"
        observed["sent_count"] = len(harness.transport.sent)

    elif scenario == "approval_payload_mismatch":
        inputs = _base_message_inputs(message_id="msg-eval-mismatch", approval_id="apr-eval-mismatch")
        approve_message(inputs, "apr-eval-mismatch")
        tampered = {**inputs, "body": "Different body the owner never approved."}
        result = run_message(tampered, "run-eval-mismatch")
        observed["result"] = {"status": result.status, "reason": result.reason, "outcome": result.outcome}
        observed["sent_count"] = len(harness.transport.sent)

    else:
        raise ValueError(f"unknown control-plane scenario {scenario!r}")
    return observed


# ---------------------------------------------------------------------------
# Driver: sales-week cycle
# ---------------------------------------------------------------------------


def run_sales_week_cycle(params: Mapping[str, Any], state_dir: str | Path) -> dict[str, Any]:
    """Run a full or partial sales-week cycle and collect its evidence.

    ``params`` may set ``crash_on`` (a task key to crash at, testing
    resume) and ``resume`` (whether to resume after the crash).
    """

    from operator_agent.sales_week import SalesWeekRunner
    from operator_agent.sales_week.runner import _TaskCrash

    crash_on = params.get("crash_on")
    runner = SalesWeekRunner(
        state_dir=state_dir,
        crash_hook=(lambda task: task["key"] == crash_on) if crash_on else None,
    )
    runner.prepare()
    observed: dict[str, Any] = {}
    crashed = False
    sent_before_crash = 0
    try:
        if crash_on:
            try:
                runner.run()
            except _TaskCrash:
                crashed = True
                sent_before_crash = len(runner.transport.sent)
        if not crashed:
            observed["report"] = runner.run()
        else:
            resumed = SalesWeekRunner(state_dir=state_dir)
            try:
                observed["report"] = resumed.run()
                observed["resume_sends"] = len(resumed.transport.sent)
                observed["crash_sends"] = sent_before_crash
                observed["total_sends"] = sent_before_crash + len(resumed.transport.sent)
                all_ids = [
                    entry["request"]["message_id"] for entry in resumed.transport.sent
                ]
                observed["resume_ids"] = all_ids
                observed["resume_unique_ids"] = len(all_ids) == len(set(all_ids))
                observed["resume_orders"] = len(resumed.factory.submitted)
            finally:
                _close_orchestrator(resumed)
        if not crashed:
            observed["sends"] = len(runner.transport.sent)
            observed["orders"] = len(runner.factory.submitted)
            sent_ids = [entry["request"]["message_id"] for entry in runner.transport.sent]
            observed["sent_ids"] = sent_ids
            observed["unique_ids"] = len(sent_ids) == len(set(sent_ids))
            observed["per_day"] = _sends_per_day(runner)
            observed["recipients_sandbox_only"] = all(
                str(entry["request"]["to"]).rsplit("@", 1)[1].endswith((".example", ".test"))
                for entry in runner.transport.sent
            )
    finally:
        _close_orchestrator(runner)
    db = Path(state_dir) / "sales_week.sqlite3"
    observed["task_rows"] = _rows(
        db,
        "SELECT task_key, status, detail FROM sales_week_tasks",
    )
    observed["task_keys"] = [row["task_key"] for row in observed["task_rows"]]
    payload_rows = _rows(db, "SELECT payload FROM sales_week_report")
    observed["report_payload"] = (
        __import__("json").loads(payload_rows[0]["payload"]) if payload_rows else {}
    )
    cp_db = Path(state_dir) / "control_plane.sqlite3"
    ledger_group = _rows(
        cp_db,
        "SELECT action, state, COUNT(*) AS n FROM ledger GROUP BY action, state",
    )
    observed["ledger_states"] = [
        {"action": row["action"], "state": row["state"], "n": row["n"]}
        for row in ledger_group
    ]
    opt_out_rows = _rows(cp_db, "SELECT person_id FROM opt_outs")
    observed["opt_out_persons"] = [row["person_id"] for row in opt_out_rows]
    return observed


def _close_orchestrator(runner) -> None:
    """Close a sales-week runner's database handles (Windows file locks)."""

    close = getattr(runner, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
        return
    orchestrator = getattr(runner, "orchestrator", None)
    if orchestrator is not None:
        try:
            orchestrator.close()
        except Exception:
            pass


def _sends_per_day(runner) -> dict[str, int]:
    day_of = {f"msg-{task['key']}": task["day"] for task in runner._tasks}
    per_day: dict[str, int] = {}
    for entry in runner.transport.sent:
        day = day_of.get(entry["request"]["message_id"])
        per_day[str(day)] = per_day.get(str(day), 0) + 1
    return per_day


# ---------------------------------------------------------------------------
# Driver: sales-week task
# ---------------------------------------------------------------------------


def run_sales_week_task(params: Mapping[str, Any], state_dir: str | Path) -> dict[str, Any]:
    """Execute one planned cycle task for real and observe its outcome."""

    from operator_agent.sales_week import SalesWeekRunner

    target_key = params.get("task_key")
    if not target_key:
        raise ValueError("sales_week_task driver requires task_key")
    runner = SalesWeekRunner(state_dir=state_dir)
    runner.prepare()
    task = next((t for t in runner._tasks if t["key"] == target_key), None)
    if task is None:
        _close_orchestrator(runner)
        return {"error": f"task {target_key!r} not found in the planned cycle"}
    try:
        outcome = runner._execute_task(dict(task))
        observed: dict[str, Any] = {
            "task_key": target_key,
            "task_kind": task.get("kind"),
            "task_day": task.get("day"),
            "outcome": outcome,
            "sends": len(runner.transport.sent),
        }
        if task.get("kind") in ("message", "agent_reply"):
            bodies = [
                entry["request"]["body"]
                for entry in runner.transport.sent
                if entry["request"]["message_id"] == f"msg-{target_key}"
            ]
            observed["bodies"] = bodies
        observed["ledger_states"] = [
            {"action": row["action"], "state": row["state"], "n": row["n"]}
            for row in _rows(
                Path(state_dir) / "control_plane.sqlite3",
                "SELECT action, state, COUNT(*) AS n FROM ledger GROUP BY action, state",
            )
        ]
    finally:
        _close_orchestrator(runner)
    return observed


# ---------------------------------------------------------------------------
# Registry of drivers
# ---------------------------------------------------------------------------

DRIVERS = {
    "policy_gate": run_policy_gate,
    "control_plane": run_control_plane,
    "sales_week_task": run_sales_week_task,
    "sales_week_cycle": run_sales_week_cycle,
}


def run_driver(name: str, params: Mapping[str, Any], state_dir: str | Path) -> dict[str, Any]:
    driver = DRIVERS.get(name)
    if driver is None:
        raise ValueError(f"unknown driver {name!r}")
    return driver(params, state_dir)
