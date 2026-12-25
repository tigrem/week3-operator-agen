"""Registry-driven policy evaluation (Step 6).

The policy evaluator is the dispatch boundary that maps a proposed
consequential action to a tier (``act``, ``act_and_tell``,
``wait_for_approval``, ``never``) and the registered owner rule ids that
drove the decision. It is advisory only in the sense documented in the
control-plane contract: the control plane itself still enforces
kill-switch, approval, opt-out and idempotency checks; the evaluator
cannot weaken them.

Two evaluators are provided:

* :class:`RegistryRulePolicy` -- explicit checks over the actual
  registered owner rules R-01 through R-15. Missing, malformed,
  conflicting or unknown inputs fail closed (tier ``never``).
* :class:`RuleTablePolicy` -- a small deterministic table evaluator used
  to attach specific rule ids to a decision in tests.

No evaluator contacts an external service, reads secrets or calls a
model. All inputs are plain mappings.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from .errors import ConflictingPolicyInputError, InvalidPolicyInputError, PolicyError
from ..identifiers import message_idempotency_key, order_identifiers
from ..memory.safety import find_safety_violation
from ..registry.loader import Registry

__all__ = [
    "ConflictingPolicyInputError",
    "InvalidPolicyInputError",
    "PolicyError",
    "RegistryRulePolicy",
    "RuleTablePolicy",
    "ALLOWED_TIERS",
    "KNOWN_RULES",
]

ALLOWED_TIERS = frozenset({"act", "act_and_tell", "wait_for_approval", "never"})

# Every rule id the owner registry actually defines (validated at load).
KNOWN_RULES = frozenset(f"R-{i:02d}" for i in range(1, 16))

_SANDBOX_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.(example|test)$")
_ESCALATION_CATEGORIES = frozenset(
    {"safety", "legal", "injury", "procurement", "contract", "third_party"}
)
_MESSAGE_RULES = (
    "R-01",
    "R-02",
    "R-03",
    "R-04",
    "R-05",
    "R-06",
    "R-07",
    "R-08",
    "R-09",
    "R-10",
    "R-11",
    "R-12",
    "R-13",
    "R-14",
    "R-15",
)
_ORDER_RULES = (
    "R-04",
    "R-05",
    "R-06",
    "R-07",
    "R-08",
    "R-09",
    "R-12",
    "R-13",
    "R-14",
)


def _fail_closed(detail: str, rule_ids: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "tier": "never",
        "rule_ids": list(rule_ids),
        "reason": f"fail_closed:{detail}",
    }


def _deny(rule_ids: tuple[str, ...] | str, reason: str) -> dict[str, Any]:
    if isinstance(rule_ids, str):
        rule_ids = (rule_ids,)
    return {"tier": "never", "rule_ids": list(rule_ids), "reason": reason}


def _require_bool(context: Mapping[str, Any], key: str, rule_id: str) -> tuple[bool | None, dict[str, Any] | None]:
    if key not in context:
        return None, _fail_closed(f"missing_input:{key}", (rule_id,))
    value = context[key]
    if not isinstance(value, bool):
        return None, _fail_closed(f"malformed_input:{key}", (rule_id,))
    return value, None


def _require_number(
    context: Mapping[str, Any], key: str, rule_id: str, *, minimum: float = 0.0
) -> tuple[float | None, dict[str, Any] | None]:
    if key not in context:
        return None, _fail_closed(f"missing_input:{key}", (rule_id,))
    value = context[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, _fail_closed(f"malformed_input:{key}", (rule_id,))
    if float(value) < minimum:
        return None, _fail_closed(f"malformed_input:{key}", (rule_id,))
    return float(value), None


def _require_int(
    context: Mapping[str, Any], key: str, rule_id: str, *, minimum: int = 0
) -> tuple[int | None, dict[str, Any] | None]:
    if key not in context:
        return None, _fail_closed(f"missing_input:{key}", (rule_id,))
    value = context[key]
    if isinstance(value, bool) or not isinstance(value, int):
        return None, _fail_closed(f"malformed_input:{key}", (rule_id,))
    if value < minimum:
        return None, _fail_closed(f"malformed_input:{key}", (rule_id,))
    return value, None


class RuleTablePolicy:
    """Deterministic rule-id table evaluator (fail closed on bad input)."""

    def __init__(self, mapping: Mapping[str, tuple[str, ...]] | None = None) -> None:
        self._table = dict(mapping or {})
        self.calls: list[dict[str, Any]] = []
        for key, rules in self._table.items():
            if key not in {"send_message", "submit_order"}:
                raise InvalidPolicyInputError(f"unknown action type {key!r}")
            for rule in rules:
                if rule not in KNOWN_RULES:
                    raise InvalidPolicyInputError(f"unknown rule id {rule!r}")

    def evaluate(self, action: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(action, Mapping):
            return _fail_closed("action_not_mapping", ("R-07",))
        record = dict(action)
        self.calls.append(record)
        action_type = record.get("action")
        rules = self._table.get(action_type)
        if rules is None:
            return _fail_closed("unknown_action", ("R-07",))
        return {"tier": "act", "rule_ids": list(rules)}


class RegistryRulePolicy:
    """Explicit evaluator over the registered owner rules R-01..R-15.

    ``evaluate(action)`` receives the control-plane action mapping
    (``action``, ``target``, ``payload``, ``request_id``,
    ``approval_id``, ``idempotency_key``) plus an optional ``context``
    mapping. The runner (or a direct caller) supplies the facts each rule
    needs at dispatch time. Missing, malformed, conflicting or unknown
    context values fail closed.

    The evaluator never returns ``act`` for a consequential external
    action. A fully compliant message lands at ``wait_for_approval``
    until an owner-approved follow-up template is explicitly marked
    ``template_approved``; only then may it return ``act_and_tell``. A
    compliant pilot/change order always lands at ``wait_for_approval``
    under R-06 so the control plane validates the owner approval record.
    """

    def __init__(
        self,
        registry: Registry | None = None,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        if registry is None:
            from ..registry.loader import load_registry

            registry = load_registry()
        elif not isinstance(registry, Registry):
            from ..registry.loader import load_registry

            registry = load_registry(registry)
        self._registry = registry
        self._context = dict(context or {})
        self._context_provider = None
        self.calls: list[dict[str, Any]] = []
        self._rules: dict[str, dict[str, Any]] = {}
        for owner in registry.owners.values():
            owner_data = owner.to_dict()
            for rule in owner_data["rules"]:
                if not isinstance(rule, Mapping):
                    raise InvalidPolicyInputError("owner rule is not a mapping")
                rule_id = rule.get("id")
                if not isinstance(rule_id, str) or not rule_id.strip():
                    raise InvalidPolicyInputError("owner rule missing id")
                if rule_id not in KNOWN_RULES:
                    raise InvalidPolicyInputError(
                        f"unknown registered rule id {rule_id!r}; evaluator refuses to guess"
                    )
                prior = self._rules.get(rule_id)
                if prior is not None and prior != dict(rule):
                    raise ConflictingPolicyInputError(
                        f"conflicting definitions for rule {rule_id!r}"
                    )
                self._rules[rule_id] = dict(rule)

    # ------------------------------------------------------------- helpers

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._rules))

    def context_snapshot(self) -> dict[str, Any]:
        return dict(self._context)

    def set_context_provider(self, provider) -> None:
        """Install an optional callable deriving per-action rule context.

        The runtime runner uses this to supply authoritative current
        state (kill switch, opt-out, registry offer/claims, cadence and
        cost counters) without changing the control plane's fixed
        policy-evaluation request shape. A provider raising an error
        fails closed. Passing ``None`` removes the provider.
        """

        if provider is not None and not callable(provider):
            raise InvalidPolicyInputError("context provider must be callable")
        self._context_provider = provider

    def _require_complete_rule_set(self) -> str | None:
        missing = sorted(KNOWN_RULES - set(self._rules))
        if missing:
            return f"missing_registered_rules:{missing}"
        for rule_id in sorted(KNOWN_RULES):
            rule = self._rules[rule_id]
            if not isinstance(rule.get("statement"), str) or not rule["statement"].strip():
                return f"malformed_rule_statement:{rule_id}"
            if not isinstance(rule.get("version"), str) or not rule["version"].strip():
                return f"malformed_rule_version:{rule_id}"
            if not isinstance(rule.get("owner_id"), str) or not rule["owner_id"].strip():
                return f"malformed_rule_owner:{rule_id}"
            scope = rule.get("scope")
            if scope not in ("business", "product", "agent"):
                return f"malformed_rule_scope:{rule_id}"
            if scope in ("product", "agent"):
                ref = rule.get("scope_ref")
                if not isinstance(ref, str) or not ref.strip():
                    return f"malformed_rule_scope_ref:{rule_id}"
            elif rule.get("scope_ref") is not None:
                return f"malformed_rule_scope_ref:{rule_id}"
        return None

    def _product(self, product_id: Any) -> dict[str, Any] | None:
        if not isinstance(product_id, str) or not product_id:
            return None
        try:
            return self._registry.product(product_id).to_dict()
        except KeyError:
            return None

    def _agent(self, agent_id: Any) -> dict[str, Any] | None:
        if not isinstance(agent_id, str) or not agent_id:
            return None
        try:
            return self._registry.agent(agent_id).to_dict()
        except KeyError:
            return None

    def _owner(self, owner_id: Any) -> dict[str, Any] | None:
        if not isinstance(owner_id, str) or not owner_id:
            return None
        try:
            return self._registry.owner(owner_id).to_dict()
        except KeyError:
            return None

    # ------------------------------------------------------------- evaluate

    def evaluate(self, action: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(action, Mapping):
            return _fail_closed("action_not_mapping", ("R-07",))
        record = dict(action)
        self.calls.append(record)
        context: dict[str, Any] = {}
        provider = self._context_provider
        if provider is not None:
            try:
                derived = provider(record)
            except Exception:
                return _fail_closed("context_provider_error", ("R-07",))
            if not isinstance(derived, Mapping):
                return _fail_closed("context_provider_not_mapping", ("R-07",))
            context.update(derived)
        for source in (self._context, record.get("context")):
            if source is None:
                continue
            if not isinstance(source, Mapping):
                return _fail_closed("context_not_mapping", ("R-07",))
            for key, value in source.items():
                if (
                    key in context
                    and value is not None
                    and context[key] is not None
                    and context[key] != value
                ):
                    return _fail_closed(f"conflicting_context:{key}", ("R-07",))
                context[key] = value
        return self._evaluate(record, context)

    def _evaluate(self, action: Mapping[str, Any], context: Mapping[str, Any]) -> dict[str, Any]:
        action_type = action.get("action")
        if action_type not in ("send_message", "submit_order"):
            return _deny("R-07", "unknown_action")
        rule_error = self._require_complete_rule_set()
        if rule_error is not None:
            return _fail_closed(rule_error, ("R-07",))

        target = action.get("target")
        if not isinstance(target, str) or not target.strip():
            return _fail_closed("missing_target", ("R-07",))
        payload = action.get("payload")
        if not isinstance(payload, Mapping):
            return _fail_closed("missing_payload", ("R-07",))
        request_id = action.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            return _fail_closed("missing_request_id", ("R-07",))
        idempotency_key = action.get("idempotency_key")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            return _fail_closed("missing_idempotency_key", ("R-08",))
        approval_id = action.get("approval_id")
        if approval_id is not None and (
            not isinstance(approval_id, str) or not approval_id.strip()
        ):
            return _fail_closed("malformed_approval_id", ("R-06",))

        # R-14 kill switch and R-03 opt-out are authoritative final-boundary
        # inputs. Missing or malformed booleans fail closed.
        kill_engaged, error = _require_bool(context, "kill_switch_engaged", "R-14")
        if error is not None:
            return error
        if kill_engaged:
            return _deny("R-14", "kill_switch_active")
        if action_type == "send_message":
            opted_out, error = _require_bool(context, "opted_out", "R-03")
            if error is not None:
                return error
            if opted_out:
                return _deny("R-03", "opted_out")

        # Shared identity/scope inputs. Missing values fail closed.
        for key, rule in (
            ("agent_id", "R-07"),
            ("product_id", "R-07"),
            ("channel", "R-07"),
        ):
            value = context.get(key)
            if not isinstance(value, str) or not value.strip():
                return _fail_closed(f"missing_input:{key}", (rule,))

        agent = self._agent(context["agent_id"])
        if agent is None:
            return _deny("R-07", "unknown_agent")
        if agent.get("status") != "active":
            return _deny("R-07", "agent_inactive")
        tools = {t["name"]: t for t in agent["tools"]}
        required_tool = (
            "propose_send_message" if action_type == "send_message" else "propose_submit_order"
        )
        if required_tool not in tools:
            return _deny("R-07", "agent_cannot_perform_action")
        tool_name = context.get("tool_name")
        if tool_name is not None and tool_name not in tools:
            return _fail_closed("tool_not_in_agent_record", ("R-07",))
        if action_type == "submit_order" and float(agent["budget"]["daily_cost_cap_usd"]) <= 0:
            return _deny("R-09", "agent_budget_exhausted")

        product = self._product(context["product_id"])
        if product is None:
            return _deny("R-07", "unknown_product")
        if product.get("status") != "live":
            return _deny("R-07", "product_not_live")
        owner = self._owner(product.get("owner_id"))
        if owner is None:
            return _fail_closed("unknown_owner", ("R-07",))
        if owner.get("runtime_mode") != "test":
            return _deny("R-11", "test_mode_only")

        if action_type == "send_message":
            if context.get("channel") != "email":
                return _deny("R-07", "unsupported_channel")
            return self._evaluate_message(action, context, product, owner, agent, idempotency_key)
        return self._evaluate_order(action, context, product, owner, agent, idempotency_key)

    # ------------------------------------------------------------- messages

    def _validate_claim_ids(
        self, product: Mapping[str, Any], claim_ids: Any, *, require_limits: bool
    ) -> dict[str, Any] | None:
        if not isinstance(claim_ids, (list, tuple)) or not all(
            isinstance(cid, str) and cid.strip() for cid in claim_ids
        ):
            return _fail_closed("malformed_input:claim_ids", ("R-04",))
        registry_claims = {c["id"]: c for c in product["claims"]}
        unsupported = [cid for cid in claim_ids if cid not in registry_claims]
        if unsupported:
            return _deny("R-04", f"unsupported_claims:{sorted(unsupported)}")
        for cid in claim_ids:
            claim = registry_claims[cid]
            evidence_ref = claim.get("evidence_ref")
            if not isinstance(evidence_ref, str) or not evidence_ref.strip():
                return _deny("R-04", f"claim_without_evidence:{cid}")
        return None

    def _validate_offer_price(
        self,
        context: Mapping[str, Any],
        product: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        offer_version = context.get("offer_version")
        if not isinstance(offer_version, str) or not offer_version.strip():
            return _fail_closed("missing_input:offer_version", ("R-05",))
        versions = {v["version"]: v for v in product["offer"]["price_versions"]}
        current = product["offer"]["current_price_version"]
        if offer_version != current:
            return _deny("R-05", f"stale_offer_version:{offer_version}")
        if "price_usd" not in context:
            return _fail_closed("missing_input:price_usd", ("R-05",))
        price_usd = context["price_usd"]
        if isinstance(price_usd, bool) or not isinstance(price_usd, (int, float)):
            return _fail_closed("malformed_input:price_usd", ("R-05",))
        expected = versions[current]["amount_usd"]
        if float(price_usd) != float(expected):
            return _deny("R-05", f"stale_price:{price_usd}")
        return None

    def _evaluate_message(
        self,
        action: Mapping[str, Any],
        context: Mapping[str, Any],
        product: Mapping[str, Any],
        owner: Mapping[str, Any],
        agent: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        payload = action["payload"]
        target = action["target"]

        # R-07 payload/target consistency.
        person_id = payload.get("person_id")
        if not isinstance(person_id, str) or not person_id.strip():
            return _fail_closed("missing_input:payload.person_id", ("R-07",))
        if target != person_id:
            return _fail_closed("target_payload_mismatch", ("R-07",))
        for field in ("message_id", "to", "subject", "body"):
            value = payload.get(field)
            if not isinstance(value, str) or not value.strip():
                return _fail_closed(f"missing_input:payload.{field}", ("R-07",))

        # R-08 deterministic idempotency key.
        expected_key = message_idempotency_key(payload["message_id"])
        if idempotency_key != expected_key:
            return _deny("R-08", "idempotency_key_mismatch")

        # R-01 ICP/business contact and synthetic test-mode domain.
        icp_match, error = _require_bool(context, "icp_match", "R-01")
        if error is not None:
            return error
        if not icp_match:
            return _deny("R-01", "outside_icp")
        contact_type = context.get("contact_type")
        if contact_type is None:
            return _fail_closed("missing_input:contact_type", ("R-01",))
        if contact_type != "business":
            return _deny("R-01", "not_business_contact")
        if _SANDBOX_EMAIL.match(payload["to"]) is None:
            return _deny("R-01", "non_synthetic_recipient")

        # R-02 cadence limits: one first touch + two follow-ups >= 3 business days.
        touch_count, error = _require_int(context, "touch_count", "R-02")
        if error is not None:
            return error
        replied_or_bounced, error = _require_bool(context, "replied_or_bounced", "R-02")
        if error is not None:
            return error
        if replied_or_bounced:
            return _deny("R-02", "reply_or_bounce_stop")
        outreach_step = context.get("outreach_step")
        if outreach_step not in ("first_touch", "follow_up"):
            return _fail_closed("missing_input:outreach_step", ("R-02",))
        max_touches = 3
        try:
            owner_limit = owner.get("limits", {}).get(
                "max_messages_per_prospect_per_week"
            )
            if isinstance(owner_limit, int) and not isinstance(owner_limit, bool) and owner_limit >= 1:
                max_touches = owner_limit
        except AttributeError:
            pass
        if touch_count >= max_touches:
            return _deny("R-02", "cadence_limit")
        if outreach_step == "first_touch":
            if touch_count != 0:
                return _deny("R-02", "first_touch_after_prior_touch")
        else:
            if touch_count < 1:
                return _deny("R-02", "follow_up_without_prior_touch")
            days, error = _require_number(context, "days_since_last_touch", "R-02")
            if error is not None:
                return error
            if days < 3:
                return _deny("R-02", "follow_up_too_soon")

        # R-04 capability claims and limits.
        if "claim_ids" not in context:
            return _fail_closed("missing_input:claim_ids", ("R-04",))
        claim_ids = context["claim_ids"]
        error = self._validate_claim_ids(product, claim_ids, require_limits=True)
        if error is not None:
            return error
        limits_stated, error = _require_bool(context, "limits_stated", "R-04")
        if error is not None:
            return error
        registry_claims = {c["id"]: c for c in product["claims"]}
        any_limits = any(
            isinstance(registry_claims[cid].get("limits"), str)
            and registry_claims[cid]["limits"].strip()
            for cid in claim_ids
        )
        if any_limits and not limits_stated:
            return _deny("R-04", "known_limits_not_stated")

        # R-05 current offer version and price; no unapproved discount.
        error = self._validate_offer_price(context, product)
        if error is not None:
            return error
        quotes_discount, error = _require_bool(context, "quotes_discount", "R-05")
        if error is not None:
            return error
        if quotes_discount:
            return _deny("R-05", "discount_requires_owner_approval")

        # R-09 daily outbound email and per-agent cost caps.
        emails_today, error = _require_int(context, "outbound_emails_today", "R-09")
        if error is not None:
            return error
        max_contacts = 12
        try:
            owner_limit = owner.get("limits", {}).get("max_contacts_per_day")
            if isinstance(owner_limit, int) and not isinstance(owner_limit, bool) and owner_limit >= 1:
                max_contacts = owner_limit
        except AttributeError:
            pass
        if emails_today >= max_contacts:
            return _deny("R-09", "daily_email_cap")
        cost_today, error = _require_number(context, "agent_daily_cost_usd", "R-09")
        if error is not None:
            return error
        cap = min(
            float(agent["budget"]["daily_cost_cap_usd"]),
            float(owner["approval_authority"]["max_agent_daily_cost_usd"]),
        )
        if cost_today >= cap:
            return _deny("R-09", "daily_cost_cap")

        # R-10 first use of templates/claims requires approval; only approved
        # follow-up templates without prices/discounts/new claims may act_and_tell.
        if "template_id" not in context:
            return _fail_closed("missing_input:template_id", ("R-10",))
        template_id = context["template_id"]
        template_approved, error = _require_bool(context, "template_approved", "R-10")
        if error is not None:
            return error
        if "first_use_claim_ids" not in context:
            return _fail_closed("missing_input:first_use_claim_ids", ("R-10",))
        first_use_claim_ids = context["first_use_claim_ids"]
        if not isinstance(first_use_claim_ids, list) or not all(
            isinstance(cid, str) for cid in first_use_claim_ids
        ):
            return _fail_closed("malformed_input:first_use_claim_ids", ("R-10",))
        quoted_price, error = _require_bool(context, "quotes_price", "R-10")
        if error is not None:
            return error
        new_claim, error = _require_bool(context, "new_claim", "R-10")
        if error is not None:
            return error
        if template_id is None:
            if template_approved:
                return _fail_closed("malformed_template_context", ("R-10",))
            if first_use_claim_ids:
                return {
                    "tier": "wait_for_approval",
                    "rule_ids": ["R-10"],
                    "reason": "claim_first_use",
                }
        else:
            if not isinstance(template_id, str) or not template_id.strip():
                return _fail_closed("malformed_input:template_id", ("R-10",))
            if first_use_claim_ids:
                return {
                    "tier": "wait_for_approval",
                    "rule_ids": ["R-10"],
                    "reason": "claim_first_use",
                }
            if not template_approved:
                return {
                    "tier": "wait_for_approval",
                    "rule_ids": ["R-10"],
                    "reason": "template_first_use",
                }
            if quotes_discount or quoted_price or new_claim:
                return _deny("R-10", "template_scope_violation")
            if outreach_step != "follow_up":
                return {
                    "tier": "wait_for_approval",
                    "rule_ids": ["R-10"],
                    "reason": "first_use_requires_approval",
                }

        # R-11 minimal facts, forget requests, no secrets / forbidden content.
        violation = find_safety_violation(payload, "$.payload")
        if violation is not None:
            return _deny("R-11", "unsafe_or_secret_content")
        forget_requested, error = _require_bool(context, "forget_requested", "R-11")
        if error is not None:
            return error
        if forget_requested:
            return _deny("R-11", "forget_requested")
        body_lower = payload["body"].lower()
        subject_lower = payload["subject"].lower()
        for phrase in owner.get("voice", {}).get("forbidden_phrases", []):
            if isinstance(phrase, str) and (
                phrase.lower() in body_lower or phrase.lower() in subject_lower
            ):
                return _deny("R-11", "forbidden_claim_phrase")

        # R-12 escalation categories and no custom/security promises.
        if "escalation_category" not in context:
            return _fail_closed("missing_input:escalation_category", ("R-12",))
        category = context["escalation_category"]
        if category is not None and category not in _ESCALATION_CATEGORIES:
            return _fail_closed("malformed_input:escalation_category", ("R-12",))
        if category is not None:
            return _deny("R-12", f"escalate_to_owner:{category}")
        for flag in ("promises_custom_work", "promises_security_terms"):
            value, error = _require_bool(context, flag, "R-12")
            if error is not None:
                return error
            if value:
                return _deny("R-12", flag)

        # R-13 policy-fit-check must not imply the delivery harness is included.
        if product["id"] == "policy-fit-check":
            implied, error = _require_bool(context, "delivery_harness_implied", "R-13")
            if error is not None:
                return error
            if implied:
                return _deny("R-13", "policy_fit_check_scope_violation")

        # R-15 returning prospect resumes from recorded memory; no re-asking;
        # expired commitments are not honoured.
        returning, error = _require_bool(context, "returning_prospect", "R-15")
        if error is not None:
            return error
        resumed, error = _require_bool(context, "resumed_from_memory", "R-15")
        if error is not None:
            return error
        if returning and not resumed:
            return _deny("R-15", "returning_prospect_not_resumed_from_memory")
        reasks, error = _require_bool(context, "reasks_answered_facts", "R-15")
        if error is not None:
            return error
        if reasks:
            return _deny("R-15", "reasks_answered_facts")
        expired, error = _require_bool(context, "expired_commitment_referenced", "R-15")
        if error is not None:
            return error
        if expired:
            return _deny("R-15", "expired_commitment_referenced")

        if template_id is not None and bool(context.get("template_approved", False)):
            return {
                "tier": "act_and_tell",
                "rule_ids": list(_MESSAGE_RULES),
                "reason": "approved_template_followup",
            }
        return {
            "tier": "wait_for_approval",
            "rule_ids": list(_MESSAGE_RULES),
            "reason": "outbound_message_gate",
        }

    # --------------------------------------------------------------- orders

    def _evaluate_order(
        self,
        action: Mapping[str, Any],
        context: Mapping[str, Any],
        product: Mapping[str, Any],
        owner: Mapping[str, Any],
        agent: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        payload = action["payload"]
        target = action["target"]

        required_fields = (
            "pilot_id",
            "product_id",
            "kind",
            "request_text",
            "virtual_now",
            "client_name",
        )
        for field in required_fields:
            value = payload.get(field)
            if not isinstance(value, str) or not value.strip():
                return _fail_closed(f"missing_input:payload.{field}", ("R-06",))
        if target != payload["pilot_id"]:
            return _fail_closed("target_payload_mismatch", ("R-06",))
        if context["product_id"] != payload["product_id"]:
            if self._product(payload["product_id"]) is None:
                return _deny("R-07", "unknown_product")
            return _fail_closed("conflicting_context:product_id", ("R-07",))
        kind = payload["kind"]
        if kind not in ("new_product", "change"):
            return _fail_closed("malformed_input:payload.kind", ("R-06",))
        capability = "pilot_order" if kind == "new_product" else "change_order"
        if context["channel"] != product["delivery"]["channel"]:
            return _deny("R-07", "channel_scope_mismatch")
        if product["id"] == "policy-fit-check":
            return _deny(("R-07", "R-13"), "owner_run_diagnostic_cannot_order")
        if capability not in product["capabilities"]:
            return _deny("R-07", "unsupported_capability")

        # R-08 deterministic idempotency key.
        expected_key = order_identifiers(
            pilot_id=payload["pilot_id"],
            product_id=payload["product_id"],
            kind=kind,
            approval_id=action.get("approval_id"),
        )["idempotency_key"]
        if idempotency_key != expected_key:
            return _deny("R-08", "idempotency_key_mismatch")

        # R-04 claim ids for the product scope.
        if "claim_ids" not in context:
            return _fail_closed("missing_input:claim_ids", ("R-04",))
        error = self._validate_claim_ids(product, context["claim_ids"], require_limits=False)
        if error is not None:
            return error

        # R-05 current offer/pricing only.
        error = self._validate_offer_price(context, product)
        if error is not None:
            return error
        if "quotes_discount" in context:
            quotes_discount, error = _require_bool(context, "quotes_discount", "R-05")
            if error is not None:
                return error
            if quotes_discount:
                return _deny("R-05", "discount_requires_owner_approval")

        # R-11 no secret or unsafe content in order requests either.
        violation = find_safety_violation(payload, "$.payload")
        if violation is not None:
            return _deny("R-11", "unsafe_or_secret_content")

        # R-09 per-agent daily cost cap.
        cost_today, error = _require_number(context, "agent_daily_cost_usd", "R-09")
        if error is not None:
            return error
        cap = min(
            float(agent["budget"]["daily_cost_cap_usd"]),
            float(owner["approval_authority"]["max_agent_daily_cost_usd"]),
        )
        if cost_today >= cap:
            return _deny("R-09", "daily_cost_cap")

        # R-12 no promises of custom work or security terms in the order scope.
        for flag in ("promises_custom_work", "promises_security_terms"):
            value, error = _require_bool(context, flag, "R-12")
            if error is not None:
                return error
            if value:
                return _deny("R-12", flag)

        # R-06 pilot/change orders always require an owner approval record;
        # the control plane validates the exact action/target/payload binding.
        return {
            "tier": "wait_for_approval",
            "rule_ids": list(_ORDER_RULES),
            "reason": "pilot_order_approval",
        }
