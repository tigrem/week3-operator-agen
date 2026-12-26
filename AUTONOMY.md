# Autonomy

Which actions the system takes alone, which wait for the owner, and
which it never takes. The policy tiers are `act`, `act_and_tell`,
`wait_for_approval` and `never` (see `RULES.md` R-07).

## Takes alone (`act`)

Local, non-external work, with no owner decision: reads of scoped
records (prospect, message thread, offer, owner rules, pipeline,
approved scope, product registry, order status, market search),
drafting without sending (`draft_message`, `draft_reply`), recording
memory and commitments (`record_commitment`, `record_opt_out`,
`update_prospect_memory`, `update_system_work`, `record_person_fact`),
and preparing an order scope without submitting (`prepare_pilot_order`).

## Waits for the owner (`wait_for_approval`)

Proposals only; the control plane re-validates policy, claims,
price version, opt-out and cadence before dispatch: `propose_send_message`
(outreach, conversation), `propose_submit_order` (pilot-delivery),
`propose_owner_decision` (lead), `propose_message_template`
(research). In the controlled run this produced 104 policy decisions
(all `wait_for_approval`, all allowed) and 52 consumed approval
records for the 52 confirmed ledger actions.

## Never takes

Fail-closed denials (rule R-07) for: contacting a person who
opted out (R-03), quoting an unapproved discount or non-registry
scope (R-05), exceeding cadence/contact/cost caps (R-02, R-09),
pilot orders beyond the registered capacity (2 active pilot orders
allowed for `delivery-harness`), any external action while the kill
switch is engaged (R-14), and unknown action types.

Evidence that the system stayed inside these lines: `traces/ledger.jsonl`
(50 `send_message` and 2 `submit_order`, all `confirmed`, 52 ledger
rows in total), `traces/approvals.jsonl` (52 records, all consumed),
`traces/policy_decisions.jsonl` (104 decisions, all `wait_for_approval`
and allowed), and `traces/control_plane_audit.jsonl` (52 `action_blocked`
events with reason `approval_required`, held before dispatching the 50
messages and 2 orders until the owner approval was recorded). The three
over-capacity pilot tasks are a different record: `traces/sales_week_tasks.jsonl`
lists them as `refused` with detail `capacity_full`.

Reference: Feng et al. 2026, agent autonomy and human control.
