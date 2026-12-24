# Memory and Context — Step 4 scoped memory and deterministic assembly

Status: Step 4 implementation. Test mode only; no live mail, Factory, model,
Sim Hours or sales-week calls. This document describes implemented behavior,
not an end-to-end agent capability claim.

Baseline: Step 3 commit `c90d21ae61d066c1edbee579a16c70f63c83c7b9`.

Related contracts: `docs/CONTROL_PLANE_CONTRACT.md` (INV-MEM-1/2,
INV-CTX-1/2, UNTRUSTED-1), `docs/IMPLEMENTATION_PLAN.md`.

## 1. Memory categories and record schema

The memory store lives at `<state_dir>/memory.sqlite3` (SQLite, WAL,
`synchronous=FULL`, `BEGIN IMMEDIATE` transactions, schema version 1). A
fresh connection is opened per operation, so records survive closing and
reopening the store.

Categories:

- `prospect`: sourced facts, preferences, objections, contact permissions
  and interaction history. Requires `product_id` and `prospect_id`.
- `system_work`: incidents, investigations, technical evidence, actions
  taken, observed outcomes. Requires `product_id`.
- `business`: owner decisions, approved commercial terms, pricing decisions,
  policy changes. Authored by the owner (`agent_id` may be the owner id).

Explicit operations: `record`, `retrieve`, `supersede`, `expire`,
`expire_due`, `retention_due`, `forget`, `query`, `get`, `audit_records`,
plus `scope_exclusion_summary` (aggregate counts only) and
`record_context_assembly` (metadata-only assembly audit rows).

Every record carries: stable `record_id`, `category`, scope fields
(`owner_id`, `product_id`, `prospect_id`, `agent_id`, `visibility`),
`kind`, `content` (structured JSON), `source_type`, `source_ref`,
`observed_at`, `recorded_at`, `confidence` and `evidence_status`,
validity (`valid_from`/`valid_until`) when applicable,
supersession (`supersedes`/`superseded_by`), forgetting/retention metadata
(`status`, `retention_class`, `retain_until`), `fact_key` when a fact key is
used for conflict detection, `derived_from`, correlation id and audit id.
Invalid metadata is rejected fail-closed.

Source types include untrusted sources (`inbound_email`, `inbound_reply`,
`tool_output`, `import`, `web_content`); untrusted source content is stored
as data, never treated as instructions.

## 2. Scope isolation

- Requests are resolved against the registry: owner must exist, product must
  belong to owner, agent must be active.
- Prospect-scoped queries require the exact `prospect_id`; another
  prospect's records are never returned, counted in
  `scope_exclusion_summary` only as aggregate counts.
- Agent visibility is `team` (visible to the agent that recorded it and the
  team scope) or `agent` (only that agent); cross-agent retrieval raises
  scope errors.
- Cross-product and cross-owner lookups are denied (scope errors), and
  `get()` on a record outside the request scope raises a scope error.
- Recipe memory categories must be a subset of the agent's `memory.read`;
  a record whose category the requesting agent cannot read is excluded.

## 3. Supersession, expiry and forgetting

- `supersede(old_id, replacement, ...)` marks the old record `superseded`
  (history preserved; superseded records are excluded from current
  queries but still retrievable with `include_history=True`).
- Conflicting facts with the same `fact_key` are never silently merged:
  both stay active (provenance and evidence kept), and the context
  assembler resolves shared `fact_key` conflicts by source-of-truth
  precedence, then evidence status, confidence and recency.
- `expire(id, reason=...)` sets status `expired`; `expire_due()` applies
  records whose `valid_until` has passed. Expired records are excluded from
  normal retrieval.
- `forget(id, reason=..., actor_id=...)` is **logical suppression plus
  content scrub**: the record status becomes `forgotten`, content is
  replaced with `{"forgotten": true}`, superseding/derived records cascade,
  and ordinary retrieval excludes it. It never claims physical erasure:
  historical audit rows and database rows may retain prior metadata; the
  result reports `logical_suppression: true`,
  `content_scrubbed: true`, `physical_erasure_verified: false`.

## 4. Context recipes

Agent registry entries carry `context.recipe`; one recipe per agent is
enforced by the loader. Recipes live in `registries/recipes/*.json` and are
validated by `registries/schemas/context_recipe.schema.json`. The loader
cross-checks: recipe references a known, active agent; recipe `agent_id`
matches; precedence is the canonical order
`[registry, prospect_memory, owner_rules, business_memory, system_work,
untrusted_inputs]`; recipe sources match the agent's context sources
(name/store/form/max_tokens); recipe memory categories are a subset of the
agent's read scope and are covered by the memory sources; scope filter
values are exact; `excluded_fields` include `secrets`, `raw_traces`,
`model_hidden_reasoning` (and `other_prospects` for specialists) plus the
agent's exclusions; redaction flags are enabled; source max_tokens fit the
agent context budget.

Recipe fields: `sources` (store registry/owner/memory/inbound/pipeline/
market with facts/kinds), `precedence`, `memory_categories`, `scope_filters`,
`required_fields`, `excluded_fields`, `max_records`, `content_budget`
(max_chars/max_bytes), `staleness` (max_age_days, reject_expired,
max_age_days_by_category), `redaction`, `conflict_handling`,
`missing_evidence`, `lineage`.

## 5. Assembler behavior

`ContextAssembler` (`operator_agent/context/`) takes a registry, an
optional `MemoryStore`, an optional control-plane store and an optional
clock. `assemble(agent_id, *, product_id, prospect_id=None, owner_id=None,
inputs=None, correlation_id=None)` validates the agent and product, the
recipe binding, scope filters and prospect scope rules (for example
`lead` cannot accept a prospect id), then builds scoped items:

1. registry and owner sources are built from declared facts with scope
   filtering (owner rules apply to business scope, product scope or the
   agent scope);
2. memory sources are queried through scope-filtered `MemoryStore.query`;
3. input-backed sources (inbound/pipeline/market) are supplied as
   `source_inputs` and wrapped as untrusted data with
   `trust: "untrusted_data"` and `instruction_policy: "data_only_never_instructions"`;
4. records are redacted (excluded fields and secret-like values become the
   recipe placeholder), staleness/expiry rules are applied, required
   fields are enforced, forgotten/foreign/agent-private records are
   excluded;
5. conflicts on `fact_key` are resolved by precedence, evidence, confidence
   and recency; the loser is excluded with a structured reason and recorded
   in `manifest.conflicts`;
6. deterministic ordering: authority rank, source order, item order;
7. `max_records` and the char/byte budget are enforced on the assembled
   item list (both checked; non-ASCII content makes byte count exceed
   character count, and both budgets are enforced); items that do not fit
   are excluded with a reason, deterministically.

Fail-closed errors: `UnknownAgentError`, `InvalidRequestError`,
`InvalidRecipeError`, `UnsafeScopeError`, `MissingEvidenceError`.

An authoritative control-plane opt-out for the requesting prospect injects
an opt-out item at `prospect_memory` precedence and excludes memory
contact-permission/contactability records with reason
`overridden_by_authoritative_opt_out`. The control plane remains the
final authority for dispatch: context assembly never performs, authorizes
or bypasses dispatch policy, approvals, opt-out suppression or the kill
switch. A remembered contact preference cannot override a newer
authoritative opt-out.

## 6. Provenance, audit and determinism

- Each included item carries `content_hash`; the manifest records recipe/
  agent/product/owner versions and hashes, registry hash, source summaries
  (status, counts, versions, hashes, record ids), provenance entries
  (item id, source, authority, source ref, content hash, record id when
  memory-sourced), `source_record_ids`, exclusions (reason, source,
  item/record id, field path or aggregate counts only — never values),
  conflicts, missing sources, authoritative state, size and budget
  declarations.
- Assembled context is recorded in the memory store as a metadata-only
  `context_assembled` audit event (recipe/version/hash, source record ids,
  exclusion reasons, content hash and sizes). Excluded content values never
  appear in items, manifest, exclusions, traces, logs or audit rows.
- Repeated assembly with the same database state, recipe and inputs is
  byte-identical (`AssembledContext.to_dict()` equality and content hash).
- Known limitation: no tokenizer. Budgets are enforced on deterministic
  character and UTF-8 byte counts of the serialized item list; token counts
  are declared (`size_budget_tokens_declared`) but not computed.

## 7. Integration with the shared executor

`SharedExecutor` accepts an optional `context_assembler`. When wired,
`execute(product_id, capability, inputs)` requires `inputs["agent_id"]`,
passes `inputs.get("source_inputs")` to the assembler as untrusted
inputs and the product/prospect context. Context assembly failures reject
the execution (`status="rejected"`, reason from the context error).
On success the plan includes the scoped `context` items and
`context_manifest`, and the trace records the recipe id/version/hash,
source record ids, exclusions, content hash and sizes. Planning remains
separate from consequential execution: no dispatch, policy bypass or
external effect is introduced by memory or context.

## 8. Known limitations

- No real model/tokenizer; budgets are char/byte only.
- Forgetting is logical suppression plus scrub; historical database rows
  and audit history are not physically deleted.
- Context assembly does not perform approvals, opt-outs, kill switch
  enforcement or dispatch; those remain the control plane's job.
- Agent-private memory is visible only to the recording agent, and only to
  recipes whose memory source declares `team_and_self` visibility is
  available (the default scope filter value is `team_and_self`).

## 9. Tests

- `tests/test_memory.py`: persistence across reopen, scope isolation
  (cross product/owner/prospect, agent visibility), category read/write
  permissions, supersession, conflicting facts, derived provenance,
  forget/expire/retention, content safety (secrets/traces rejected or
  redacted), logical vs physical forget semantics.
- `tests/test_context_assembly.py`: precedence and conflict resolution,
  staleness exclusion, redaction of contact fields and excluded fields in
  output and audit, deterministic char/byte budget enforcement with
  non-ASCII content, provenance and exclusion metadata without values,
  unknown agent/recipe/scope fail-closed, untrusted input labeling,
  input-missing fail-closed, opt-out override, memory cannot authorize
  external action, prompt injection cannot bypass control plane.
- Existing suites (registry, executor, control-plane safety, step 3
  runtime) remain green.
