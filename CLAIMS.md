# Claims

Every claim made about the system is listed with the file that backs it.

## Claims recorded in the run (39)

| Claim | Type | Statement | Evidence |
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

## Claims about the system (verified facts)

| Claim | Backing file |
|---|---|
| The controlled sales week recorded 66 tasks: 63 executed (10 completed, 52 confirmed, 1 recorded), 3 refused, 0 skipped. | traces/sales_week_tasks.jsonl; traces/sales_week_report.json |
| The ledger holds 50 send_message and 2 submit_order actions, all confirmed. | traces/ledger.jsonl |
| 52 approval records exist and all are consumed. | traces/approvals.jsonl |
| The runtime trace holds 728 events (not 828; see traces/manifest.json limitation). | traces/runtime_trace.jsonl; traces/manifest.json |
| No runtime cost rows exist; recorded model cost is $0.00. | traces/runtime_costs.jsonl |
| EV-02 (delivery-harness v1 -> v2) is applied exactly once. | traces/price_events.json; memory/records.jsonl |
| 39 claims are active; 486 claim decisions, all 'supported'. | traces/claims.jsonl; traces/claim_decisions.jsonl |

## Known gaps

- runtime_costs is empty for this run: no billed model call is recorded on the sales-week path, so the recorded model cost is $0.00 (0 rows, sum 0).
- ledger.request_json does not carry virtual_now or sent_at, so per-day send counts could not be derived; all 50 sends were counted under 'unknown'.
- The sales_week report payload's internal expected metrics (qualified_calls 6, replies 10) do not match the actual observed metrics (14, 43); the report's own match flags are false for those two.
- The static opt-out check in the export script ('ppl-05a never messaged') is false only because the opt-out was recorded on 2027-01-12, after the send to ppl-05a on 2027-01-11; no message was sent to the opted-out person after the opt-out was recorded.
- runtime_trace holds 728 rows for this run; the previously reported 828 runtime trace events is not supported by the source database.
- Checkpoints (workflows.sqlite3.checkpoints, orchestration-checkpoints.sqlite3.checkpoints and .writes) exist in the source state dir but are not part of the traces/ and memory/ export set.

## Note to the owner

The run is a local synthetic execution with fake mail and Factory boundaries, a deterministic clock and synthetic market data. No Sim Hours access, no real person, no real message and no real money is involved.

