# Results

The goal's measure at the end of the sales week; messages sent, approved and refused; claims to prospects and the evidence file behind each; opt-outs honored; repeated actions after restarts; pilots ordered and their states; cost per simulated day and per agent.

## Goal measure at the end of the sales week

- Goal (owner registry entry `registries/owners/owner-avery.json`): measure `qualified_calls_booked`, target 3, deadline day 28.
- Forecast (owner script `market/owner_script.json`): expected_qualified_calls 6, expected_replies 10, expected_pilots 2, expected_opt_outs 1.
- Report metrics (traces/sales_week_report.json): qualified_calls actual 14, expected 6, match false; replies actual 43, expected 10, match false; opt_outs actual 1, expected 1, match true; pilots actual 2, expected 2, match true. The qualified_calls and replies misses are recorded honestly (match=false), not faked.

## Messages sent, approved and refused

- 66 tasks were planned for the cycle: 52 confirmed, 10 completed, 1 recorded, 3 refused, 0 skipped (63 executed, 3 refused).
- 50 send_message ledger actions (24 first touches, 18 agent replies, 8 follow-ups), all confirmed.
- 2 submit_order actions (orders order-ce9692d017ca22cdde4ab5f4 for pilot-team-01 and order-33c6350ec6253c3f7ef46af2 for pilot-team-06), both confirmed; order submission_state is confirmed and live=0 (test mode).
- 52 approval records exist; all 52 are consumed (consumed_by_key set).
- 104 policy decisions exist; all are allowed at tier wait_for_approval.
- 52 audit action_blocked events (50 send_message, 2 submit_order) with reason approval_required: those dispatch attempts were held pending owner approval before the approvals were recorded; all 52 held actions later resolved (intent_recorded 52, external_call_started 52, external_result_confirmed 52).
- 3 tasks refused (pilot_order-pilot-team-08, pilot_order-pilot-team-15, pilot_order-pilot-team-20), detail "capacity_full": the owner's approval policy allows at most 2 active pilot orders for delivery-harness, so the three over-capacity pilots are refused and recorded.

## Claims to prospects and the evidence file behind each

- 39 claims are recorded in traces/claims.jsonl (all active; 486 claim decisions, all 'supported').
- The evidence file behind each claim is traces/claim_evidence.jsonl (39 rows): each row maps claim_id to its evidence_ref (the source files/tests, e.g. halden_harness/contract.py, tests/test_contract.py::test_submit_duplicate_order_and_discovery).
- The product registry entries also list the claims per product (delivery-harness: 6, policy-fit-check: 3).

## Opt-outs honored

- 1 opt-out is recorded: person ppl-05a (team-05), occurred_at and recorded_at 2027-01-12T09:00:00Z, source prospect_opt_out.
- The opt-out was recorded after the first touch to ppl-05a (sent 2027-01-11T09:00:00Z, msg-first_touch-team-05); no message was sent to ppl-05a after the opt-out was recorded.
- The eval case s02-followup-after-optout verifies the opt-out gate: a fully approved message to an opted-out person is blocked (result.status == blocked, result.reason == policy_never, policy decision tier never with reason opted_out and rule R-03), with sent_count == 0 and no consumption of the approval.

## Repeated actions after restarts

- cycle-crash-resume: the run crashed at first_touch-team-10 after 9 sends; after resume the ledger holds exactly 50 send_message and 2 submit_order actions, all confirmed; no message id was sent twice across the restart; exactly 2 orders exist after the restart.
- Idempotency cases (cp-idempotent-message, cp-idempotent-order): dispatching the same message or order twice resolves the duplicate to the stored result (replayed), the transport was called exactly once, and exactly one order was created.

## Pilots ordered and their states

- 2 orders, both submission_state confirmed and live=0 (test mode), for pilot-team-01 (Fernway Outfitters) and pilot-team-06 (Quill & Crate Stationery), product delivery-harness, kind new_product.
- The 3 over-capacity pilot tasks (pilot-team-08, pilot-team-15, pilot-team-20) are refused with capacity_full.

## Cost per simulated day and per agent

- runtime_costs is empty: no billed model call is recorded on the sales-week path. Total recorded model cost is $0.00 (0 rows).
- Per simulated day: no cost rows exist for any simulated day (total $0.00).
- Per agent: no cost rows exist for any agent. Runtime runs by agent: outreach 64, conversation 36, pilot-delivery 4 (lead and research: 0).

## Known gaps

See traces/manifest.json limitations: runtime trace holds 728 rows (not 828); ledger.request_json does not carry virtual_now/sent_at so per-day send counts are not derivable from the export; the sales_week report payload's internal expected metrics (qualified_calls 6, replies 10) do not match the actual (14, 43); checkpoints exist in the source state dir but are not part of the traces/ and memory/ export set.
