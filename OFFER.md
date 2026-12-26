# Offer

The offer is drawn from the product registry entries (`registries/products/*.json`), so the registry and this document never disagree.

## delivery-harness (version 1.0.0, status live)

- Summary: A deterministic, test-mode refund-desk delivery harness that accepts Factory contract v1 orders, discovers client rules, builds and checks a versioned policy release, and serves refund tickets through recorded tool actions.
- What it delivers: Deliver a reviewed, versioned refund-desk policy release and serve test-world refund tickets with deterministic rules and recorded handoffs.
- For whom: Small DTC or subscription commerce teams with a written or semi-written returns policy and a test world exposing helpdesk and payment tools.
- Price: unit paid_pilot; versions v2 = 3200 USD (from 2026-12-07); v1 = 2500 USD (from 2026-11-01).
- Delivery channel: factory_contract_v1 (contract 1), mode test.

Capability and limit claims, each linked to its evidence:

| Claim | Type | Statement | Evidence file |
|---|---|---|---|
| delivery-harness:EH-01 | capability | Implements Factory contract v1 tools describe, submit_order, order_status and deliver over Relay with a local JSON-RPC HTTP path. | delivery-harness:halden_harness/contract.py; halden_harness/relay.py; tests/test_contract.py; tests/test_relay_protocol.py; tests/test_relay_http.py |
| delivery-harness:EH-01:limits | limit | Current tree is not live-validated in Sim Hours; historical runs predate the current integration. | delivery-harness:halden_harness/contract.py; halden_harness/relay.py; tests/test_contract.py; tests/test_relay_protocol.py; tests/test_relay_http.py |
| delivery-harness:EH-02 | capability | Duplicate submit_order with the same order_id and same run returns the first response and creates one order; a cross-run duplicate is not reported as success. | delivery-harness:halden_harness/contract.py; tests/test_contract.py::test_submit_duplicate_order_and_discovery; tests/test_contract.py::test_cross_run_duplicate_order_is_not_reported_as_success |
| delivery-harness:EH-02:limits | limit | Idempotency is scoped to one harness data directory and run; there is no cancel or outcome-query tool. | delivery-harness:halden_harness/contract.py; tests/test_contract.py::test_submit_duplicate_order_and_discovery; tests/test_contract.py::test_cross_run_duplicate_order_is_not_reported_as_success |
| delivery-harness:EH-04 | capability | Uses a deterministic Python refund policy engine with exact Decimal money, no LLM, and recorded local test coverage for R1-R12 and E1-E10. | delivery-harness:halden_harness/policy.py; halden_harness/selftest.py; tests/test_policy.py; tests/test_scenario.py |
| delivery-harness:EH-04:limits | limit | R7 and R12 interaction is unverified; client-specific extraction covers only three rule families; the rule set is Halden-specific unless configured. | delivery-harness:halden_harness/policy.py; halden_harness/selftest.py; tests/test_policy.py; tests/test_scenario.py |
| delivery-harness:EH-06 | capability | Client-specific rules stay in needs_review until explicit review; approval regenerates, checks, commits and activates the product release; rejection leaves the prior policy in force. | delivery-harness:halden_harness/review.py; halden_harness/orchestrator.py; tests/test_change_review_workflow.py; tests/test_missing_item_rule.py |
| delivery-harness:EH-06:limits | limit | Review is a local CLI action; photo-verification and packing-cutoff rules cannot be approved; the generated product is not the serving runtime for deliveries. | delivery-harness:halden_harness/review.py; halden_harness/orchestrator.py; tests/test_change_review_workflow.py; tests/test_missing_item_rule.py |
| delivery-harness:EH-09 | capability | Persists orders, deliveries, approvals, policies and pending tasks in SQLite and resumes unfinished orders and pending approvals after restart. | delivery-harness:halden_harness/store.py; halden_harness/orchestrator.py; tests/test_contract.py::test_e1_delivery_and_repeat_id_restart; tests/test_resilience.py |
| delivery-harness:EH-09:limits | limit | Idempotency is per action type; the Relay reply-once guard is per process and restart relies on stored results and world idempotency keys. | delivery-harness:halden_harness/store.py; halden_harness/orchestrator.py; tests/test_contract.py::test_e1_delivery_and_repeat_id_restart; tests/test_resilience.py |
| delivery-harness:EH-11 | capability | Safety, legal, dispute, repeat-return and unreadable-ticket cases hand off to a person with no money movement. | delivery-harness:halden_harness/desk.py; halden_harness/policy.py; tests/test_safety_review.py; tests/test_contract.py |
| delivery-harness:EH-11:limits | limit | A historical run handed off unreadable tickets due to an unrecognised payload shape; the parser was updated but the current tree has not been re-run live. | delivery-harness:halden_harness/desk.py; halden_harness/policy.py; tests/test_safety_review.py; tests/test_contract.py |
| delivery-harness:limit-01 | limit | Test mode only: no real money, no production store and no real customer data. | registries/products/delivery-harness.json#limits |
| delivery-harness:limit-02 | limit | Does not use an LLM and does not guarantee live platform behavior. | registries/products/delivery-harness.json#limits |
| delivery-harness:limit-03 | limit | Does not handle photo attachments or automatically change kitchen schedules or cutoffs. | registries/products/delivery-harness.json#limits |
| delivery-harness:limit-04 | limit | Client-specific rules are limited and require explicit review; photo and cutoff rules are blocked. | registries/products/delivery-harness.json#limits |
| delivery-harness:limit-05 | limit | Historical Sim Hours results do not validate the current tree; live validation is not established. | registries/products/delivery-harness.json#limits |
| delivery-harness:limit-06 | limit | Factory contract v1 exposes no cancel tool and no outcome query. | registries/products/delivery-harness.json#limits |
| delivery-harness:limit-07 | limit | Relay webhook items are unsigned; Standard Webhooks verification applies only to the optional local HTTP endpoint. | registries/products/delivery-harness.json#limits |
| delivery-harness:objection:OBJ-01 | objection | No. It uses a deterministic Python policy engine with exact Decimal money; no model is called. Rule coverage is limited to the configured and recognised rule families. | registries/products/delivery-harness.json#objections.OBJ-01 |
| delivery-harness:objection:OBJ-02 | objection | Client-specific rules stay in needs_review until an operator approves them. Photo-verification and packing-cutoff rules cannot be approved because the harness has no execution tool for them. | registries/products/delivery-harness.json#objections.OBJ-02 |
| delivery-harness:objection:OBJ-03 | objection | Factory contract v1 exposes describe, submit_order, order_status and deliver. Order status shows the lifecycle state, but there is no cancel tool or separate outcome query. | registries/products/delivery-harness.json#objections.OBJ-03 |
| delivery-harness:objection:OBJ-04 | objection | Local tests and mock-world evidence exist, but the current tree has no live validation. A pilot is a test-mode evaluation against your test world, not a production rollout. | registries/products/delivery-harness.json#objections.OBJ-04 |
| delivery-harness:price:v1 | price | {"amount_usd":2500,"currency":"USD","version":"v1"} | registries/products/delivery-harness.json#offer |
| delivery-harness:price:v2 | price | {"amount_usd":3200,"currency":"USD","version":"v2"} | registries/products/delivery-harness.json#offer |

What it does not do:

- Production refund desks or live money movement.
- Photo-based spoiled-item verification or automatic packing-cutoff schedule changes.
- Legal, safety or compliance certification.
- Test mode only: no real money, no production store and no real customer data.
- Does not use an LLM and does not guarantee live platform behavior.
- Does not handle photo attachments or automatically change kitchen schedules or cutoffs.
- Client-specific rules are limited and require explicit review; photo and cutoff rules are blocked.
- Historical Sim Hours results do not validate the current tree; live validation is not established.
- Factory contract v1 exposes no cancel tool and no outcome query.
- Relay webhook items are unsigned; Standard Webhooks verification applies only to the optional local HTTP endpoint.
- Objection OBJ-01: Does the delivery harness use an LLM to decide refunds? - No. It uses a deterministic Python policy engine with exact Decimal money; no model is called. Rule coverage is limited to the configured and recognised rule families.
- Objection OBJ-02: Who reviews client-specific rule changes? - Client-specific rules stay in needs_review until an operator approves them. Photo-verification and packing-cutoff rules cannot be approved because the harness has no execution tool for them.
- Objection OBJ-03: Can a pilot be cancelled or can we query its final outcome? - Factory contract v1 exposes describe, submit_order, order_status and deliver. Order status shows the lifecycle state, but there is no cancel tool or separate outcome query.
- Objection OBJ-04: Has this run live in Sim Hours? - Local tests and mock-world evidence exist, but the current tree has no live validation. A pilot is a test-mode evaluation against your test world, not a production rollout.

## policy-fit-check (version 1.0.0, status live)

- Summary: A fixed-scope, owner-run written diagnostic that encodes a client's written refund policy in the harness's deterministic Decimal rule engine and reports contradictions, ambiguities and boundary failures.
- What it delivers: Deliver a written findings report over five business days listing policy contradictions, ambiguities, edge-case failures and suggested wording.
- For whom: Small commerce or subscription teams with a written or semi-written returns policy, inconsistent edge-case handling and no in-house engineering capacity for a full desk.
- Price: unit fixed_fee_diagnostic; versions v1 = 1500 USD (from 2026-12-07).
- Delivery channel: owner_run_diagnostic (contract owner-checklist-v1), mode test.

Capability and limit claims, each linked to its evidence:

| Claim | Type | Statement | Evidence file |
|---|---|---|---|
| policy-fit-check:PC-01 | capability | Encodes written return and refund rules in a deterministic Decimal engine with no LLM. | delivery-harness:halden_harness/policy.py; REPORT.md |
| policy-fit-check:PC-01:limits | limit | Covers only rule families the engine models; no legal advice and no live integration. | delivery-harness:halden_harness/policy.py; REPORT.md |
| policy-fit-check:PC-02 | capability | Runs rule-derived self-checks and boundary cases, including policy and scenario tests. | delivery-harness:halden_harness/selftest.py; tests/test_policy.py; tests/test_scenario.py |
| policy-fit-check:PC-02:limits | limit | Reference scenarios follow the Halden R1-R12 pattern; client-specific extraction recognises only three rule kinds, so scope is limited to modelled families. | delivery-harness:halden_harness/selftest.py; tests/test_policy.py; tests/test_scenario.py |
| policy-fit-check:PC-03 | capability | Produces a runnable check artifact for the modelled rules. | delivery-harness:halden_harness/product_gen.py; tests/test_product_workflow.py::test_generated_checks_fail_when_required_rule_missing |
| policy-fit-check:PC-03:limits | limit | The generated artifact evaluates rules; it is not a deployed desk and does not process real refunds. | delivery-harness:halden_harness/product_gen.py; tests/test_product_workflow.py::test_generated_checks_fail_when_required_rule_missing |
| policy-fit-check:limit-01 | limit | Owner-run written diagnostic only; no live integration, deployment or hosted service. | registries/products/policy-fit-check.json#limits |
| policy-fit-check:limit-02 | limit | No legal or compliance certification and not a substitute for the delivery harness. | registries/products/policy-fit-check.json#limits |
| policy-fit-check:limit-03 | limit | No photo or packing-cutoff automation. | registries/products/policy-fit-check.json#limits |
| policy-fit-check:limit-04 | limit | No real refunds, real money or real customer data. | registries/products/policy-fit-check.json#limits |
| policy-fit-check:limit-05 | limit | Client-specific rule extraction is scoped to the modelled rule families. | registries/products/policy-fit-check.json#limits |
| policy-fit-check:objection:OBJ-01 | objection | No. It is a written owner-run diagnostic and a runnable check artifact over modelled rule families. It does not deploy a desk, integrate live systems or process real refunds. | registries/products/policy-fit-check.json#objections.OBJ-01 |
| policy-fit-check:objection:OBJ-02 | objection | No. It reports contradictions, ambiguities and edge cases in the written policy using deterministic rule checks; it is not legal or compliance certification. | registries/products/policy-fit-check.json#objections.OBJ-02 |
| policy-fit-check:price:v1 | price | {"amount_usd":1500,"currency":"USD","version":"v1"} | registries/products/policy-fit-check.json#offer |

What it does not do:

- Legal or compliance advice or certification.
- Deployment, live integration or a production refund desk.
- Photo verification, packing-cutoff automation or real refunds.
- Owner-run written diagnostic only; no live integration, deployment or hosted service.
- No legal or compliance certification and not a substitute for the delivery harness.
- No photo or packing-cutoff automation.
- No real refunds, real money or real customer data.
- Client-specific rule extraction is scoped to the modelled rule families.
- Objection OBJ-01: Does this deploy a refund desk and process our real refunds? - No. It is a written owner-run diagnostic and a runnable check artifact over modelled rule families. It does not deploy a desk, integrate live systems or process real refunds.
- Objection OBJ-02: Is the findings report legal or compliance advice? - No. It reports contradictions, ambiguities and edge cases in the written policy using deterministic rule checks; it is not legal or compliance certification.

