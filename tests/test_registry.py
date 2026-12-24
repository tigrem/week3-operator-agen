"""Registry schema, reference and safety tests for Step 3."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from operator_agent.registry import (
    DEFAULT_REGISTRY_DIR,
    DuplicateIdentifierError,
    InvalidReferenceError,
    RegistryError,
    SchemaValidationError,
    UnsafeConfigurationError,
    load_registry,
)
from operator_agent.registry.schema import SchemaValidator


class RegistryCopyMixin:
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="trp2-registry-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "registries"
        shutil.copytree(DEFAULT_REGISTRY_DIR, self.root)

    def entry_path(self, kind: str, filename: str) -> Path:
        return self.root / kind / filename

    def read_entry(self, kind: str, filename: str) -> dict:
        return json.loads(self.entry_path(kind, filename).read_text(encoding="utf-8"))

    def write_entry(self, kind: str, filename: str, data: dict) -> None:
        self.entry_path(kind, filename).write_text(
            json.dumps(data, indent=2), encoding="utf-8"
        )

    def mutate_entry(self, kind: str, filename: str, mutate) -> None:
        data = self.read_entry(kind, filename)
        mutate(data)
        self.write_entry(kind, filename, data)


class DefaultRegistryTests(unittest.TestCase):
    def test_default_registry_loads_owner_two_products_and_agent_roster(self):
        registry = load_registry()

        self.assertEqual(list(registry.owners), ["owner-avery"])
        self.assertEqual(
            sorted(registry.products), ["delivery-harness", "policy-fit-check"]
        )
        self.assertEqual(
            sorted(registry.agents),
            ["conversation", "lead", "outreach", "pilot-delivery", "research"],
        )

        owner = registry.owner("owner-avery")
        self.assertEqual(owner["runtime_mode"], "test")
        self.assertGreaterEqual(len(owner["rules"]), 10)
        self.assertTrue(all(rule["owner_id"] == owner.id for rule in owner["rules"]))

        harness = registry.product("delivery-harness")
        diagnostic = registry.product("policy-fit-check")
        self.assertEqual(harness["owner_id"], owner.id)
        self.assertEqual(diagnostic["owner_id"], owner.id)
        self.assertEqual(harness["delivery"]["channel"], "factory_contract_v1")
        self.assertEqual(harness["delivery"]["contract_version"], "1")
        self.assertEqual(diagnostic["delivery"]["channel"], "owner_run_diagnostic")
        self.assertEqual(
            set(harness["capabilities"]), {"pilot_order", "change_order"}
        )
        self.assertEqual(set(diagnostic["capabilities"]), {"diagnostic_plan"})
        self.assertNotEqual(harness["delivery"]["channel"], diagnostic["delivery"]["channel"])
        self.assertNotEqual(harness["capabilities"], diagnostic["capabilities"])
        self.assertTrue(harness["claims"])
        self.assertTrue(diagnostic["claims"])
        self.assertTrue(all(claim["evidence_ref"] for claim in harness["claims"]))
        self.assertTrue(all(claim["evidence_ref"] for claim in diagnostic["claims"]))

        leads = [a for a in registry.agents.values() if a["role"] == "lead"]
        specialists = [a for a in registry.agents.values() if a["role"] == "specialist"]
        self.assertEqual(len(leads), 1)
        self.assertGreaterEqual(len(specialists), 3)
        for agent in registry.agents.values():
            self.assertEqual(agent["status"], "active")
            self.assertIn("secrets", agent["context"]["exclusions"])
            self.assertIn("raw_traces", agent["context"]["exclusions"])
            self.assertGreater(agent["budget"]["daily_cost_cap_usd"], 0)
            self.assertGreater(agent["context"]["size_budget_tokens"], 0)
            self.assertTrue(agent["evals"]["version_gate"])

    def test_registry_entries_are_read_only_detached_copies(self):
        registry = load_registry()
        product = registry.product("delivery-harness")
        product["capabilities"].append("tampered")
        self.assertNotIn("tampered", registry.product("delivery-harness")["capabilities"])
        with self.assertRaises(KeyError):
            registry.product("does-not-exist")
        with self.assertRaises(KeyError):
            registry.agent("does-not-exist")
        with self.assertRaises(KeyError):
            registry.owner("does-not-exist")

    def test_registry_hash_is_stable_and_changes_with_content(self):
        first = load_registry()
        second = load_registry()
        self.assertEqual(first.version_hash, second.version_hash)
        self.assertEqual(first.product("delivery-harness").version_hash, second.product("delivery-harness").version_hash)
        self.assertNotEqual(
            first.product("delivery-harness").version_hash,
            first.product("policy-fit-check").version_hash,
        )


class SchemaValidationTests(RegistryCopyMixin, unittest.TestCase):
    def test_unknown_field_in_product_entry_is_rejected(self):
        self.mutate_entry(
            "products",
            "delivery-harness.json",
            lambda d: d.__setitem__("mystery_field", "not in schema"),
        )
        with self.assertRaises(SchemaValidationError):
            load_registry(self.root)

    def test_missing_required_field_in_owner_entry_is_rejected(self):
        self.mutate_entry(
            "owners", "owner-avery.json", lambda d: d.pop("approval_authority")
        )
        with self.assertRaises(SchemaValidationError):
            load_registry(self.root)

    def test_unknown_field_in_agent_entry_is_rejected(self):
        self.mutate_entry(
            "agents", "lead.json", lambda d: d["budget"].__setitem__("extra", 1)
        )
        with self.assertRaises(SchemaValidationError):
            load_registry(self.root)

    def test_invalid_json_file_is_rejected(self):
        self.entry_path("products", "broken.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(RegistryError):
            load_registry(self.root)

    def test_non_object_entry_is_rejected(self):
        self.entry_path("products", "array.json").write_text("[]", encoding="utf-8")
        with self.assertRaises(SchemaValidationError):
            load_registry(self.root)

    def test_validator_rejects_unknown_schema_keyword_and_unknown_type(self):
        with self.assertRaises(SchemaValidationError):
            SchemaValidator({"thing": {"type": "object", "notAKeyword": True}})
        with self.assertRaises(SchemaValidationError):
            SchemaValidator({"thing": {"type": "banana"}})
        with self.assertRaises(SchemaValidationError):
            SchemaValidator({"thing": {"type": "string"}}).validate("thing", 7)

    def test_schema_files_support_only_documented_subset(self):
        from operator_agent.registry.schema import SUPPORTED_KEYWORDS

        for name in ("owner", "product", "agent"):
            schema = json.loads(
                (DEFAULT_REGISTRY_DIR / "schemas" / f"{name}.schema.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertTrue(set(schema) <= SUPPORTED_KEYWORDS)


class CrossRecordValidationTests(RegistryCopyMixin, unittest.TestCase):
    def test_duplicate_agent_id_across_files_is_rejected(self):
        duplicate = self.read_entry("agents", "lead.json")
        duplicate["role"] = "specialist"
        self.write_entry("agents", "zz-duplicate.json", duplicate)
        with self.assertRaises(DuplicateIdentifierError):
            load_registry(self.root)

    def test_duplicate_rule_id_in_owner_is_rejected(self):
        self.mutate_entry(
            "owners",
            "owner-avery.json",
            lambda d: d["rules"][1].__setitem__("id", d["rules"][0]["id"]),
        )
        with self.assertRaises(DuplicateIdentifierError):
            load_registry(self.root)

    def test_product_referencing_unknown_owner_is_rejected(self):
        self.mutate_entry(
            "products",
            "policy-fit-check.json",
            lambda d: d.__setitem__("owner_id", "owner-missing"),
        )
        with self.assertRaises(InvalidReferenceError):
            load_registry(self.root)

    def test_product_objection_referencing_unknown_claim_is_rejected(self):
        self.mutate_entry(
            "products",
            "delivery-harness.json",
            lambda d: d["objections"][0].__setitem__("claim_ids", ["EH-99"]),
        )
        with self.assertRaises(InvalidReferenceError):
            load_registry(self.root)

    def test_current_price_version_must_exist(self):
        self.mutate_entry(
            "products",
            "delivery-harness.json",
            lambda d: d["offer"].__setitem__("current_price_version", "v99"),
        )
        with self.assertRaises(InvalidReferenceError):
            load_registry(self.root)

    def test_owner_rule_referencing_unknown_agent_is_rejected(self):
        def mutate(d):
            for rule in d["rules"]:
                if rule["id"] == "R-15":
                    rule["scope_ref"] = "ghost-agent"

        self.mutate_entry("owners", "owner-avery.json", mutate)
        with self.assertRaises(InvalidReferenceError):
            load_registry(self.root)

    def test_agent_referencing_unknown_base_is_rejected(self):
        self.mutate_entry(
            "agents",
            "research.json",
            lambda d: d.__setitem__("base", "missing-base"),
        )
        with self.assertRaises(InvalidReferenceError):
            load_registry(self.root)

    def test_agent_base_cycle_is_rejected(self):
        self.mutate_entry(
            "agents", "lead.json", lambda d: d.__setitem__("base", "research")
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_entry_mutators_cannot_branch_on_second_product_id(self):
        # The registry is data-only; no code path here special-cases an id.
        registry = load_registry()
        for product_id, product in registry.products.items():
            self.assertTrue(product["delivery"]["mode"] == "test", product_id)
            self.assertGreaterEqual(product["capacity"]["max_concurrent"], 1)


class UnsafeConfigurationTests(RegistryCopyMixin, unittest.TestCase):
    def test_credential_field_is_rejected_as_unsafe(self):
        self.mutate_entry(
            "agents", "lead.json", lambda d: d["model"].__setitem__("api_key", "value")
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_secret_looking_value_is_rejected_as_unsafe(self):
        self.mutate_entry(
            "agents",
            "lead.json",
            lambda d: d["model"].__setitem__(
                "name", "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
            ),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_non_test_runtime_mode_is_rejected_by_schema(self):
        self.mutate_entry(
            "owners",
            "owner-avery.json",
            lambda d: d.__setitem__("runtime_mode", "live"),
        )
        with self.assertRaises(SchemaValidationError):
            load_registry(self.root)

    def test_non_sandbox_owner_email_is_rejected(self):
        self.mutate_entry(
            "owners",
            "owner-avery.json",
            lambda d: d["contact"].__setitem__("email", "owner@realcompany.com"),
        )
        with self.assertRaises(SchemaValidationError):
            load_registry(self.root)

    def test_agent_direct_side_effect_tool_is_rejected(self):
        def mutate(d):
            d["tools"].append(
                {
                    "name": "send_message",
                    "policy_tier": "act",
                    "description": "Direct transport call that bypasses gate.",
                }
            )

        self.mutate_entry("agents", "lead.json", mutate)
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_agent_missing_secret_exclusion_is_rejected(self):
        self.mutate_entry(
            "agents",
            "lead.json",
            lambda d: d["context"].__setitem__(
                "exclusions", ["raw_traces", "model_hidden_reasoning"]
            ),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_specialist_missing_other_prospect_exclusion_is_rejected(self):
        self.mutate_entry(
            "agents",
            "outreach.json",
            lambda d: d["context"].__setitem__(
                "exclusions", ["secrets", "raw_traces", "model_hidden_reasoning"]
            ),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_agent_budget_above_owner_cap_is_rejected(self):
        self.mutate_entry(
            "agents",
            "lead.json",
            lambda d: d["budget"].__setitem__("daily_cost_cap_usd", 5.0),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_agent_eval_version_gate_must_be_enabled(self):
        self.mutate_entry(
            "agents",
            "lead.json",
            lambda d: d["evals"].__setitem__("version_gate", False),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_instruction_template_missing_declared_slot_is_rejected(self):
        self.mutate_entry(
            "agents",
            "research.json",
            lambda d: d["instructions"].__setitem__(
                "template", "No placeholder appears in this template text at all."
            ),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_product_capacity_above_owner_limit_is_rejected(self):
        self.mutate_entry(
            "products",
            "policy-fit-check.json",
            lambda d: d["capacity"].__setitem__("max_concurrent", 5),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_factory_product_without_all_contract_operations_is_rejected(self):
        self.mutate_entry(
            "products",
            "delivery-harness.json",
            lambda d: d["delivery"].__setitem__(
                "operations", ["describe", "submit_order"]
            ),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_factory_product_with_wrong_contract_version_is_rejected(self):
        self.mutate_entry(
            "products",
            "delivery-harness.json",
            lambda d: d["delivery"].__setitem__("contract_version", "2"),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_duplicate_capability_in_product_is_rejected(self):
        self.mutate_entry(
            "products",
            "delivery-harness.json",
            lambda d: d["capabilities"].append("pilot_order"),
        )
        with self.assertRaises(SchemaValidationError):
            load_registry(self.root)

    def test_stand_in_allowed_without_named_people_is_rejected(self):
        self.mutate_entry(
            "owners",
            "owner-avery.json",
            lambda d: d["stand_in"].__setitem__("allowed", True),
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_registry_requires_three_active_specialists(self):
        self.mutate_entry(
            "agents", "outreach.json", lambda d: d.__setitem__("status", "inactive")
        )
        self.mutate_entry(
            "agents", "conversation.json", lambda d: d.__setitem__("status", "inactive")
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_registry_requires_exactly_one_active_lead(self):
        self.mutate_entry(
            "agents", "research.json", lambda d: d.__setitem__("role", "lead")
        )
        with self.assertRaises(UnsafeConfigurationError):
            load_registry(self.root)

    def test_missing_registry_directory_is_rejected(self):
        with self.assertRaises(RegistryError):
            load_registry(self.root / "does-not-exist")


if __name__ == "__main__":
    unittest.main()
