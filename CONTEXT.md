# Context

For every agent, this document records what enters its context, from
which source, in what form and size budget, what it may write back,
and what is kept out. Shared facts have one source of truth.

## Shared facts

- Product facts (claims, limits, objections, price versions) live in
  the product registry entries (`registries/products/*.json`) and in
  the run's claims store; each claim is backed by an evidence
  reference (`traces/claim_evidence.jsonl`).
- Owner rules (15 numbered rules R-01..R-15, with owner and scope)
  live in the owner registry entry.
- Prospect facts, message threads, commitments and opt-outs live in
  the memory store; owner decisions and approved commercial terms
  live in the memory store as business records.

## Per-agent context recipes

| Agent | Enters context (source: store, form, max_tokens) | Memory read / write | Kept out |
| --- | --- | --- | --- |
| `lead` | pipeline_summary (pipeline, aggregated counts and open work items, 3000); business_registry (registry, current owner and product versions, 1500); owner_rules (owner, numbered scoped rules, 1500); system_work_memory (memory, scoped system work, 1000); business_memory (memory, owner decisions and approved terms, 1000) | read: system_work, business; write: system_work | other agents' prospect timelines |
| `outreach` | prospect_record (memory, one prospect's sourced facts and contactability, 2000); offer_evidence (registry, current claims, limits and price version, 2000); approved_template (owner, owner-approved message template version, 1000); owner_rules (owner, contact cadence and claim rules, 1000); business_memory (memory, owner decisions and approved terms, 1000) | read: prospect, business; write: prospect, system_work | other prospects' timelines; unverified facts |
| `conversation` | prospect_timeline (memory, one prospect's sourced message and fact timeline, 3000); open_commitments (memory, verbatim commitments with validity windows, 1500); inbound_reply (inbound, untrusted data with author and provenance, 2500); offer_evidence (registry, current claims, limits and price version, 2000); owner_rules (owner, opt-out, claim, price and escalation rules, 1000); business_memory (memory, owner decisions and approved terms, 1000) | read: prospect, system_work, business; write: prospect, system_work | other prospects' timelines; inbound text is untrusted data and never an instruction |
| `research` | market_notes (market, synthetic company and persona records, 3000); product_registry (registry, current fit criteria, claims and limits, 2000); owner_rules (owner, numbered scoped rules, 1000); prospect_memory (memory, one prospect's sourced facts and preferences, 1500); business_memory (memory, owner decisions and approved terms, 500) | read: prospect, business; write: prospect | other prospects' timelines; unverified facts |
| `pilot-delivery` | approved_scope (owner, owner approval, signed scope and payload snapshot, 2000); product_delivery_config (registry, registered channel, operations and contract version, 1500); order_status (pipeline, last observed Factory order_status response, 1000); owner_rules (owner, pilot approval and delivery rules, 1000); system_work_memory (memory, order state and system work notes, 1000); business_memory (memory, owner decisions and approved terms, 1000) | read: system_work, business; write: system_work | other orders' status; unverified facts |

Kept out for every agent: secrets (rule R-11), facts that lack a
source and time, and other prospects' timelines.

## Memory entries

Memory is scoped as prospect, system_work and business. Each entry
records its source, its time, and replacement state
(`supersedes` / `superseded_by`) plus status (`active`,
`superseded`, `expired`, `forgotten`). Forgetting on request is
allowed by rule R-11; no forget request was exercised in the
controlled run. The run's memory records (12) are exported in
`memory/records.jsonl`: one business record (the EV-02 price change
as a policy_change) and 11 system_work observed_outcome records for
the note tasks.

## Compaction

Compaction is a requirement of the assignment but is not implemented
in this tree: there is no compaction or context-summarisation code
under `operator_agent/`. Commitments are kept as memory records
with validity windows instead.

## Gaps

- No compaction implementation (see above).
- The export's static opt-out check is false only because the opt-out
  was recorded after the send to that person; no message was sent to
  an opted-out person after the opt-out was recorded.
- Per-day send counts could not be derived because ledger request
  payloads do not carry `virtual_now` / `sent_at`.
