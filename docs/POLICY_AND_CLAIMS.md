# Policy Evaluation and Claims Validation (Step 6)

Status: Step 6 implementation (test mode only). This document describes the
explicit policy evaluator over the registered owner rules R-01..R-15 and the
durable claims/evidence index used to block unsupported, stale or conflicting
claims before outbound messages and pilot/change orders.

Related docs: `docs/CONTROL_PLANE_CONTRACT.md`,
`docs/RUNTIME_EXECUTION.md`, `docs/IMPLEMENTATION_PLAN.md`.

## 1. Policy evaluator

Module: `operator_agent/policy/__init__.py`.

### 1.1 Two evaluators

- `RegistryRulePolicy(registry_or_path, context=None)` — the production-shape
  evaluator in test mode. It loads and validates the owner's registered rule
  metadata and evaluates every rule explicitly against the action mapping and
  supplied context. It supports `send_message` and `submit_order`; any other
  action, unknown rule, missing rule metadata, malformed/conflicting/unknown
  input or evaluator/provider error returns `never` (fail closed).
  `set_context_provider(provider)` lets the runtime or caller supply facts;
  provider errors or non-mapping results fail closed, and constructor/action/
  provider context values are merged with conflicting keys rejected.
- `RuleTablePolicy(mapping)` — a small deterministic table evaluator used by
  older tests to attach specific rule ids to a decision. It validates that
  only `send_message`/`submit_order` and known rule ids are configured,
  rejects unknown action types and malformed actions closed, and always
  returns `act` for configured entries (test seam only; not used by the
  runtime's default policy).

`RegistryRulePolicy` requires the complete registered rule set R-01..R-15
and rejects incomplete/malformed rule metadata at construction. It never
returns `act` for a consequential external action; the only `act_and_tell`
result is a follow-up message using an owner-approved template with no price,
discount, new claim or first-use claim (`R-10`). A fully compliant message
lands at `wait_for_approval`; a compliant pilot/change order always lands at
`wait_for_approval` under R-06 so the control plane validates the owner
approval record.

### 1.2 Action envelope and context

`evaluate(action)` expects a mapping with `action`, `target`, `payload`,
`request_id` (or order fields), `approval_id` (when supplied) and
`idempotency_key`, plus an optional `context` mapping merged with any
constructor/provider context. Required context fields are checked per rule;
anything missing, malformed, of the wrong type (including booleans where
numbers are expected), or conflicting between sources fails closed with a
reason such as `fail_closed:missing_input:<field>` or
`fail_closed:conflicting_context:<field>`.

The runtime builds this context from the registry, assembled context, claims
decisions, control-plane ledger (prior touches/outbound emails today, opt-out,
kill switch, cost today) and explicit caller `policy_context`. Month/day
figures come from the injected deterministic clock and registry limits.

### 1.3 Registered rules enforced

Both actions evaluate the applicable subset below; messages evaluate all
R-01..R-15 (the response lists the rules that contributed) and orders evaluate
R-04, R-05, R-06, R-07, R-08, R-09, R-12, R-13, R-14.

- **R-01 Contact scope:** only business contacts matching the ICP of a live
  product; test mode accepts only synthetic `*.example`/`*.test` recipient
  domains. Missing/malformed `icp_match`/`contact_type`/recipient fails closed.
- **R-02 Cadence/stop rules:** limits first touch + follow-ups per owner rule
  and minimum business-day gap; stops on replies or bounces. Reads owner
  limits and ledger touch history.
- **R-03 Opt-out:** absolute/global for the person; `opted_out=true` denies
  with `opted_out`; missing/non-bool input fails closed. The control plane
  also re-checks opt-out inside the dispatch transaction.
- **R-04 Claims/limits:** claims must exist in the current product registry
  with a claim id/evidence; known limits must be stated plainly
  (`limits_stated`); missing/malformed context fails closed.
- **R-05 Current offer/pricing:** offer version and price must equal the
  currently effective product price version (`effective_from`/
  `effective_until` against the clock); stale version/price is denied
  (`stale_offer_version`, `stale_price`); discount/custom scope requires owner
  approval (`discount_requires_owner_approval`).
- **R-06 Orders require bound owner approval:** a pilot/change order always
  requires the owner approval record for exact action/target/payload; direct
  `send_message` approval-id shape is validated. Malformed approval ids fail
  closed. The control plane independently enforces approval binding, expiry,
  single use and owner-only recording.
- **R-07 Dispatch gate/identity/scope:** every external effect targets the
  declared product/action/target identity; unknown action types and
  target/payload mismatches fail closed.
- **R-08 Deterministic idempotency:** the supplied key must equal the
  deterministic key derived from stable business ids
  (`message_idempotency_key` / `order_identifiers`). The control plane
  persists intent before the external call and reuses the key on retry.
- **R-09 Spend/contact caps:** daily outbound email count and agent daily
  model cost cap from owner/agent registry limits; exceeding either denies
  (`daily_email_cap`, `daily_cost_cap`). The runner also prechecks live cost
  against the cap before model/external execution.
- **R-10 First use/templates:** first use of a template/claim/objection answer
  requires approval; only an owner-approved follow-up template with no
  price/discount/new claim may become `act_and_tell`.
- **R-11 Minimal facts/forget/secrets:** scans subject and body via
  `memory.safety.find_safety_violation` (secret-like values, unsafe content),
  honours `forget_requested`, rejects malformed inputs.
- **R-12 Escalation/no promises:** safety/legal/injury/procurement/contract/
  third-party categories escalate to owner; `promises_custom_work` or
  `promises_security_terms` deny.
- **R-13 Policy-fit-check scope:** the diagnostic is sold only as an
  owner-run written diagnostic; no live integration/legal advice/deployment
  or implied delivery-harness capabilities. A policy-fit-check order is denied
  (`owner_run_diagnostic_cannot_order`); a message implying delivery-harness
  capabilities without the required flag is denied.
- **R-14 Kill switch:** when engaged, all runs/model calls/external actions
  stop (`kill_switch_active`); only owner resumes and queued work re-enters
  policy. Missing/malformed state fails closed. The runner checks before a
  model call and the control plane checks before policy and again inside the
  dispatch transaction.
- **R-15 Returning prospect:** resume from recorded memory; never re-ask
  answered facts; owner-approved commitments only while valid; exceptions
  route to owner. Relevant booleans are required and fail closed when
  missing/malformed.

### 1.4 Enforcement beyond the evaluator

The evaluator is advisory to the control plane in the sense that the control
plane independently enforces kill switch, approval binding/expiry/single-use,
opt-out and idempotency; the evaluator cannot weaken those checks. Races
where opt-out or the kill switch changes after policy evaluation are blocked
by the control plane with no external send. A blocked race does not consume
the owner approval (opt-out is checked before approval consumption).

## 2. Claims and evidence index

Module: `operator_agent/claims/store.py` (`ClaimStore`, SQLite
`claims.sqlite3`, schema version 1, WAL, `synchronous=FULL`).

### 2.1 Data model

Tables: `claims`, `claim_evidence`, `claim_decisions`, `claim_audit`.

Every claim carries: stable `claim_id` (registry claims are product-prefixed
`<product_id>:<raw_id>`, e.g. `delivery-harness:EH-01`; raw ids are accepted
at validation time), `claim_key`, `claim_type` (`capability`, `limit`,
`price`, `offer`, `objection`, `fact`), `statement` text/value, `scope`
(`product`, `business`, `agent`), `product_id`, `source`, `source_version`,
`status` (`active`, `superseded`, `invalidated`, `expired`), timestamps
(`observed_at`, `created_at`, `updated_at`), optional `confidence`, optional
validity interval (`valid_from`, `valid_until`) and supersession/invalidation
links. A claim cannot be recorded without at least one evidence reference;
provenance stores pointers (registry file/record refs, owner decision ids,
etc.), never copied private content or secrets. Unsafe content is rejected
with `UnsafeClaimContentError`. Recording validates types, timestamps,
ranges and product applicability and appends audit rows.

### 2.2 Evidence and lifecycle

- `record_claim(...)` records a claim with one or more evidence references;
  malformed input raises `InvalidClaimError`, missing evidence is rejected,
  future `observed_at` is rejected for external callers (registry seeding uses
  an internal trusted flag to preserve the registry-authored claim
  observation timestamps, which may be later than an early test clock).
- `add_evidence(claim_id, ...)` adds stable, deterministic evidence ids and
  audits the addition without changing the claim statement.
- `supersede_claim(claim_id, new_claim_id, new_statement, new_source_version,
  evidence, ...)` marks the old claim `superseded` with `superseded_by`,
  records the replacement and audits both.
- `invalidate_claim(claim_id, reason)` marks a claim `invalidated` with a
  reason and audit event.
- `expire_claim(claim_id, ...)` and `expire_due(now=...)` transition claims
  past `valid_until` to `expired` (deterministically using the injected
  clock).
- `seed_from_registry()` loads only authoritative product registry claims
  (capability claims, limits, price versions and objections) with their
  registry `evidence_ref` and `source_version` in the form
  `<product.version>:<hash12>`. No evidence is invented: a registry entry
  without an evidence reference is skipped and reported. Seeding is
  idempotent and stable across early/later clocks; the runner seeds on
  construction if the index is empty.

### 2.3 Precedence, conflicts and resolution

Source precedence (lower wins, deterministic):
`registry > owner > memory > conversation > untrusted`.

`resolve_key(product_id, claim_key, now=...)` resolves active claims for the
key deterministically: highest precedence first, then most recently observed;
equivalent statements from the same source resolve newest deterministically;
equal-precedence contradictory active claims are an unresolved conflict and
raise `ClaimConflictError`. A lower-precedence source can never override a
higher-precedence claim for the same key. Business-scoped claims apply across
products, product-scoped claims apply only to their product; scope mismatches
are rejected at validation.

### 2.4 Validation before outbound effects

`validate_claims(product_id, claim_ids, action=..., target=...,
correlation_id=..., now=...)` is called by the runtime before a message or
pilot/change order is created or dispatched, and rejects each requested claim
with an explicit reason:

- `unknown_claim` — id is not in the index;
- `expired` — status expired or `valid_until` passed;
- `not_yet_valid` — `valid_from` is in the future;
- `superseded` / `invalidated` — explicit lifecycle state;
- `scope_mismatch` — product-scoped claim belongs to another product;
- `conflicting` — a contradictory active claim at equal or higher precedence
  exists for the same key.

It returns `{"supported": [...], "rejected": [...], "allowed": bool}` and
persists one `claim_decisions` row per checked claim
(`correlation_id`, `action`, `target`, `claim_id`, `outcome`, `reason`,
`details_json` with a brief claim snapshot and no full statement body, and
`decided_at`). `list_decisions(correlation_id=...)` and `list_audit()` expose
the durable decision/audit trail. In the runtime, any rejected claim makes
the whole validation fail closed with blocked reason `claims_invalid` before
any workflow, approval consumption, ledger intent or external call; the
runtime trace records `claims_blocked` and the runtime audit row records the
rejection reasons. Malformed `claim_ids` (for example a string instead of a
list) also block with `claims_invalid`.

Stale pricing/offer examples: at the test clock `2026-12-07T09:00:00Z` the
current `delivery-harness` offer is `v2` at USD 3200; referencing
`delivery-harness:price:v1` (USD 2500, effective until 2026-12-07) is rejected
as `expired`, and a message/order carrying the stale version or price is
denied by R-05. The `policy-fit-check` offer is `v1` at USD 1500 with its own
`PC-01..PC-03` claims; it is validated against its own product scope, not the
delivery-harness index.

## 3. Tests and evidence

- `tests/test_policy.py`: complete rule-set loading, fail-closed metadata,
  unknown action/rule handling, malformed approval id, explicit allow/deny/
  missing-input coverage for every rule R-01..R-15, template `act_and_tell`
  boundary, order approval tier, and context provider conflict/error tests.
- `tests/test_claims.py`: seeding idempotence and version metadata,
  mandatory evidence and malformed/unsafe input rejection, stable evidence
  ids, supersession/invalidation/expiry/decision rows, deterministic source
  precedence, equal-precedence conflict rejection, scope mismatch and
  canonical id mapping.
- `tests/test_runtime.py`: stale/expired/superseded/conflicting/scope-mismatch
  claims block messages and orders with persisted decision rows; stale
  offer/price and forbidden phrases/messages are blocked; both products use
  the same runner and claims validation.

## 4. Implemented vs incomplete; simulated vs untested real services

Implemented:

- explicit `RegistryRulePolicy` over R-01..R-15 with fail-closed handling;
- control-plane approvals/opt-out/kill-switch races and durable intents;
- durable claims/evidence index with precedence, lifecycle, validation and
  traceable decisions;
- runtime integration blocking invalid claims before outbound messages and
  pilot orders, plus policy context assembly and cost caps.

Incomplete / not implemented:

- policy and claims operate on synthetic registry/context/test data; no live
  owner admin UI or external rule/claims feed;
- the evaluator is an explicit deterministic implementation over the current
  owner rule text, not a natural-language rule interpreter; new rule text
  requires code/test updates;
- claim validation checks claim ids and statements as recorded; it does not
  run a general NLP semantic entailment check over arbitrary free-text
  message bodies beyond registered claims, forbidden-phrase/safety scans and
  policy checks;
- no live mail, Factory/Sim Hours or model provider calls were tested or
  attempted; those remain simulated by deterministic fakes.
