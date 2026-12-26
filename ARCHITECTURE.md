# Architecture

This document describes the operator agent system as built. The system
is registry-driven: agents, the owner, products and rules are data
(entries in `registries/`), and a small set of executor components
(control plane, runtime, policy gate, claims store, memory store,
context assembler, workflow/checkpoint store, sales-week scheduler)
turn those records into work.

## The agents

Five agent records exist: one lead and four specialists. Every
specialist inherits from the lead (base `lead`) and changes only what
differs.

| Agent | Role | Tools (name: tier) | Triggers |
| --- | --- | --- | --- |
| `lead` | Plans toward the owner goal, delegates, reports | read_pipeline (act), read_offer (act), read_owner_rules (act), delegate_task (act), propose_owner_decision (wait_for_approval) | owner_decision_recorded (event), heartbeat_every_15_min (schedule) |
| `outreach` | First touches and follow-ups for one prospect | read_prospect (act), read_offer (act), read_owner_rules (act), draft_message (act), propose_send_message (wait_for_approval), update_prospect_memory (act) | prospect_qualified (event), followup_due (schedule) |
| `conversation` | Answers one prospect truthfully | read_prospect (act), read_message_thread (act), read_offer (act), read_owner_rules (act), draft_reply (act), propose_send_message (wait_for_approval), record_commitment (act), record_opt_out (act), update_prospect_memory (act) | inbound_reply_received (event), owner_decision_recorded (event) |
| `research` | Finds fit signals in the market | search_market (act), read_product_registry (act), read_owner_rules (act), record_person_fact (act), propose_message_template (wait_for_approval) | new_prospect_added (event), daily_research_scan (schedule) |
| `pilot-delivery` | Hands owner-approved pilot orders to the product channel | read_approved_scope (act), read_product_registry (act), read_order_status (act), prepare_pilot_order (act), propose_submit_order (wait_for_approval), update_system_work (act) | pilot_approved (event), order_status_changed (event) |

## How work moves between agents

Events (inbound reply, prospect qualified, follow-up due, pilot
approved, order status changed, new prospect added, owner decision
recorded) and schedules (heartbeat, daily research scan, follow-up due)
start work. A specialist sees one prospect's scoped record and the
current registry-backed offer, claims and rules; the lead sees the
aggregated pipeline summary. Each external side effect passes through
the dispatch policy gate (rule R-07) and is persisted as a ledger
intent with a deterministic idempotency key (rule R-08) before the
external call, so retries and restarts resolve to the stored result.

## One agent or several

Several agents were chosen over one because the work splits by
expertise: research finds fit, outreach writes first touches, the
conversation specialist answers, and the pilot-delivery specialist
hands orders to the product's delivery channel. Each specialist's
context recipe is scoped (one prospect, one product's evidence, the
owner rules), while shared facts (prices, claims, rules) have one
source of truth in the registries and memory store. The trade-off is
more coordination cost, which the triggers and per-agent context
budgets record.

## Persistence and resume

Each run writes SQLite state into its state directory:
`control_plane.sqlite3`, `runtime.sqlite3`, `claims.sqlite3`,
`memory.sqlite3`, `workflows.sqlite3`, `sales_week.sqlite3`,
`orchestration-checkpoints.sqlite3` and the worker's
`inbound_events.sqlite3` (plus `operator_contract_store.db` when the
optional contract adapter is enabled). Runs resume from the last
checkpoint; the crash/resume evaluation (case `cycle-crash-resume`)
crashed at `first_touch-team-10` after 9 sends and resumed to exactly
50 sends with unique message ids and 2 orders, so no message or order
was repeated or lost.

## Policy tiers

Each tool carries a policy tier (see the agent table). The tiers are
`act`, `act_and_tell`, `wait_for_approval` and `never`. Tools with
`wait_for_approval` only propose; the control plane re-validates
policy, claims, price version, opt-out and cadence at dispatch.
Denials fail closed to `never` (rule R-07).

## Registries

A new product, owner rule or agent enters through registry entries
validated by the schema files in `registries/schemas/`, not through
code changes. A new product is a new file in `registries/products/`
with claims, price versions and evidence references; a changed rule
is a new versioned rule entry with `version` and `effective_date`;
a new agent is a new record inheriting from `lead` with its own
context recipe in `registries/recipes/`.
