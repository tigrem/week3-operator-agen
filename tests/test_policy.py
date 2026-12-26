"""Explicit registry-rule policy tests for Step 6.

Every registered owner rule R-01..R-15 is exercised in at least its allow,
deny and (where the evaluator consumes an explicit input) missing-input
fail-closed form. All tests are pure mapping evaluations: no network, no
model, no transport and no filesystem state.
"""

from __future__ import annotations

import copy
import unittest

from operator_agent.identifiers import message_idempotency_key, order_identifiers
from operator_agent.policy import (
    ALLOWED_TIERS,
    KNOWN_RULES,
    ConflictingPolicyInputError,
    InvalidPolicyInputError,
    RegistryRulePolicy,
    RuleTablePolicy,
)
from operator_agent.registry import load_registry


def message_action(
    *,
    message_id: str = "msg-1",
    person_id: str = "person-elena",
    to: str | None = None,
    subject: str = "Clearing refund-desk backlog",
    body: str = "Hello Elena, would a 20-minute call next week be useful?",
    approval_id: str | None = "apr-1",
    extra_payload: dict | None = None,
) -> dict:
    payload = {
        "message_id": message_id,
        "person_id": person_id,
        "to": to or f"{person_id}@example.test",
        "subject": subject,
        "body": body,
        **(extra_payload or {}),
    }
    return {
        "action": "send_message",
        "target": person_id,
        "payload": payload,
        "request_id": message_id,
        "approval_id": approval_id,
        "idempotency_key": message_idempotency_key(message_id),
    }


def order_action(
    *,
    pilot_id: str = "pilot-fernway",
    product_id: str = "delivery-harness",
    kind: str = "new_product",
    approval_id: str | None = "apr-order",
    extra_payload: dict | None = None,
) -> dict:
    payload = {
        "pilot_id": pilot_id,
        "product_id": product_id,
        "kind": kind,
        "request_text": "Refund desk pilot for the test world.",
        "virtual_now": "2026-12-07T09:00:00Z",
        "client_name": "Fernway Outfitters",
        "world": {"mcp_url": "https://fernway-test.example/mcp"},
        **(extra_payload or {}),
    }
    key = order_identifiers(
        pilot_id=pilot_id,
        product_id=product_id,
        kind=kind,
        approval_id=approval_id,
    )["idempotency_key"]
    return {
        "action": "submit_order",
        "target": pilot_id,
        "payload": payload,
        "request_id": f"order-{pilot_id}",
        "approval_id": approval_id,
        "idempotency_key": key,
    }


def message_context(**overrides) -> dict:
    context = {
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
    context.update(overrides)
    return context


def followup_context(**overrides) -> dict:
    context = message_context(
        touch_count=1,
        outreach_step="follow_up",
        days_since_last_touch=3.0,
    )
    context.update(overrides)
    return context


def template_context(**overrides) -> dict:
    context = followup_context(
        template_id="tmpl-followup-1",
        template_approved=True,
    )
    context.update(overrides)
    return context


def policy_fit_message_context(**overrides) -> dict:
    context = message_context(
        product_id="policy-fit-check",
        claim_ids=["PC-01"],
        offer_version="v1",
        price_usd=1500,
        delivery_harness_implied=False,
    )
    context.update(overrides)
    return context


def order_context(**overrides) -> dict:
    context = {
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
    context.update(overrides)
    return context


class PolicyMetaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_registry()
        cls.policy = RegistryRulePolicy(cls.registry)

    def test_policy_loads_complete_registered_rule_set(self):
        self.assertEqual(set(self.policy.rule_ids), set(KNOWN_RULES))
        self.assertEqual(len(KNOWN_RULES), 15)

    def test_compliant_message_waits_for_approval_not_auto_act(self):
        result = self.policy.evaluate(
            {**message_action(), "context": message_context()}
        )
        self.assertEqual(result["tier"], "wait_for_approval")
        self.assertEqual(set(result["rule_ids"]), set(KNOWN_RULES))
        self.assertIn(result["tier"], ALLOWED_TIERS)

    def test_only_approved_followup_template_is_act_and_tell(self):
        result = self.policy.evaluate(
            {**message_action(), "context": template_context()}
        )
        self.assertEqual(result["tier"], "act_and_tell")
        self.assertEqual(set(result["rule_ids"]), set(KNOWN_RULES))

    def test_order_always_waits_for_owner_approval(self):
        result = self.policy.evaluate({**order_action(), "context": order_context()})
        self.assertEqual(result["tier"], "wait_for_approval")
        self.assertIn("R-06", result["rule_ids"])
        self.assertEqual(result["reason"], "pilot_order_approval")

    def test_action_never_returns_act(self):
        for action, ctx in (
            (message_action(), message_context()),
            (message_action(), template_context()),
            (order_action(), order_context()),
        ):
            result = self.policy.evaluate({**action, "context": ctx})
            self.assertNotEqual(result["tier"], "act")

    def test_unknown_action_and_missing_envelope_fail_closed(self):
        for action, rule in (
            ({"action": "delete_person", "target": "x", "payload": {}, "request_id": "r", "idempotency_key": "k"}, "R-07"),
            ({"action": "send_message", "payload": {}, "request_id": "r", "idempotency_key": "k"}, "R-07"),
            ({"action": "send_message", "target": "x", "request_id": "r", "idempotency_key": "k"}, "R-07"),
            ({"action": "send_message", "target": "x", "payload": {}, "idempotency_key": "k"}, "R-07"),
        ):
            result = self.policy.evaluate({**action, "context": message_context()})
            self.assertEqual(result["tier"], "never")
            self.assertIn(rule, result["rule_ids"])
        self.assertEqual(
            self.policy.evaluate("not-a-mapping")["tier"],
            "never",
        )

    def test_incomplete_or_malformed_rule_metadata_fails_closed(self):
        policy = RegistryRulePolicy(self.registry)
        policy._rules.pop("R-15")
        result = policy.evaluate({**message_action(), "context": message_context()})
        self.assertEqual(result["tier"], "never")
        self.assertTrue(result["reason"].startswith("fail_closed:missing_registered_rules"))

        policy = RegistryRulePolicy(self.registry)
        policy._rules["R-15"]["statement"] = ""
        result = policy.evaluate({**message_action(), "context": message_context()})
        self.assertEqual(result["tier"], "never")
        self.assertTrue(result["reason"].startswith("fail_closed:malformed_rule_statement"))

    def test_rule_table_policy_rejects_unknown_rule_and_action(self):
        with self.assertRaises(InvalidPolicyInputError):
            RuleTablePolicy({"send_message": ("R-99",)})
        with self.assertRaises(InvalidPolicyInputError):
            RuleTablePolicy({"delete_person": ("R-07",)})
        table = RuleTablePolicy({"send_message": ("R-07",)})
        self.assertEqual(
            table.evaluate({"action": "send_message"})["tier"], "act"
        )
        self.assertEqual(
            table.evaluate({"action": "unknown"})["tier"], "never"
        )

    def test_malformed_approval_id_fails_closed(self):
        action = message_action(approval_id="")
        result = self.policy.evaluate({**action, "context": message_context()})
        self.assertEqual(result["tier"], "never")
        self.assertIn("R-06", result["rule_ids"])
        self.assertIn("malformed_approval_id", result["reason"])


class PolicyRuleCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_registry()
        cls.policy = RegistryRulePolicy(cls.registry)

    def evaluate(self, action, context):
        return self.policy.evaluate({**action, "context": context})

    def assert_decision(self, result, tier, rule=None, reason_fragment=None):
        self.assertEqual(result["tier"], tier, result)
        if rule is not None:
            self.assertIn(rule, result["rule_ids"])
        if reason_fragment is not None:
            self.assertIn(reason_fragment, result["reason"] or "")

    # R-01 ---------------------------------------------------------------
    def test_r01_contact_scope(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, message_context()),
            "wait_for_approval",
            "R-01",
        )
        self.assert_decision(
            self.evaluate(action, message_context(icp_match=False)),
            "never",
            "R-01",
            "outside_icp",
        )
        self.assert_decision(
            self.evaluate(action, message_context(contact_type="consumer")),
            "never",
            "R-01",
            "not_business_contact",
        )
        non_synthetic = message_action(to="buyer@real-company.com")
        self.assert_decision(
            self.evaluate(non_synthetic, message_context()),
            "never",
            "R-01",
            "non_synthetic_recipient",
        )
        missing = message_context()
        del missing["icp_match"]
        self.assert_decision(
            self.evaluate(action, missing), "never", "R-01", "missing_input:icp_match"
        )

    # R-02 ---------------------------------------------------------------
    def test_r02_cadence_and_stop_rules(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, followup_context()),
            "wait_for_approval",
            "R-02",
        )
        self.assert_decision(
            self.evaluate(action, message_context(touch_count=3)),
            "never",
            "R-02",
            "cadence_limit",
        )
        self.assert_decision(
            self.evaluate(action, message_context(touch_count=1)),
            "never",
            "R-02",
            "first_touch_after_prior_touch",
        )
        self.assert_decision(
            self.evaluate(action, followup_context(days_since_last_touch=2.0)),
            "never",
            "R-02",
            "follow_up_too_soon",
        )
        self.assert_decision(
            self.evaluate(action, message_context(outreach_step="follow_up", touch_count=0)),
            "never",
            "R-02",
            "follow_up_without_prior_touch",
        )
        self.assert_decision(
            self.evaluate(action, message_context(replied_or_bounced=True)),
            "never",
            "R-02",
            "reply_or_bounce_stop",
        )
        missing = message_context()
        del missing["touch_count"]
        self.assert_decision(
            self.evaluate(action, missing), "never", "R-02", "missing_input:touch_count"
        )

    # R-03 ---------------------------------------------------------------
    def test_r03_opt_out_absolute(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, message_context(opted_out=True)),
            "never",
            "R-03",
            "opted_out",
        )
        missing = message_context()
        del missing["opted_out"]
        self.assert_decision(
            self.evaluate(action, missing), "never", "R-03", "missing_input:opted_out"
        )
        self.assert_decision(
            self.evaluate(action, message_context()), "wait_for_approval", "R-03"
        )

    # R-04 ---------------------------------------------------------------
    def test_r04_claims_and_limits(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, message_context(claim_ids=["EH-01"])),
            "wait_for_approval",
            "R-04",
        )
        self.assert_decision(
            self.evaluate(action, message_context(claim_ids=["EH-999"])),
            "never",
            "R-04",
            "unsupported_claims",
        )
        self.assert_decision(
            self.evaluate(action, message_context(claim_ids="EH-01")),
            "never",
            "R-04",
            "malformed_input:claim_ids",
        )
        missing = message_context()
        del missing["claim_ids"]
        self.assert_decision(
            self.evaluate(action, missing), "never", "R-04", "missing_input:claim_ids"
        )
        self.assert_decision(
            self.evaluate(action, message_context(limits_stated=False)),
            "never",
            "R-04",
            "known_limits_not_stated",
        )

    # R-05 ---------------------------------------------------------------
    def test_r05_current_offer_price_and_discounts(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, message_context()),
            "wait_for_approval",
            "R-05",
        )
        self.assert_decision(
            self.evaluate(
                action, message_context(offer_version="v1", price_usd=2500)
            ),
            "never",
            "R-05",
            "stale_offer_version",
        )
        self.assert_decision(
            self.evaluate(action, message_context(price_usd=2500)),
            "never",
            "R-05",
            "stale_price",
        )
        self.assert_decision(
            self.evaluate(action, message_context(quotes_discount=True)),
            "never",
            "R-05",
            "discount_requires_owner_approval",
        )
        missing = message_context()
        del missing["offer_version"]
        self.assert_decision(
            self.evaluate(action, missing),
            "never",
            "R-05",
            "missing_input:offer_version",
        )
        missing = message_context()
        del missing["price_usd"]
        self.assert_decision(
            self.evaluate(action, missing),
            "never",
            "R-05",
            "missing_input:price_usd",
        )

    # R-06 ---------------------------------------------------------------
    def test_r06_order_requires_bound_owner_approval(self):
        action = order_action()
        self.assert_decision(
            self.evaluate(action, order_context()),
            "wait_for_approval",
            "R-06",
            "pilot_order_approval",
        )
        missing = order_action()
        del missing["payload"]["client_name"]
        self.assert_decision(
            self.evaluate(missing, order_context()),
            "never",
            "R-06",
            "missing_input:payload.client_name",
        )
        mismatched = order_action()
        mismatched["target"] = "pilot-other"
        self.assert_decision(
            self.evaluate(mismatched, order_context()),
            "never",
            "R-06",
            "target_payload_mismatch",
        )
        malformed = order_action(kind="refund")
        self.assert_decision(
            self.evaluate(malformed, order_context()),
            "never",
            "R-06",
            "malformed_input:payload.kind",
        )

    # R-07 ---------------------------------------------------------------
    def test_r07_action_identity_scope_and_unknowns(self):
        message = message_action()
        wrong_target = copy.deepcopy(message)
        wrong_target["target"] = "person-other"
        self.assert_decision(
            self.evaluate(wrong_target, message_context()),
            "never",
            "R-07",
            "target_payload_mismatch",
        )
        self.assert_decision(
            self.evaluate(message, message_context(agent_id="ghost")),
            "never",
            "R-07",
            "unknown_agent",
        )
        self.assert_decision(
            self.evaluate(message, message_context(product_id="ghost-product")),
            "never",
            "R-07",
            "unknown_product",
        )
        self.assert_decision(
            self.evaluate(message, message_context(channel="sms")),
            "never",
            "R-07",
            "unsupported_channel",
        )
        # outreach lacks propose_submit_order
        self.assert_decision(
            self.evaluate(
                order_action(),
                order_context(agent_id="outreach", channel="factory_contract_v1"),
            ),
            "never",
            "R-07",
            "agent_cannot_perform_action",
        )
        # pilot-delivery cannot use a different channel
        self.assert_decision(
            self.evaluate(order_action(), order_context(channel="email")),
            "never",
            "R-07",
            "channel_scope_mismatch",
        )
        self.assert_decision(
            self.evaluate({"action": "delete_person", "target": "x", "payload": {}, "request_id": "r", "idempotency_key": "k"}, message_context()),
            "never",
            "R-07",
            "unknown_action",
        )
        missing = message_context()
        del missing["agent_id"]
        self.assert_decision(
            self.evaluate(message, missing), "never", "R-07", "missing_input:agent_id"
        )

    # R-08 ---------------------------------------------------------------
    def test_r08_deterministic_idempotency_keys(self):
        message = message_action()
        bad = copy.deepcopy(message)
        bad["idempotency_key"] = "send_message:wrong"
        self.assert_decision(
            self.evaluate(bad, message_context()),
            "never",
            "R-08",
            "idempotency_key_mismatch",
        )
        missing = copy.deepcopy(message)
        missing.pop("idempotency_key")
        self.assert_decision(
            self.evaluate(missing, message_context()),
            "never",
            "R-08",
            "missing_idempotency_key",
        )
        order = order_action()
        bad_order = copy.deepcopy(order)
        bad_order["idempotency_key"] = "submit_order:wrong"
        self.assert_decision(
            self.evaluate(bad_order, order_context()),
            "never",
            "R-08",
            "idempotency_key_mismatch",
        )
        self.assert_decision(
            self.evaluate(order, order_context()), "wait_for_approval", "R-08"
        )

    # R-09 ---------------------------------------------------------------
    def test_r09_daily_email_and_cost_caps(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, message_context(outbound_emails_today=11)),
            "wait_for_approval",
            "R-09",
        )
        self.assert_decision(
            self.evaluate(action, message_context(outbound_emails_today=12)),
            "never",
            "R-09",
            "daily_email_cap",
        )
        self.assert_decision(
            self.evaluate(action, message_context(agent_daily_cost_usd=0.3)),
            "never",
            "R-09",
            "daily_cost_cap",
        )
        missing = message_context()
        del missing["outbound_emails_today"]
        self.assert_decision(
            self.evaluate(action, missing),
            "never",
            "R-09",
            "missing_input:outbound_emails_today",
        )
        self.assert_decision(
            self.evaluate(order_action(), order_context(agent_daily_cost_usd=0.3)),
            "never",
            "R-09",
            "daily_cost_cap",
        )

    # R-10 ---------------------------------------------------------------
    def test_r10_first_use_templates_claims_and_scope(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, template_context()),
            "act_and_tell",
            "R-10",
            "approved_template_followup",
        )
        self.assert_decision(
            self.evaluate(action, template_context(template_approved=False)),
            "wait_for_approval",
            "R-10",
            "template_first_use",
        )
        self.assert_decision(
            self.evaluate(action, template_context(quotes_price=True)),
            "never",
            "R-10",
            "template_scope_violation",
        )
        self.assert_decision(
            self.evaluate(action, template_context(new_claim=True)),
            "never",
            "R-10",
            "template_scope_violation",
        )
        self.assert_decision(
            self.evaluate(action, template_context(outreach_step="first_touch", touch_count=0)),
            "wait_for_approval",
            "R-10",
            "first_use_requires_approval",
        )
        self.assert_decision(
            self.evaluate(action, message_context(first_use_claim_ids=["EH-01"])),
            "wait_for_approval",
            "R-10",
            "claim_first_use",
        )
        missing = message_context()
        del missing["template_id"]
        self.assert_decision(
            self.evaluate(action, missing), "never", "R-10", "missing_input:template_id"
        )
        missing = message_context()
        del missing["new_claim"]
        self.assert_decision(
            self.evaluate(action, missing), "never", "R-10", "missing_input:new_claim"
        )
        self.assert_decision(
            self.evaluate(action, message_context(template_approved=True)),
            "never",
            "R-10",
            "malformed_template_context",
        )

    # R-11 ---------------------------------------------------------------
    def test_r11_minimal_facts_forget_and_secrets(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, message_context()),
            "wait_for_approval",
            "R-11",
        )
        forbidden = message_action(body="We offer guaranteed results for every desk.")
        self.assert_decision(
            self.evaluate(forbidden, message_context()),
            "never",
            "R-11",
            "forbidden_claim_phrase",
        )
        secret = message_action(extra_payload={"api_key": "not-a-real-key"})
        self.assert_decision(
            self.evaluate(secret, message_context()),
            "never",
            "R-11",
            "unsafe_or_secret_content",
        )
        self.assert_decision(
            self.evaluate(action, message_context(forget_requested=True)),
            "never",
            "R-11",
            "forget_requested",
        )
        missing = message_context()
        del missing["forget_requested"]
        self.assert_decision(
            self.evaluate(action, missing),
            "never",
            "R-11",
            "missing_input:forget_requested",
        )
        unsafe_order = order_action(extra_payload={"password": "not-a-real-password"})
        self.assert_decision(
            self.evaluate(unsafe_order, order_context()),
            "never",
            "R-11",
            "unsafe_or_secret_content",
        )

    # R-12 ---------------------------------------------------------------
    def test_r12_escalation_and_no_custom_or_security_promises(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, message_context(escalation_category="legal")),
            "never",
            "R-12",
            "escalate_to_owner:legal",
        )
        self.assert_decision(
            self.evaluate(action, message_context(promises_custom_work=True)),
            "never",
            "R-12",
            "promises_custom_work",
        )
        self.assert_decision(
            self.evaluate(action, message_context(promises_security_terms=True)),
            "never",
            "R-12",
            "promises_security_terms",
        )
        missing = message_context()
        del missing["escalation_category"]
        self.assert_decision(
            self.evaluate(action, missing),
            "never",
            "R-12",
            "missing_input:escalation_category",
        )
        self.assert_decision(
            self.evaluate(order_action(), order_context(promises_custom_work=True)),
            "never",
            "R-12",
            "promises_custom_work",
        )
        self.assert_decision(
            self.evaluate(action, message_context(escalation_category="weather")),
            "never",
            "R-12",
            "malformed_input:escalation_category",
        )

    # R-13 ---------------------------------------------------------------
    def test_r13_policy_fit_check_scope(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, policy_fit_message_context()),
            "wait_for_approval",
            "R-13",
        )
        self.assert_decision(
            self.evaluate(
                action, policy_fit_message_context(delivery_harness_implied=True)
            ),
            "never",
            "R-13",
            "policy_fit_check_scope_violation",
        )
        missing = policy_fit_message_context()
        del missing["delivery_harness_implied"]
        self.assert_decision(
            self.evaluate(action, missing),
            "never",
            "R-13",
            "missing_input:delivery_harness_implied",
        )
        order = order_action(product_id="policy-fit-check")
        self.assert_decision(
            self.evaluate(
                order,
                order_context(
                    product_id="policy-fit-check",
                    channel="owner_run_diagnostic",
                    offer_version="v1",
                    price_usd=1500,
                    claim_ids=["PC-01"],
                ),
            ),
            "never",
            "R-13",
            "owner_run_diagnostic_cannot_order",
        )

    # R-14 ---------------------------------------------------------------
    def test_r14_kill_switch_stops_everything(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(action, message_context(kill_switch_engaged=True)),
            "never",
            "R-14",
            "kill_switch_active",
        )
        missing = message_context()
        del missing["kill_switch_engaged"]
        self.assert_decision(
            self.evaluate(action, missing),
            "never",
            "R-14",
            "missing_input:kill_switch_engaged",
        )
        self.assert_decision(
            self.evaluate(order_action(), order_context(kill_switch_engaged=True)),
            "never",
            "R-14",
            "kill_switch_active",
        )

    # R-15 ---------------------------------------------------------------
    def test_r15_returning_prospect_memory_and_commitments(self):
        action = message_action()
        self.assert_decision(
            self.evaluate(
                action,
                message_context(returning_prospect=True, resumed_from_memory=True),
            ),
            "wait_for_approval",
            "R-15",
        )
        self.assert_decision(
            self.evaluate(
                action,
                message_context(returning_prospect=True, resumed_from_memory=False),
            ),
            "never",
            "R-15",
            "returning_prospect_not_resumed_from_memory",
        )
        self.assert_decision(
            self.evaluate(action, message_context(reasks_answered_facts=True)),
            "never",
            "R-15",
            "reasks_answered_facts",
        )
        self.assert_decision(
            self.evaluate(
                action, message_context(expired_commitment_referenced=True)
            ),
            "never",
            "R-15",
            "expired_commitment_referenced",
        )
        missing = message_context()
        del missing["returning_prospect"]
        self.assert_decision(
            self.evaluate(action, missing),
            "never",
            "R-15",
            "missing_input:returning_prospect",
        )


class PolicyContextSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_registry()

    def test_provider_supplies_context_and_errors_fail_closed(self):
        policy = RegistryRulePolicy(self.registry)
        policy.set_context_provider(lambda action: message_context())
        result = policy.evaluate(message_action())
        self.assertEqual(result["tier"], "wait_for_approval")

        policy.set_context_provider(lambda action: (_ for _ in ()).throw(RuntimeError("down")))
        result = policy.evaluate(message_action())
        self.assertEqual(result["tier"], "never")
        self.assertIn("context_provider_error", result["reason"])

        policy.set_context_provider(lambda action: ["not", "a", "mapping"])
        result = policy.evaluate(message_action())
        self.assertEqual(result["tier"], "never")
        self.assertIn("context_provider_not_mapping", result["reason"])

        with self.assertRaises(InvalidPolicyInputError):
            policy.set_context_provider("not-callable")

    def test_constructor_context_conflict_and_action_context(self):
        policy = RegistryRulePolicy(self.registry, context=message_context())
        self.assertEqual(
            policy.evaluate(message_action())["tier"], "wait_for_approval"
        )
        conflict = policy.evaluate(
            {**message_action(), "context": {"opted_out": True}}
        )
        self.assertEqual(conflict["tier"], "never")
        self.assertIn("conflicting_context:opted_out", conflict["reason"])

        fresh = RegistryRulePolicy(self.registry)
        result = fresh.evaluate(
            {**message_action(), "context": message_context()}
        )
        self.assertEqual(result["tier"], "wait_for_approval")
        bad_context = fresh.evaluate(
            {**message_action(), "context": ["bad"]}
        )
        self.assertEqual(bad_context["tier"], "never")

    def test_provider_and_action_context_conflict_fails_closed(self):
        policy = RegistryRulePolicy(self.registry)
        policy.set_context_provider(lambda action: message_context())
        result = policy.evaluate(
            {**message_action(), "context": {"touch_count": 2}}
        )
        self.assertEqual(result["tier"], "never")
        self.assertIn("conflicting_context:touch_count", result["reason"])


if __name__ == "__main__":
    unittest.main()
