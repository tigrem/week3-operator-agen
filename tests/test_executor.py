"""Shared, registry-driven executor tests for Step 3."""

from __future__ import annotations

import inspect
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from operator_agent import executor as executor_module
from operator_agent.executor import SharedExecutor
from operator_agent.registry import DEFAULT_REGISTRY_DIR, load_registry


class SharedExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = load_registry()
        self.executor = SharedExecutor(self.registry)

    def test_same_executor_plans_both_products_without_product_branching(self):
        first = self.executor.execute(
            "delivery-harness",
            "pilot_order",
            {
                "pilot_id": "pilot-fernway",
                "client_name": "Fernway Outfitters",
            },
        )
        second = self.executor.execute(
            "policy-fit-check",
            "diagnostic_plan",
            {
                "prospect_id": "person-elena",
                "client_name": "Copperleaf Pantry",
            },
        )

        self.assertEqual(first.status, "planned")
        self.assertEqual(second.status, "planned")
        self.assertEqual(first.product_id, "delivery-harness")
        self.assertEqual(second.product_id, "policy-fit-check")
        self.assertEqual(first.plan["kind"], "new_product")
        self.assertEqual(first.plan["delivery_channel"], "factory_contract_v1")
        self.assertEqual(first.plan["offer_version"], "v2")
        self.assertEqual(first.plan["price_usd"], 3200)
        self.assertTrue(first.plan["requires_owner_approval"])
        self.assertEqual(second.plan["delivery_channel"], "owner_run_diagnostic")
        self.assertEqual(second.plan["offer_version"], "v1")
        self.assertEqual(second.plan["price_usd"], 1500)
        self.assertTrue(second.plan["owner_run_only"])
        self.assertEqual(second.plan["claim_ids"], ["PC-01", "PC-02", "PC-03"])
        self.assertTrue(first.plan["test_mode_only"])
        self.assertTrue(second.plan["test_mode_only"])

        for result in (first, second):
            events = [event["event"] for event in result.trace]
            self.assertEqual(events[0], "execution_started")
            self.assertIn("product_resolved", events)
            self.assertIn("capability_resolved", events)
            self.assertEqual(events[-1], "workflow_completed")
            self.assertEqual(result.trace[0]["registry_hash"], self.registry.version_hash)

        # Same executor object, same code path; only registry data differs.
        self.assertIs(type(first.plan), dict)
        source = inspect.getsource(executor_module)
        self.assertNotIn("delivery-harness", source)
        self.assertNotIn("policy-fit-check", source)

    def test_change_order_capability_is_registered_and_planned(self):
        result = self.executor.execute(
            "delivery-harness",
            "change_order",
            {"pilot_id": "pilot-copperleaf", "client_name": "Copperleaf Pantry"},
        )
        self.assertEqual(result.status, "planned")
        self.assertEqual(result.plan["kind"], "change")
        self.assertEqual(result.plan["delivery_channel"], "factory_contract_v1")
        self.assertEqual(result.plan["operations"], ["describe", "order_status", "submit_order"])

    def test_unknown_product_is_rejected_safely(self):
        result = self.executor.execute("ghost-product", "pilot_order", {"pilot_id": "p-1"})
        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.reason, "unknown_product")
        self.assertIsNone(result.plan)
        self.assertIsNone(result.workflow)
        self.assertEqual(result.trace[-1]["event"], "execution_rejected")

    def test_unsupported_capability_is_rejected_for_both_product_shapes(self):
        wrong_for_first = self.executor.execute(
            "delivery-harness", "diagnostic_plan", {"prospect_id": "person-elena"}
        )
        wrong_for_second = self.executor.execute(
            "policy-fit-check", "pilot_order", {"pilot_id": "pilot-fernway"}
        )
        unknown = self.executor.execute("delivery-harness", "teleport", {})
        for result, product_id, capability in (
            (wrong_for_first, "delivery-harness", "diagnostic_plan"),
            (wrong_for_second, "policy-fit-check", "pilot_order"),
            (unknown, "delivery-harness", "teleport"),
        ):
            self.assertEqual(result.status, "rejected")
            self.assertEqual(result.reason, "unsupported_capability")
            self.assertEqual(result.product_id, product_id)
            self.assertEqual(result.capability, capability)
            self.assertIsNone(result.plan)

    def test_empty_or_non_string_capability_is_rejected(self):
        self.assertEqual(self.executor.execute("delivery-harness", "", {}).reason, "unsupported_capability")
        self.assertEqual(self.executor.execute("delivery-harness", None, {}).reason, "unsupported_capability")  # type: ignore[arg-type]

    def test_missing_workflow_input_is_rejected_with_reason(self):
        missing_pilot = self.executor.execute("delivery-harness", "pilot_order", {})
        self.assertEqual(missing_pilot.status, "rejected")
        self.assertEqual(missing_pilot.reason, "invalid_input")
        self.assertIsNone(missing_pilot.plan)

        missing_prospect = self.executor.execute("policy-fit-check", "diagnostic_plan", {})
        self.assertEqual(missing_prospect.status, "rejected")
        self.assertEqual(missing_prospect.reason, "invalid_input")

        bad_inputs = self.executor.execute("delivery-harness", "pilot_order", ["not", "a", "mapping"])  # type: ignore[arg-type]
        self.assertEqual(bad_inputs.status, "rejected")
        self.assertEqual(bad_inputs.reason, "invalid_input")

    def test_third_product_is_added_by_registry_config_alone(self):
        tmp = tempfile.TemporaryDirectory(prefix="trp2-executor-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "registries"
        shutil.copytree(DEFAULT_REGISTRY_DIR, root)

        base = json.loads((root / "products" / "delivery-harness.json").read_text(encoding="utf-8"))
        base["id"] = "delivery-harness-eu"
        base["name"] = "Verified Delivery Harness - European Refund Desk"
        base["offer"]["current_price_version"] = "v1"
        base["offer"]["price_versions"] = [
            {"version": "v1", "amount_usd": 2800, "currency": "USD", "effective_from": "2026-12-07", "effective_until": None, "terms": ["One initial test-world release."]}
        ]
        (root / "products" / "delivery-harness-eu.json").write_text(json.dumps(base), encoding="utf-8")

        configured = load_registry(root)
        self.assertIn("delivery-harness-eu", configured.products)
        executor = SharedExecutor(configured)
        result = executor.execute(
            "delivery-harness-eu",
            "pilot_order",
            {"pilot_id": "pilot-northwind", "client_name": "Northwind Test Co"},
        )
        self.assertEqual(result.status, "planned")
        self.assertEqual(result.product_id, "delivery-harness-eu")
        self.assertEqual(result.plan["price_usd"], 2800)
        self.assertEqual(result.plan["offer_version"], "v1")
        self.assertEqual(result.trace[0]["registry_hash"], configured.version_hash)

    def test_paused_product_is_rejected_before_workflow_runs(self):
        tmp = tempfile.TemporaryDirectory(prefix="trp2-executor-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "registries"
        shutil.copytree(DEFAULT_REGISTRY_DIR, root)
        path = root / "products" / "policy-fit-check.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["status"] = "paused"
        path.write_text(json.dumps(data), encoding="utf-8")

        executor = SharedExecutor(load_registry(root))
        result = executor.execute(
            "policy-fit-check", "diagnostic_plan", {"prospect_id": "person-elena"}
        )
        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.reason, "product_not_live")
        self.assertIsNone(result.plan)

    def test_handler_delivery_channel_mismatch_is_rejected(self):
        tmp = tempfile.TemporaryDirectory(prefix="trp2-executor-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "registries"
        shutil.copytree(DEFAULT_REGISTRY_DIR, root)
        path = root / "products" / "delivery-harness.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        # Keep schema-valid but give a Factory-capability product a non-Factory
        # channel; the workflow handler must refuse rather than guess.
        data["delivery"]["channel"] = "owner_run_diagnostic"
        path.write_text(json.dumps(data), encoding="utf-8")

        executor = SharedExecutor(load_registry(root))
        result = executor.execute(
            "delivery-harness", "pilot_order", {"pilot_id": "pilot-fernway"}
        )
        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.reason, "unsupported_delivery_channel")

    def test_execute_signature_is_product_agnostic(self):
        parameters = list(inspect.signature(SharedExecutor.execute).parameters)
        self.assertEqual(parameters, ["self", "product_id", "capability", "inputs"])


if __name__ == "__main__":
    unittest.main()
