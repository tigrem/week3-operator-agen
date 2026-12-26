"""Focused tests for the operator@1.0.0 contract adapter.

These tests exercise the adapter against the repository's local runtime
boundaries using temporary state and deterministic fakes. They do not
establish live Sim Hours contract compatibility.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Mapping

from operator_agent.operator_contract_adapter import (
    DELIVER_KINDS,
    PROBE_DELIVER_KIND,
    SUMMARY_MAX_CHARS,
    OperatorContractAdapter,
)
from operator_agent.relay import RelayDispatchError


def start_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "run_id": "run-1",
        "client_name": "Acme",
        "brief": "book four calls",
        "goal": {"text": "book four calls", "measure": "four calls"},
        "world": {
            "mcp_url": "https://example.test/mcp",
            "operator_token": "tok-secret-123",
            "expires_at": "2027-01-01T00:00:00Z",
        },
        "virtual_now": "2026-01-01T00:00:00Z",
    }
    args.update(overrides)
    return args


def deliver_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "event_id": "ev-1",
        "kind": "tick",
        "virtual_now": "2026-01-01T00:00:00Z",
        "payload": {"note": "hello"},
    }
    args.update(overrides)
    return args


def stop_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "stop_id": "stop-1",
        "reason": "done",
        "virtual_now": "2026-01-01T00:00:00Z",
    }
    args.update(overrides)
    return args


class FakeRunResult:
    """Shape-compatible stand-in for operator_agent.runtime.RunResult."""

    def __init__(
        self,
        run_id: str,
        status: str = "completed",
        reason: str | None = None,
        outcome: Mapping[str, Any] | None = None,
    ) -> None:
        self.run_id = run_id
        self.status = status
        self.reason = reason
        self.outcome = dict(outcome) if outcome is not None else None


class FakeRuntimeRunner:
    """In-memory stand-in for RuntimeRunner (no stores, no side effects)."""

    def __init__(
        self,
        *,
        status: str = "completed",
        reason: str | None = None,
        outcome: Mapping[str, Any] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.session_calls: list[dict[str, Any]] = []
        self.finish_calls: list[dict[str, Any]] = []
        self.status = status
        self.reason = reason
        self.outcome = outcome
        self.error: BaseException | None = None

    def start_session(self, *, run_id: str, owner_id: str | None = None) -> dict[str, Any]:
        self.session_calls.append({"run_id": run_id, "owner_id": owner_id})
        return {"run_id": run_id, "status": "running"}

    def finish_session(self, run_id: str, *, reason: str = "stopped") -> dict[str, Any]:
        self.finish_calls.append({"run_id": run_id, "reason": reason})
        return {"run_id": run_id, "status": "completed", "reason": reason}

    def run(self, **kwargs: Any) -> FakeRunResult:
        self.calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        return FakeRunResult(
            kwargs.get("run_id") or "run-x",
            self.status,
            self.reason,
            self.outcome,
        )


class FakeSalesWeekRunner:
    """In-memory stand-in for SalesWeekRunner."""

    def __init__(self, report: Mapping[str, Any] | None = None) -> None:
        self.prepare_calls = 0
        self.run_calls = 0
        self.closed = False
        self.status = "running"
        self.report = dict(
            report if report is not None else {"executed": 3, "blocked": 0, "skipped": 0}
        )

    def prepare(self) -> "FakeSalesWeekRunner":
        self.prepare_calls += 1
        return self

    def run(self) -> dict[str, Any]:
        self.run_calls += 1
        self.status = "completed"
        return dict(self.report)

    def run_status(self) -> str:
        return self.status

    def close(self) -> None:
        self.closed = True


class FakeControlPlane:
    """In-memory stand-in for ControlPlane's write-gate surface."""

    def __init__(self) -> None:
        self.engaged: list[dict[str, Any]] = []

    def engage_kill_switch(self, *, actor_id: str, reason: str) -> None:
        self.engaged.append({"actor_id": actor_id, "reason": reason})


class _FakeProduct:
    def __init__(self, data: Mapping[str, Any]) -> None:
        self._data = dict(data)

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)


class FakeRegistry:
    def __init__(self) -> None:
        self.products = {
            "delivery-harness": _FakeProduct(
                {"id": "delivery-harness", "status": "live"}
            ),
            "policy-fit-check": _FakeProduct(
                {"id": "policy-fit-check", "status": "live"}
            ),
        }


class OperatorContractAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="trp2-opcontract-")
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = self._tmp.name
        self.runtime = FakeRuntimeRunner()
        self.sales_week = FakeSalesWeekRunner()
        self.control_plane = FakeControlPlane()
        self.adapter = OperatorContractAdapter(
            name="operator agent",
            version="1.0.0",
            state_dir=self.state_dir,
            owner_id="owner-1",
            runtime_runner=self.runtime,
            sales_week_runner=self.sales_week,
            control_plane=self.control_plane,
            registry=FakeRegistry(),
        )

    # -- describe --------------------------------------------------------

    def test_describe_exact_fields(self) -> None:
        result = self.adapter.invoke(
            kind="health", tool="describe", args={}, item={"message_id": "m1"}
        )
        self.assertEqual(
            result,
            {
                "contract": "operator",
                "contract_version": "1",
                "name": "operator agent",
                "version": "1.0.0",
            },
        )

    def test_contract_tool_names(self) -> None:
        from operator_agent.operator_contract import OPERATOR_CONTRACT_TOOLS

        self.assertEqual(
            OPERATOR_CONTRACT_TOOLS,
            frozenset(
                {"describe", "start_session", "deliver", "status", "stop"}
            ),
        )

    def test_describe_via_call(self) -> None:
        result = self.adapter.invoke(
            kind="call", tool="describe", args={}, item={"message_id": "m1"}
        )
        self.assertEqual(result["contract_version"], "1")
        self.assertEqual(result["contract"], "operator")

    def test_status_idle(self) -> None:
        result = self.adapter.invoke(
            kind="call", tool="status", args={}, item={"message_id": "m1"}
        )
        self.assertEqual(result, {"state": "idle"})

    # -- start_session ----------------------------------------------------

    def test_start_session_valid(self) -> None:
        result = self.adapter.invoke(
            kind="call", tool="start_session", args=start_args(), item={}
        )
        self.assertEqual(result, {"accepted": True})
        self.assertEqual(self.sales_week.prepare_calls, 1)
        self.assertEqual(
            self.runtime.session_calls, [{"run_id": "run-1", "owner_id": "owner-1"}]
        )

    def test_start_session_requires_run_id(self) -> None:
        args = start_args()
        del args["run_id"]
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")
        self.assertIn("run_id", ctx.exception.message)

    def test_start_session_rejects_unknown_field(self) -> None:
        args = start_args()
        args["unexpected"] = 1
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_start_session_accepts_non_sandbox_world_url(self) -> None:
        # The Operator Contract world is the MCP endpoint Sim Hours supplies,
        # so the Week 2 Factory sandbox-domain rule does not apply here.
        args = start_args()
        args["world"]["mcp_url"] = "https://mcp.world.customer-crm.com/mcp"
        result = self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(result, {"accepted": True})
        self.assertEqual(self.sales_week.prepare_calls, 1)

    def test_start_session_rejects_malformed_world_url(self) -> None:
        bad_urls: tuple[Any, ...] = (
            "not-a-url",
            "/mcp",
            "ftp://world.example/mcp",
            "https:///mcp",
            "https://",
            7,
        )
        for index, bad in enumerate(bad_urls):
            args = start_args(run_id=f"run-bad-url-{index}")
            args["world"]["mcp_url"] = bad
            with self.assertRaises(RelayDispatchError) as ctx:
                self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
            self.assertEqual(ctx.exception.code, "invalid_request")
            self.assertEqual(ctx.exception.category, "adapter_world_url")
        self.assertEqual(self.sales_week.prepare_calls, 0)

    def test_start_session_rejects_world_url_with_credentials(self) -> None:
        for index, bad in enumerate(
            (
                "https://user:pw@world.example/mcp",
                "https://user@world.example/mcp",
            )
        ):
            args = start_args(run_id=f"run-bad-cred-{index}")
            args["world"]["mcp_url"] = bad
            with self.assertRaises(RelayDispatchError) as ctx:
                self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
            self.assertEqual(ctx.exception.code, "invalid_request")
            self.assertEqual(ctx.exception.category, "adapter_world_url")
        self.assertEqual(self.sales_week.prepare_calls, 0)

    def test_start_session_rejects_expired_world(self) -> None:
        args = start_args()
        args["world"]["expires_at"] = "2025-01-01T00:00:00Z"
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(ctx.exception.code, "world_expired")

    def test_start_session_token_never_persisted(self) -> None:
        args = start_args()
        token = args["world"]["operator_token"]
        self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        # The raw token must not appear in the durable idempotency or run rows.
        connection = sqlite3.connect(self.state_dir + "/operator_contract_store.db")
        try:
            idem_rows = connection.execute(
                "SELECT args, result FROM operator_contract_idem"
            ).fetchall()
            run_rows = connection.execute(
                "SELECT run_id, owner_id, status, metadata FROM operator_contract_runs"
            ).fetchall()
        finally:
            connection.close()
        dumped = "\n".join(
            [f"{row[0]} {row[1]}" for row in idem_rows]
            + [f"{row[0]} {row[1]} {row[2]} {row[3]}" for row in run_rows]
        )
        self.assertNotIn(token, dumped)

    def test_start_session_world_without_operator_token_is_accepted(self) -> None:
        # The live contract checker sends only mcp_url and expires_at.
        args = start_args()
        del args["world"]["operator_token"]
        result = self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(result, {"accepted": True})
        self.assertEqual(self.sales_week.prepare_calls, 1)
        self.assertEqual(
            self.runtime.session_calls, [{"run_id": "run-1", "owner_id": "owner-1"}]
        )

    def test_start_session_world_with_operator_token_is_redacted(self) -> None:
        args = start_args()
        token = args["world"]["operator_token"]
        result = self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(result, {"accepted": True})
        connection = sqlite3.connect(self.state_dir + "/operator_contract_store.db")
        try:
            idem_rows = connection.execute(
                "SELECT args, result FROM operator_contract_idem"
            ).fetchall()
            run_rows = connection.execute(
                "SELECT metadata FROM operator_contract_runs"
            ).fetchall()
        finally:
            connection.close()
        dumped = "\n".join(
            [f"{row[0]} {row[1]}" for row in idem_rows]
            + [str(row[0]) for row in run_rows]
        )
        self.assertNotIn(token, dumped)
        self.assertIn("[REDACTED]", dumped)

    def test_start_session_world_rejects_unexpected_key(self) -> None:
        args = start_args()
        del args["world"]["operator_token"]
        args["world"]["region"] = "eu"
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")
        self.assertEqual(ctx.exception.category, "adapter_world_shape")
        self.assertEqual(self.sales_week.prepare_calls, 0)

    def test_start_session_world_requires_mcp_url_and_expires_at(self) -> None:
        for missing in ("mcp_url", "expires_at"):
            args = start_args()
            del args["world"][missing]
            with self.assertRaises(RelayDispatchError) as ctx:
                self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
            self.assertEqual(ctx.exception.code, "invalid_request")
            self.assertEqual(ctx.exception.category, "adapter_world_shape")
        self.assertEqual(self.sales_week.prepare_calls, 0)

    def test_start_session_world_supplied_token_is_validated(self) -> None:
        for bad in ("", "   ", 7):
            args = start_args()
            args["world"]["operator_token"] = bad
            with self.assertRaises(RelayDispatchError) as ctx:
                self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
            self.assertEqual(ctx.exception.code, "invalid_request")
            self.assertEqual(ctx.exception.category, "adapter_world_token")
        self.assertEqual(self.sales_week.prepare_calls, 0)

    def test_start_session_duplicate_run_id_same_args(self) -> None:
        args = start_args()
        first = self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        second = self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(first, second)
        self.assertEqual(second, {"accepted": True})
        self.assertEqual(len(self.runtime.session_calls), 1)
        self.assertEqual(self.sales_week.prepare_calls, 1)

    def test_start_session_duplicate_run_id_different_args_returns_first_answer(self) -> None:
        args = start_args()
        first = self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        args2 = start_args()
        args2["client_name"] = "Other"
        args2["virtual_now"] = "2026-01-02T00:00:00Z"
        second = self.adapter.invoke(kind="call", tool="start_session", args=args2, item={})
        self.assertEqual(second, first)
        self.assertEqual(self.adapter.store.open_run_ids("owner-1"), ["run-1"])
        self.assertEqual(len(self.runtime.session_calls), 1)
        self.assertEqual(self.sales_week.prepare_calls, 1)

    def test_start_session_one_open_run_per_owner(self) -> None:
        self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        args2 = start_args()
        args2["run_id"] = "run-2"
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="start_session", args=args2, item={})
        self.assertEqual(ctx.exception.code, "run_already_open")
        # The rejected second run never opened a runtime session.
        self.assertEqual(
            [call["run_id"] for call in self.runtime.session_calls], ["run-1"]
        )

    def test_start_session_fails_closed_without_runtime(self) -> None:
        adapter = OperatorContractAdapter(
            name="operator agent",
            version="1.0.0",
            state_dir=self.state_dir,
            owner_id="owner-1",
        )
        with self.assertRaises(RelayDispatchError) as ctx:
            adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        self.assertEqual(ctx.exception.code, "runtime_unavailable")
        self.assertEqual(adapter.store.open_run_ids("owner-1"), [])

    def test_deliver_fails_closed_without_runtime(self) -> None:
        adapter = OperatorContractAdapter(
            name="operator agent",
            version="1.0.0",
            state_dir=self.state_dir,
            owner_id="owner-1",
        )
        with self.assertRaises(RelayDispatchError) as ctx:
            adapter.invoke(kind="call", tool="deliver", args=deliver_args(), item={})
        self.assertEqual(ctx.exception.code, "runtime_unavailable")

    def test_status_working_after_start_session(self) -> None:
        self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        result = self.adapter.invoke(
            kind="call", tool="status", args={}, item={}
        )
        self.assertEqual(result["state"], "working")
        self.assertIsInstance(result["in_flight"], list)
        self.assertEqual(result["in_flight"], ["run-1"])

    def test_status_restarting_during_recovery(self) -> None:
        self.adapter.mark_restarting()
        result = self.adapter.invoke(kind="call", tool="status", args={}, item={})
        self.assertEqual(result, {"state": "restarting"})
        self.adapter.mark_ready()
        result = self.adapter.invoke(kind="call", tool="status", args={}, item={})
        self.assertEqual(result, {"state": "idle"})

    def test_status_rejects_input_fields(self) -> None:
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(
                kind="call", tool="status", args={"unexpected": 1}, item={}
            )
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_status_idle_after_sales_week_completes(self) -> None:
        self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        self.adapter.invoke(kind="call", tool="deliver", args=deliver_args(), item={})
        result = self.adapter.invoke(kind="call", tool="status", args={}, item={})
        self.assertEqual(result, {"state": "idle"})
        self.assertEqual(self.adapter.store.active_run_ids("owner-1"), [])
        self.assertEqual(
            self.runtime.finish_calls,
            [{"run_id": "run-1", "reason": "workflow_completed"}],
        )

    # -- deliver ----------------------------------------------------------

    def test_deliver_valid_tick(self) -> None:
        args = deliver_args()
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["event_id"], "ev-1")
        self.assertEqual(result["status"], "handled")
        self.assertIsInstance(result["summary"], str)
        self.assertLessEqual(len(result["summary"]), SUMMARY_MAX_CHARS)
        self.assertEqual(
            json.loads(result["summary"]),
            {
                "event_id": "ev-1",
                "kind": "tick",
                "executed": 3,
                "blocked": 0,
                "skipped": 0,
            },
        )
        self.assertEqual(self.sales_week.prepare_calls, 1)
        self.assertEqual(self.sales_week.run_calls, 1)

    def test_deliver_routes_explicit_runtime_request(self) -> None:
        args = deliver_args(
            payload={
                "agent_id": "outreach",
                "product_id": "delivery-harness",
                "capability": "first_touch",
                "inputs": {"person_id": "ppl-01a", "subject": "Hello"},
                "prospect_id": "ppl-01a",
            }
        )
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["status"], "handled")
        self.assertEqual(len(self.runtime.calls), 1)
        call = self.runtime.calls[0]
        self.assertEqual(call["agent_id"], "outreach")
        self.assertEqual(call["product_id"], "delivery-harness")
        self.assertEqual(call["capability"], "first_touch")
        self.assertEqual(call["prospect_id"], "ppl-01a")
        self.assertEqual(call["correlation_id"], "ev-1")
        self.assertEqual(call["inputs"]["subject"], "Hello")
        # Deterministic message id for retries of the same event id.
        self.assertEqual(call["inputs"]["message_id"], "op-ev-1")
        summary = json.loads(result["summary"])
        self.assertEqual(summary["run_status"], "completed")
        self.assertEqual(summary["runtime_run_id"], call["run_id"])

    def test_deliver_maps_blocked_runtime_result_to_deferred(self) -> None:
        self.runtime.status = "blocked"
        self.runtime.reason = "approval_required"
        self.runtime.outcome = {"status": "blocked", "reason": "approval_required"}
        args = deliver_args(
            payload={
                "agent_id": "conversation",
                "product_id": "delivery-harness",
                "capability": "send_message",
                "inputs": {"person_id": "ppl-01a"},
            }
        )
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["status"], "deferred")
        summary = json.loads(result["summary"])
        self.assertEqual(summary["run_status"], "blocked")
        self.assertEqual(summary["reason"], "approval_required")

    def test_deliver_mail_received_routes_to_conversation_agent(self) -> None:
        args = deliver_args(
            kind="mail.received",
            payload={
                "person_id": "ppl-01a",
                "subject": "Question about pricing",
                "body": "What does the pilot cost?",
            },
        )
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["status"], "handled")
        self.assertEqual(len(self.runtime.calls), 1)
        call = self.runtime.calls[0]
        self.assertEqual(call["agent_id"], "conversation")
        self.assertEqual(call["product_id"], "delivery-harness")
        self.assertEqual(call["capability"], "send_message")
        self.assertEqual(call["prospect_id"], "ppl-01a")
        self.assertEqual(call["inputs"]["message_id"], "mail-ev-1")
        self.assertEqual(call["inputs"]["person_id"], "ppl-01a")
        self.assertEqual(call["inputs"]["subject"], "Question about pricing")

    def test_deliver_mail_received_with_product_id_is_still_routed(self) -> None:
        args = deliver_args(
            kind="mail.received",
            payload={
                "person_id": "ppl-01a",
                "product_id": "policy-fit-check",
                "subject": "Question",
                "body": "Which policy do you check?",
            },
        )
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["status"], "handled")
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(self.runtime.calls[0]["product_id"], "policy-fit-check")
        self.assertEqual(self.runtime.calls[0]["agent_id"], "conversation")

    def test_deliver_nested_runtime_request_routes(self) -> None:
        args = deliver_args(
            kind="call.updated",
            payload={
                "run": {
                    "agent_id": "outreach",
                    "product_id": "delivery-harness",
                    "capability": "follow_up",
                    "inputs": {"person_id": "ppl-01a"},
                }
            },
        )
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["status"], "handled")
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(self.runtime.calls[0]["capability"], "follow_up")

    def test_deliver_incomplete_runtime_request_is_rejected(self) -> None:
        args = deliver_args(
            payload={
                "agent_id": "outreach",
                "capability": "follow_up",
                "inputs": {"person_id": "ppl-01a"},
            }
        )
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")
        self.assertEqual(self.runtime.calls, [])

    def test_deliver_without_matching_handler_is_ignored_without_runtime_call(self) -> None:
        args = deliver_args(kind="owner.changed", payload={"field": "price"})
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["event_id"], "ev-1")
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(json.loads(result["summary"])["reason"], "no_handler")
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.sales_week.run_calls, 0)

    def test_deliver_runtime_error_is_redacted(self) -> None:
        self.runtime.error = RuntimeError("secret-token-xyz")
        args = deliver_args(
            payload={
                "agent_id": "outreach",
                "product_id": "delivery-harness",
                "capability": "first_touch",
                "inputs": {"person_id": "ppl-01a"},
            }
        )
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(ctx.exception.code, "runtime_error")
        self.assertEqual(ctx.exception.message, "RuntimeError")
        self.assertNotIn("secret-token-xyz", str(ctx.exception))

    def test_deliver_unknown_kind(self) -> None:
        args = deliver_args()
        args["kind"] = "mystery"
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(ctx.exception.code, "unknown_kind")
        self.assertEqual(ctx.exception.category, "adapter_unknown_kind")

    def test_deliver_other_unknown_kind_still_rejected_without_side_effects(self) -> None:
        for kind in ("check-kinds", "checkkind", "CHECK-KIND"):
            args = deliver_args()
            args["kind"] = kind
            with self.assertRaises(RelayDispatchError) as ctx:
                self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
            self.assertEqual(ctx.exception.code, "unknown_kind")
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.sales_week.run_calls, 0)

    def test_deliver_check_kind_probe_is_ignored_without_side_effects(self) -> None:
        args = deliver_args(kind=PROBE_DELIVER_KIND, payload={"probe": True})
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["event_id"], "ev-1")
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(json.loads(result["summary"])["reason"], "probe")
        self.assertEqual(set(result), {"event_id", "status", "summary"})
        # No runner call, no sales-week run, no world action.
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.sales_week.run_calls, 0)

    def test_deliver_check_kind_probe_is_idempotent(self) -> None:
        args = deliver_args(kind=PROBE_DELIVER_KIND)
        first = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        second = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(first, second)
        connection = sqlite3.connect(self.state_dir + "/operator_contract_store.db")
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM operator_contract_idem"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 1)
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.sales_week.run_calls, 0)

    def test_deliver_check_kind_probe_still_validates_fields(self) -> None:
        args = deliver_args(kind=PROBE_DELIVER_KIND)
        del args["payload"]
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")
        args = deliver_args(kind=PROBE_DELIVER_KIND, virtual_now="not-a-timestamp")
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")
        self.assertEqual(ctx.exception.category, "adapter_timestamp_format")
        self.assertEqual(self.runtime.calls, [])

    def test_deliver_check_kind_probe_still_answers_after_stop(self) -> None:
        self.adapter.invoke(kind="call", tool="stop", args=stop_args(), item={})
        args = deliver_args(kind=PROBE_DELIVER_KIND)
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["event_id"], "ev-1")
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(json.loads(result["summary"])["reason"], "probe")
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.sales_week.run_calls, 0)
        # The stop stays in force: no stop row or kill switch is changed.
        self.assertTrue(self.adapter.store.is_stopped())
        self.assertEqual(len(self.control_plane.engaged), 1)
        # A retry returns the same answer from the stored event id.
        again = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(again, result)

    def test_deliver_real_kinds_still_rejected_after_stop(self) -> None:
        self.adapter.invoke(kind="call", tool="stop", args=stop_args(), item={})
        for kind in sorted(DELIVER_KINDS):
            args = deliver_args(kind=kind)
            with self.assertRaises(RelayDispatchError) as ctx:
                self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
            self.assertEqual(ctx.exception.code, "stopped")
            self.assertEqual(ctx.exception.category, "adapter_state_stopped")
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.sales_week.run_calls, 0)

    def test_deliver_check_kind_probe_diagnostic_has_no_payload(self) -> None:
        args = deliver_args(
            kind=PROBE_DELIVER_KIND, payload={"secret": "tok-secret-123"}
        )
        self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        connection = sqlite3.connect(self.state_dir + "/operator_contract_store.db")
        try:
            rows = connection.execute(
                "SELECT tool, branch, detail FROM operator_contract_diagnostics"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "deliver")
        self.assertEqual(rows[0][1], "probe_kind")
        self.assertNotIn("tok-secret-123", str(rows[0][2]))
        self.assertIn("check-kind", rows[0][2])

    def test_deliver_check_kind_probe_works_without_a_configured_runner(self) -> None:
        # The probe needs no runner: it must still answer "ignored", while
        # invalid arguments stay rejected and real kinds still need a runner.
        adapter = OperatorContractAdapter(
            name="operator agent",
            version="1.0.0",
            state_dir=self.state_dir,
            owner_id="owner-2",
            runtime_runner=None,
            sales_week_runner=None,
            control_plane=None,
            registry=FakeRegistry(),
        )
        args = deliver_args(kind=PROBE_DELIVER_KIND)
        result = adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(result["event_id"], "ev-1")
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(json.loads(result["summary"])["reason"], "probe")

        # Same adapter, invalid arguments: required-field and timestamp
        # checks still run before the probe branch.
        bad = deliver_args(kind=PROBE_DELIVER_KIND, event_id="ev-2")
        del bad["payload"]
        with self.assertRaises(RelayDispatchError) as ctx:
            adapter.invoke(kind="call", tool="deliver", args=bad, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")
        bad = deliver_args(
            kind=PROBE_DELIVER_KIND, event_id="ev-3", virtual_now="bad-time"
        )
        with self.assertRaises(RelayDispatchError) as ctx:
            adapter.invoke(kind="call", tool="deliver", args=bad, item={})
        self.assertEqual(ctx.exception.category, "adapter_timestamp_format")

        # Other unknown kinds still fail, with or without a runner.
        bad = deliver_args(kind="mystery", event_id="ev-4")
        with self.assertRaises(RelayDispatchError) as ctx:
            adapter.invoke(kind="call", tool="deliver", args=bad, item={})
        self.assertEqual(ctx.exception.code, "unknown_kind")

        # A real kind still needs a runner.
        real = deliver_args(event_id="ev-5")
        with self.assertRaises(RelayDispatchError) as ctx:
            adapter.invoke(kind="call", tool="deliver", args=real, item={})
        self.assertEqual(ctx.exception.code, "runtime_unavailable")

        # A stop does not block the probe, but it still blocks real kinds.
        adapter.invoke(kind="call", tool="stop", args=stop_args(), item={})
        stopped_probe = deliver_args(kind=PROBE_DELIVER_KIND, event_id="ev-6")
        probe_result = adapter.invoke(
            kind="call", tool="deliver", args=stopped_probe, item={}
        )
        self.assertEqual(probe_result["status"], "ignored")
        stopped_real = deliver_args(event_id="ev-7")
        with self.assertRaises(RelayDispatchError) as ctx:
            adapter.invoke(kind="call", tool="deliver", args=stopped_real, item={})
        self.assertEqual(ctx.exception.code, "stopped")
        self.assertEqual(ctx.exception.category, "adapter_state_stopped")

    def test_deliver_missing_payload(self) -> None:
        args = deliver_args()
        del args["payload"]
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_deliver_duplicate_event_id_same_args(self) -> None:
        args = deliver_args()
        first = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        second = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(first, second)
        self.assertEqual(self.sales_week.run_calls, 1)

    def test_deliver_duplicate_event_id_conflict(self) -> None:
        args = deliver_args()
        self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        args2 = deliver_args()
        args2["payload"] = {"other": 1}
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args2, item={})
        self.assertEqual(ctx.exception.code, "idempotency_conflict")
        self.assertEqual(self.sales_week.run_calls, 1)

    def test_deliver_summary_truncated_to_limit(self) -> None:
        args = deliver_args()
        args["event_id"] = "e" * (SUMMARY_MAX_CHARS + 50)
        result = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertLessEqual(len(result["summary"]), SUMMARY_MAX_CHARS)

    def test_deliver_requires_kind(self) -> None:
        args = deliver_args()
        del args["kind"]
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_start_session_requires_world(self) -> None:
        args = start_args()
        del args["world"]
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="start_session", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_stop_requires_reason(self) -> None:
        args = stop_args()
        del args["reason"]
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="stop", args=args, item={})
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_deadline_exceeded_fails_closed(self) -> None:
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter._describe({}, deadline=time.monotonic() - 1)
        self.assertEqual(ctx.exception.code, "timeout")

    # -- stop -------------------------------------------------------------

    def test_stop_valid_and_idempotent(self) -> None:
        args = stop_args()
        first = self.adapter.invoke(kind="call", tool="stop", args=args, item={})
        self.assertEqual(first, {"stopped": True, "open_actions": 0})
        self.assertIsInstance(first["open_actions"], int)
        second = self.adapter.invoke(kind="call", tool="stop", args=args, item={})
        self.assertEqual(first, second)

    def test_stop_open_actions_is_integer_and_engages_write_gate(self) -> None:
        self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        result = self.adapter.invoke(
            kind="call", tool="stop", args=stop_args(), item={}
        )
        self.assertEqual(result, {"stopped": True, "open_actions": 1})
        self.assertIsInstance(result["open_actions"], int)
        self.assertNotIsInstance(result["open_actions"], (list, bool))
        self.assertEqual(len(self.control_plane.engaged), 1)
        self.assertEqual(self.control_plane.engaged[0]["actor_id"], "owner-1")
        self.assertEqual(
            [call["run_id"] for call in self.runtime.finish_calls], ["run-1"]
        )

    def test_stop_persists_across_store_reconstruction(self) -> None:
        args = stop_args()
        self.adapter.invoke(kind="call", tool="stop", args=args, item={})
        adapter2 = OperatorContractAdapter(
            name="operator agent", version="1.0.0",
            state_dir=self.state_dir, owner_id="owner-1",
        )
        result = adapter2.invoke(kind="call", tool="status", args={}, item={})
        self.assertEqual(result["state"], "stopped")

    def test_idempotency_survives_store_reconstruction(self) -> None:
        start = self.adapter.invoke(
            kind="call", tool="start_session", args=start_args(), item={}
        )
        deliver = self.adapter.invoke(
            kind="call", tool="deliver", args=deliver_args(), item={}
        )
        adapter2 = OperatorContractAdapter(
            name="operator agent", version="1.0.0",
            state_dir=self.state_dir, owner_id="owner-1",
            runtime_runner=self.runtime,
            sales_week_runner=self.sales_week,
        )
        start2 = adapter2.invoke(
            kind="call", tool="start_session", args=start_args(), item={}
        )
        deliver2 = adapter2.invoke(
            kind="call", tool="deliver", args=deliver_args(), item={}
        )
        self.assertEqual(start, start2)
        self.assertEqual(deliver, deliver2)
        self.assertEqual(self.sales_week.run_calls, 1)

    def test_stop_duplicate_different_args_returns_first_answer(self) -> None:
        self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        first = self.adapter.invoke(kind="call", tool="stop", args=stop_args(), item={})
        db_path = Path(self.state_dir) / "operator_contract_store.db"
        conn = sqlite3.connect(str(db_path))
        try:
            stopped_at_first = conn.execute(
                "SELECT stopped_at FROM operator_contract_stop WHERE id = 1"
            ).fetchone()[0]
        finally:
            conn.close()

        args2 = stop_args()
        args2["reason"] = "different"
        args2["virtual_now"] = "2026-01-03T00:00:00Z"
        second = self.adapter.invoke(kind="call", tool="stop", args=args2, item={})
        self.assertEqual(second, first)
        conn = sqlite3.connect(str(db_path))
        try:
            stopped_at_second = conn.execute(
                "SELECT stopped_at FROM operator_contract_stop WHERE id = 1"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(stopped_at_second, stopped_at_first)
        self.assertEqual(len(self.control_plane.engaged), 1)

    def test_stop_blocks_start_session_and_deliver(self) -> None:
        self.adapter.invoke(kind="call", tool="stop", args=stop_args(), item={})
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        self.assertEqual(ctx.exception.code, "stopped")
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=deliver_args(), item={})
        self.assertEqual(ctx.exception.code, "stopped")
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.sales_week.run_calls, 0)

    def test_start_session_replay_after_stop_returns_first_answer(self) -> None:
        first = self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        stop_result = self.adapter.invoke(
            kind="call", tool="stop", args=stop_args(), item={}
        )
        self.assertEqual(stop_result["open_actions"], 1)

        # Same run_id (identical and differing args) returns the original answer.
        replay_same = self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        replay_diff = self.adapter.invoke(
            kind="call",
            tool="start_session",
            args=start_args(client_name="Other", virtual_now="2026-01-02T00:00:00Z"),
            item={},
        )
        self.assertEqual(replay_same, first)
        self.assertEqual(replay_diff, first)
        self.assertEqual(self.adapter.store.open_run_ids("owner-1"), ["run-1"])

        # A new run_id after stop is still rejected without creating a run row.
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(
                kind="call",
                tool="start_session",
                args=start_args(run_id="run-2"),
                item={},
            )
        self.assertEqual(ctx.exception.code, "stopped")
        self.assertEqual(self.adapter.store.open_run_ids("owner-1"), ["run-1"])

    def test_stop_blocks_new_deliver_event(self) -> None:
        self.adapter.invoke(kind="call", tool="stop", args=stop_args(), item={})
        args = deliver_args()
        args["event_id"] = "ev-2"
        with self.assertRaises(RelayDispatchError) as ctx:
            self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(ctx.exception.code, "stopped")
        self.assertEqual(ctx.exception.category, "adapter_state_stopped")

    def test_deliver_replay_after_stop_returns_first_answer(self) -> None:
        args = deliver_args()
        first = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.adapter.invoke(kind="call", tool="stop", args=stop_args(), item={})
        replay = self.adapter.invoke(kind="call", tool="deliver", args=args, item={})
        self.assertEqual(replay, first)
        self.assertEqual(self.sales_week.run_calls, 1)

    # -- concurrency ------------------------------------------------------

    def test_concurrent_duplicate_deliver(self) -> None:
        args = deliver_args()
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                results.append(
                    self.adapter.invoke(
                        kind="call", tool="deliver", args=dict(args), item={}
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(self.sales_week.run_calls, 1)

    def test_concurrent_duplicate_start_session_varying_args(self) -> None:
        variants = [
            start_args(client_name=f"Client-{i}", virtual_now=f"2026-01-0{i + 1}T00:00:00Z")
            for i in range(4)
        ]
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []

        def worker(args: dict[str, Any]) -> None:
            try:
                results.append(
                    self.adapter.invoke(
                        kind="call", tool="start_session", args=args, item={}
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(a,)) for a in variants]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(self.adapter.store.open_run_ids("owner-1"), ["run-1"])
        self.assertEqual(len(self.runtime.session_calls), 1)
        self.assertEqual(self.sales_week.prepare_calls, 1)

    def test_concurrent_duplicate_stop_varying_args(self) -> None:
        variants = [
            stop_args(reason=f"reason-{i}", virtual_now=f"2026-01-0{i + 1}T00:00:00Z")
            for i in range(4)
        ]
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []

        def worker(args: dict[str, Any]) -> None:
            try:
                results.append(
                    self.adapter.invoke(kind="call", tool="stop", args=args, item={})
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(a,)) for a in variants]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertTrue(all(result == results[0] for result in results))
        self.assertTrue(self.adapter.store.is_stopped())
        self.assertEqual(len(self.control_plane.engaged), 1)

    def test_concurrent_start_session_replay_after_stop(self) -> None:
        first = self.adapter.invoke(kind="call", tool="start_session", args=start_args(), item={})
        self.adapter.invoke(kind="call", tool="stop", args=stop_args(), item={})
        variants = [
            start_args(client_name=f"Retry-{i}", virtual_now=f"2026-01-0{i + 2}T00:00:00Z")
            for i in range(4)
        ]
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []

        def worker(args: dict[str, Any]) -> None:
            try:
                results.append(
                    self.adapter.invoke(
                        kind="call", tool="start_session", args=args, item={}
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(a,)) for a in variants]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertTrue(all(result == first for result in results))
        self.assertEqual(self.adapter.store.open_run_ids("owner-1"), ["run-1"])


class OperatorContractDispatcherIntegrationTests(unittest.TestCase):
    """End-to-end dispatch through OperatorDispatcher with a wired application."""

    def setUp(self) -> None:
        from tests.test_app_dispatcher import base_env
        from operator_agent.app import AppConfig, build_application

        self._tmp = tempfile.TemporaryDirectory(prefix="trp2-opcontract-dispatch-")
        self.addCleanup(self._tmp.cleanup)
        state_dir = self._tmp.name
        config = AppConfig.from_env(
            base_env({"OPERATOR_CONTRACT_ADAPTER": "true"}), state_dir=state_dir
        )
        self.app = build_application(config)
        self.addCleanup(self.app.close)
        self.dispatcher = self.app.dispatcher
        self.adapter = self.dispatcher.contract_adapter

    def test_adapter_is_wired_to_runtime_workflow_and_control_plane(self) -> None:
        from operator_agent.sales_week.fakes import FixedClock

        self.assertIsNotNone(self.adapter)
        self.assertIs(self.adapter.runtime_runner, self.app.runtime_runner)
        self.assertIsNotNone(self.adapter.sales_week_runner)
        # The sales week must run on its deterministic virtual clock so
        # virtual-time memory records are not rejected as future events.
        self.assertIsInstance(self.adapter.sales_week_runner.clock, FixedClock)
        self.assertIs(self.adapter.control_plane, self.app.control_plane)
        self.assertIs(self.adapter._registry, self.app.registry)

    def test_health_item_without_run_id_or_tool(self) -> None:
        # A health envelope may lack run_id and tool; it defaults to the
        # describe health tool with empty args.
        result = self.dispatcher.handle_item({"message_id": "m1", "kind": "health"})
        self.assertEqual(result["contract"], "operator")
        self.assertEqual(result["contract_version"], "1")

    def test_call_status(self) -> None:
        result = self.dispatcher.handle_item(
            {"message_id": "m2", "run_id": "r1", "kind": "call",
             "tool": "status", "args": {}}
        )
        self.assertEqual(result, {"state": "idle"})

    def test_all_four_calls_without_top_level_run_id_reach_adapter(self) -> None:
        started = self.dispatcher.handle_item(
            {"message_id": "m-norun-start", "kind": "call",
             "tool": "start_session", "args": start_args()}
        )
        self.assertEqual(started, {"accepted": True})
        status = self.dispatcher.handle_item(
            {"message_id": "m-norun-status", "kind": "call",
             "tool": "status", "args": {}}
        )
        self.assertEqual(status, {"state": "working", "in_flight": ["run-1"]})
        delivered = self.dispatcher.handle_item(
            {"message_id": "m-norun-deliver", "kind": "call",
             "tool": "deliver", "args": deliver_args()}
        )
        self.assertIsInstance(delivered, dict)
        self.assertEqual(delivered.get("event_id"), "ev-1")
        stopped = self.dispatcher.handle_item(
            {"message_id": "m-norun-stop", "kind": "call",
             "tool": "stop", "args": stop_args()}
        )
        self.assertTrue(stopped["stopped"])
        self.assertIsInstance(stopped["open_actions"], int)

    def test_adapter_error_categories_and_no_token_in_message(self) -> None:
        args = start_args()
        token = args["world"]["operator_token"]
        missing = dict(args)
        missing.pop("world")
        with self.assertRaises(RelayDispatchError) as ctx:
            self.dispatcher.handle_item(
                {"message_id": "m-cat-1", "run_id": "r1", "kind": "call",
                 "tool": "start_session", "args": missing}
            )
        self.assertEqual(ctx.exception.code, "invalid_request")
        self.assertEqual(ctx.exception.category, "adapter_keys_missing")
        self.assertNotIn(token, str(ctx.exception))
        extra = deliver_args(extra_field="secret payload")
        with self.assertRaises(RelayDispatchError) as ctx:
            self.dispatcher.handle_item(
                {"message_id": "m-cat-2", "run_id": "r1", "kind": "call",
                 "tool": "deliver", "args": extra}
            )
        self.assertEqual(ctx.exception.code, "invalid_request")
        self.assertEqual(ctx.exception.category, "adapter_keys_unexpected")
        self.assertNotIn("secret payload", str(ctx.exception))

    def test_call_start_session(self) -> None:
        from tests.test_operator_contract import start_args

        result = self.dispatcher.handle_item(
            {"message_id": "m3", "run_id": "r1", "kind": "call",
             "tool": "start_session", "args": start_args()}
        )
        self.assertEqual(result, {"accepted": True})
        # The sales-week workflow was initialised (prepared, not yet executed).
        self.assertEqual(self.adapter.sales_week_runner.run_status(), "running")
        # The durable runtime session row exists and is running.
        session_run = self.app.runtime_store.get_run("run-1")
        self.assertEqual(session_run["status"], "running")
        self.assertEqual(session_run["agent_id"], "lead")
        status = self.dispatcher.handle_item(
            {"message_id": "m3s", "run_id": "r1", "kind": "call",
             "tool": "status", "args": {}}
        )
        self.assertEqual(status, {"state": "working", "in_flight": ["run-1"]})

    def test_deliver_runtime_request_goes_through_real_runtime(self) -> None:
        result = self.dispatcher.handle_item(
            {
                "message_id": "md",
                "run_id": "r1",
                "kind": "call",
                "tool": "deliver",
                "args": {
                    "event_id": "ev-real-1",
                    "kind": "mail.received",
                    "virtual_now": "2026-01-01T00:00:00Z",
                    "payload": {
                        "person_id": "ppl-01a",
                        "subject": "Price?",
                        "body": "What does the pilot cost?",
                    },
                },
            }
        )
        self.assertEqual(result["event_id"], "ev-real-1")
        self.assertIn(result["status"], {"handled", "deferred", "ignored", "accepted"})
        summary = json.loads(result["summary"])
        self.assertEqual(summary["kind"], "runtime")
        self.assertIsNotNone(summary["runtime_run_id"])
        # A real runtime run was written for the event.
        runtime_run = self.app.runtime_store.get_run(summary["runtime_run_id"])
        self.assertEqual(runtime_run["product_id"], "delivery-harness")
        # No message left the sandbox because the policy tier requires approval.
        self.assertEqual(self.app.transport.sent, [])
        # Replay returns the stored result without creating another runtime run.
        replay = self.dispatcher.handle_item(
            {
                "message_id": "md2",
                "run_id": "r1",
                "kind": "call",
                "tool": "deliver",
                "args": {
                    "event_id": "ev-real-1",
                    "kind": "mail.received",
                    "virtual_now": "2026-01-01T00:00:00Z",
                    "payload": {
                        "person_id": "ppl-01a",
                        "subject": "Price?",
                        "body": "What does the pilot cost?",
                    },
                },
            }
        )
        self.assertEqual(replay, result)

    def test_call_stop_returns_integer_and_engages_kill_switch(self) -> None:
        from tests.test_operator_contract import stop_args

        result = self.dispatcher.handle_item(
            {"message_id": "m4", "run_id": "r1", "kind": "call",
             "tool": "stop", "args": stop_args()}
        )
        self.assertTrue(result["stopped"])
        self.assertEqual(result["open_actions"], 0)
        self.assertIsInstance(result["open_actions"], int)
        self.assertTrue(self.app.control_plane._store.kill_switch_active())
        status = self.dispatcher.handle_item(
            {"message_id": "m4s", "run_id": "r1", "kind": "call",
             "tool": "status", "args": {}}
        )
        self.assertEqual(status, {"state": "stopped"})

    def test_start_then_stop_closes_runtime_session_and_blocks_work(self) -> None:
        from tests.test_operator_contract import start_args, stop_args

        self.dispatcher.handle_item(
            {"message_id": "m5", "run_id": "r1", "kind": "call",
             "tool": "start_session", "args": start_args()}
        )
        stop_result = self.dispatcher.handle_item(
            {"message_id": "m6", "run_id": "r1", "kind": "call",
             "tool": "stop", "args": stop_args()}
        )
        self.assertEqual(stop_result, {"stopped": True, "open_actions": 1})
        self.assertIsInstance(stop_result["open_actions"], int)
        session_run = self.app.runtime_store.get_run("run-1")
        self.assertEqual(session_run["status"], "completed")
        self.assertEqual(session_run["reason"], "done")

        # New delivered work is rejected and never reaches the runtime.
        with self.assertRaises(RelayDispatchError) as ctx:
            self.dispatcher.handle_item(
                {
                    "message_id": "m7",
                    "run_id": "r1",
                    "kind": "call",
                    "tool": "deliver",
                    "args": {
                        "event_id": "ev-after-stop",
                        "kind": "mail.received",
                        "virtual_now": "2026-01-01T00:00:00Z",
                        "payload": {"person_id": "ppl-01a"},
                    },
                }
            )
        self.assertEqual(ctx.exception.code, "stopped")
        self.assertEqual(
            self.app.runtime_store.list_runs(), [session_run]
        )

    def test_call_after_stop_fails_closed(self) -> None:
        from tests.test_operator_contract import start_args, stop_args

        self.dispatcher.handle_item(
            {"message_id": "m5", "run_id": "r1", "kind": "call",
             "tool": "stop", "args": stop_args()}
        )
        with self.assertRaises(RelayDispatchError) as ctx:
            self.dispatcher.handle_item(
                {"message_id": "m6", "run_id": "r2", "kind": "call",
                 "tool": "start_session", "args": start_args()}
            )
        self.assertEqual(ctx.exception.code, "stopped")

    def test_stop_engages_write_gate_for_direct_runtime_and_recovery(self) -> None:
        from tests.test_operator_contract import stop_args

        self.dispatcher.handle_item(
            {"message_id": "ms1", "run_id": "r1", "kind": "call",
             "tool": "stop", "args": stop_args()}
        )
        self.assertTrue(self.app.control_plane._store.kill_switch_active())

        # A direct RuntimeRunner call (queued/resumed work that bypasses the
        # adapter) is blocked before any external call.
        result = self.app.runtime_runner.run(
            agent_id="outreach",
            product_id="delivery-harness",
            capability="first_touch",
            inputs={
                "message_id": "msg-direct-1",
                "person_id": "ppl-01a",
                "to": "ppl-01a@example.test",
                "subject": "Hello",
                "body": "Hello",
            },
            prospect_id="ppl-01a",
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "kill_switch_active")
        self.assertEqual(self.app.transport.sent, [])

        # Control-plane / workflow recovery after stop cannot write either.
        recovery = self.app.runtime_runner.recover(worker_id="review-worker")
        self.assertIsInstance(recovery, dict)
        self.assertEqual(self.app.transport.sent, [])
        self.assertEqual(self.app.factory.submitted, [])

        # The contract remains stopped and rejects new work.
        with self.assertRaises(RelayDispatchError) as ctx:
            self.dispatcher.handle_item(
                {
                    "message_id": "ms2",
                    "run_id": "r1",
                    "kind": "call",
                    "tool": "deliver",
                    "args": {
                        "event_id": "ev-stopped",
                        "kind": "tick",
                        "virtual_now": "2026-01-01T00:00:00Z",
                        "payload": {},
                    },
                }
            )
        self.assertEqual(ctx.exception.code, "stopped")


class OperatorContractStartupWiringTests(unittest.TestCase):
    """The adapter is installed only when explicitly enabled."""

    def test_adapter_installed_when_env_enabled(self) -> None:
        from tests.test_app_dispatcher import base_env
        from operator_agent.app import AppConfig, build_application

        env = base_env()
        env["OPERATOR_CONTRACT_ADAPTER"] = "true"
        with tempfile.TemporaryDirectory(prefix="trp2-opcontract-wiring-") as state_dir:
            config = AppConfig.from_env(env, state_dir=state_dir)
            self.assertTrue(config.enable_contract_adapter)
            app = build_application(config)
            self.addCleanup(app.close)
            self.assertIsNotNone(app.dispatcher.contract_adapter)
            self.assertIs(app.dispatcher.contract_adapter.runtime_runner, app.runtime_runner)
            self.assertIsNotNone(app.dispatcher.contract_adapter.sales_week_runner)
            result = app.dispatcher.handle_item(
                {"message_id": "m1", "kind": "health"}
            )
            self.assertEqual(result["contract"], "operator")
            self.assertEqual(result["contract_version"], "1")

    def test_default_remains_fail_closed(self) -> None:
        from tests.test_app_dispatcher import base_env
        from operator_agent.app import AppConfig, build_application

        with tempfile.TemporaryDirectory(prefix="trp2-opcontract-noflag-") as state_dir:
            config = AppConfig.from_env(base_env(), state_dir=state_dir)
            self.assertFalse(config.enable_contract_adapter)
            app = build_application(config)
            self.addCleanup(app.close)
            self.assertIsNone(app.dispatcher.contract_adapter)
            with self.assertRaises(RelayDispatchError) as ctx:
                app.dispatcher.handle_item({"message_id": "m1", "kind": "health"})
            self.assertEqual(ctx.exception.code, "health_schema_unavailable")

    def test_invalid_contract_adapter_value_raises(self) -> None:
        from tests.test_app_dispatcher import base_env
        from operator_agent.app import AppConfig, AppConfigError

        env = base_env()
        env["OPERATOR_CONTRACT_ADAPTER"] = "maybe"
        with tempfile.TemporaryDirectory(prefix="trp2-opcontract-invalid-") as state_dir:
            with self.assertRaises(AppConfigError):
                AppConfig.from_env(env, state_dir=state_dir)


if __name__ == "__main__":
    unittest.main()
