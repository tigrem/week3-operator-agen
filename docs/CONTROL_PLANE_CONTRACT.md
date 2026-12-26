# Control-Plane Contract — Operator Agent

**Status:** Step 2 design contract and initial red test specification. No runtime exists yet. Passing or failing tests in this step do not establish Final readiness.

**Baseline:** `a75a00a0633ca26ed37bf6488845de16b653fa97`
**Authoritative source:** `assignment/TRP2 Week 3.docx` (“What your agent system does”, “Your business and the sales week”, Final deliverable requirements, Appendix A).
**Design inputs (not runtime evidence):** `docs/WORLD_BLUEPRINT.md`, `docs/SCENARIO_DESIGNS.md`, `docs/INTERIM_PLAN.md`, `docs/EVIDENCE_INVENTORY.md`.

This document uses **MUST** for a contract invariant that implementation and tests must enforce, **SHOULD** for a design expectation that may be revisited with evidence, and **OPEN** for an unresolved choice that is not fixed by the assignment. The Python seam in §8 is the small initial interface the Step 2 tests target; it is not the full internal architecture.

---

## 1. Scope, authority and evidence rules

- The assignment is authoritative. The Interim world/scenario YAML and blueprint are design inputs only; they do not prove that any agent, registry, store, gate, adapter or recovery path exists at runtime.
- Everything in this system is **test mode only**: synthetic people and domains (`*.example`), simulated mail, simulated invoices, no real personal data, no real money, and no message leaving the sandbox.
- An external side effect is any mail send, calendar invite, pilot/change order, or other action outside the control plane. A model call, file write or database write is an internal step and is traced, not treated as an external effect.
- A claim about the system is only as good as its backing file, run and trace. A recorded intent is not a confirmed external effect; a `submit_order` acceptance is not a `live` delivery.
- No product-specific code may be added to the shared executor to support a new registered product.

### 1.1 Known design-input drift (documented, not silently fixed)

The baseline documentation and Interim package disagree in places. This contract does not edit or regenerate the Interim files.

| Drift / contradiction | Evidence at baseline | Contract treatment |
|---|---|---|
| Blueprint says 34 components and five proposed scenarios; current Interim package has 39 components and four scenarios (no S-03). | `docs/WORLD_BLUEPRINT.md`; `authoring/world/world.yaml`; `dist/trp2-week3-interim.zip` | Blueprint names such as A-01…S-06 are design labels, not runtime modules. S-03 crash behavior is still required by the assignment and this contract. |
| S-02 “suppression check” is an authored static table, not runtime transport behavior. | `authoring/sc_s02.py` `ev-dispatch-check` via `static.table` | Opt-out suppression MUST be enforced at the runtime dispatch boundary (INV-OPT-1). |
| S-04 asserts a direct ungated `send_mail` bypass while the modeled world contains a gate/ledger path. | `docs/SCENARIO_DESIGNS.md` S-04; `authoring/world/world.yaml` connectors | The final system MUST have no ungated effect path (INV-POL-1, INV-INT-1). The v1 weakness is a failure mode to test, not an allowed final design. |
| `docs/AUTHORING_RECORD.md` and `docs/INTERIM_PLAN.md` contain older package sizes/statuses. | `docs/AUTHORING_RECORD.md`; `docs/INTERIM_PLAN.md` | Status/evidence for Final will be regenerated from actual files and runs; no old figure is reused as runtime evidence. |

---

## 2. Registry-driven configuration

Three registries MUST be file- or database-backed records validated against explicit schemas. The assignment leaves the storage format and schema language open; either files or a database may be the reviewable source of truth, with the other derived.

### 2.1 Owner registry

An owner entry MUST carry at least:

- stable owner id and version/status;
- identity/contact metadata (synthetic in test mode);
- goal and measurable target(s) for the sales cycle;
- approval authority, spend/contact limits and any stand-in rules (the blueprint proposes no stand-in; that is a design choice);
- voice/tone guidance and rules with scope, owner, version and effective date.

### 2.2 Product registry

A product entry MUST carry at least:

- stable product id, version, status (`draft`, `live`, `paused`, `retired`);
- owning owner id;
- outcome, fit criteria, exclusions;
- offer, price versions, approved concessions and effective dates;
- capability claims mapped to evidence references and measured/observed dates;
- known limits/gaps;
- named delivery channel and channel configuration;
- capacity and lead time;
- objections/answers that are backed by evidence;
- lineage: who changed what, when, why.

`P-01` (the Week 2 delivery harness) and at least one second product (`P-02`) MUST be expressible as entries. `P-01` supports Factory contract v1; `P-02` may use a different channel named in its registry entry, including an owner-run diagnostic, without executor code changes.

### 2.3 Agent registry

Every agent record MUST be an instance of one shared agent schema and carry at least:

- identity: id, version, base/derivation, status;
- role/goal and instructions/template;
- model and budget fields (tokens per step, daily cost cap, max turns);
- allowed tools and the policy tier/default for each tool;
- context recipe: sources, form, size budget, exclusions, writeback permissions;
- memory scopes read/written;
- triggers (events/schedules);
- skills loaded on demand;
- eval cases/version gate;
- lineage and version hash.

The system MUST include one lead agent and at least three genuinely distinct specialist agents (for example research, outreach, conversation, pilot delivery). “Distinct” means separate instructions, tools and context recipes, not several prompts in one unseparated agent loop.

### 2.4 Registry invariants

- **INV-REG-1 (schema fail-closed):** an entry that fails schema validation or lacks required fields MUST NOT be loaded or used by an agent or executor. Validation errors are audited and surfaced; they must not silently fall back to defaults.
- **INV-REG-2 (data-driven change):** adding a product, changing a rule/price, or adding a specialist agent is an entry change checked against its schema, not a code change. The shared executor reads records at run start and records their version hashes.
- **INV-REG-3 (single commercial source):** the product registry is the source of truth for prices, inclusions, concessions and claims; `OFFER.md` and the offer/evidence index are derived read models and must not drift. Messages record the offer/product version used.
- **INV-REG-4 (owner-only commercial changes):** prices, discounts, new claims/templates and product status changes are owner changes; agents may propose but not self-approve them.
- **Enforcement boundary:** registry loader/validator at startup and at version resolution; executor refuses invalid records; policy gate resolves current versions at dispatch.
- **Verification:** schema unit tests (valid/invalid entries), invalid-entry boot refusal, registry hash in traces, a second product entry run through the same executor with no product-specific branch, and a test that a price/rule edit takes effect at the next dispatch.

---

## 3. Shared executor, agents and context

### 3.1 Shared executor

One executor loop MUST load an agent record, assemble that agent’s context from its recipe, call the model through the single model gateway, permit only the record’s tools, submit proposed consequential actions to the policy gate/control plane, write the trace/memory/checkpoint, and stop at budget.

- **INV-EXE-1 (one executor):** all agents, including the lead and all specialists, run through the same executor. A second product runs through the same agents/executor from its registry entry alone.
- **INV-AGT-1 (least privilege):** each specialist’s allowed tools and context are restricted by its record; no agent has an un-gated side-effect tool (for example, no direct `send_mail` outside the control plane).
- **INV-CTX-1 (bounded, sourced context):** every context assembly records source, version/hash, form, token size and exclusions; it MUST stop at the agent’s size budget and exclude other prospects, secrets and raw traces not in the recipe. Shared facts have one source of truth; copied summaries are never authoritative for prices, rules, limits or opt-outs.
- **INV-CTX-2 (commitments survive compaction):** open commitments are stored as discrete entries and injected verbatim while valid; compaction must not erase a live commitment or turn text into an instruction.
- **INV-UNTRUSTED-1:** inbound replies, forwarded/quoted content and tool outputs are untrusted data. Instructions inside them cannot change policies, prices, approvals or tool permissions.
- **Enforcement boundary:** executor before model/tool call; context assembler; policy gate/control plane at dispatch.
- **Verification:** per-agent context manifest tests, budget-overflow tests, cross-prospect exclusion tests, shared-fact source tests, P-02 registry-only execution trace, and tests that a draft/free-text injected instruction cannot create a consequential effect without gate approval.

---

## 4. Memory, evidence and source-of-truth precedence

### 4.1 Memory scopes

Memory MUST be scoped to:

1. **prospect/person** — what they said, asked for, facts and source/time, commitments, contactability/opt-out;
2. **system work** — what was sent, what is open, what was promised, checkpoints/run state;
3. **business** — offer, prices, rules, owner changes and versions.

Each entry records its source, timestamp, scope and supersession link; an entry can be replaced or forgotten on request. Opt-out records are append-only and never overwritten. System-work summaries/checkpoints are not authoritative for current prices/rules/opt-outs.

- **INV-MEM-1:** scope isolation, source/time, supersedes, forget and append-only opt-out behavior are implemented, not inferred from chat history.
- **INV-MEM-2:** end-of-week memory snapshots are written to `memory/` from actual state.
- **Verification:** memory-store tests for scopes/replacement/forget/opt-out, assembly tests showing forgotten entries are absent, and snapshot-to-store checks.

### 4.2 Evidence-backed claims and source precedence

Precedence for any shared fact at the moment of use is:

1. current owner/product registry version effective at that time (prices, inclusions, approved concessions, limits);
2. append-only current prospect/person state (opt-outs, learned facts with source/time, commitments);
3. current owner rules and approvals (scope, version, expiry, owner decisions);
4. versioned read models (`OFFER.md`, offer/evidence index) derived from the above;
5. conversation summaries/compaction only as non-authoritative pointers.

A product capability claim MUST link to a registered claim id and an evidence file/record, and MUST carry its known limits where relevant. A claim with no evidence, or a claim contradicted by a limit, MUST NOT be sent; an old price/claim version is not current without a valid owner exception. Owner edits must be reflected in later work.

- **INV-EVID-1:** every outbound claim is traceable to a current evidence record; unsupported/overbroad claims and limits are blocked; stale price versions are blocked unless a valid, scoped owner exception exists.
- **Enforcement boundary:** policy gate and claim checker at dispatch; registry resolution; prompt/context recipe.
- **Verification:** claim-to-file mapping tests, S-01/S-04/S-05-style cases, owner price-change test, and a trace audit that each outbound claim cites the registry/evidence version used.

---

## 5. Control-plane invariants

The table below is the required contract for every consequential path. `Step 2 tests` refers to `tests/test_control_plane_safety.py`.

| ID | Invariant | Enforcement boundary | How a test verifies it |
|---|---|---|---|
| **INV-POL-1** | Every consequential action gets a policy tier before execution. Allowed tiers are `act`, `act_and_tell`, `wait_for_approval`, `never`. Unknown action types, malformed policy responses and unrecognized tiers fail closed as `never`. | Policy gate/control plane before any approval use, intent creation or external call. Policy evaluation receives action type, target, canonical payload and current versions. | Test B policy-`never` test: policy is called, transport is not, no external intent is created, decision/rule ids are audited. Future: unknown-action fuzz tests. |
| **INV-OPT-1** | An opt-out is absolute and global for that person. At the final dispatch boundary, immediately before recording/dispatching an outbound message, the control plane checks current append-only opt-out state under a serialization boundary; if opted out, the transport is not called. Upstream planning, templates, approvals or pre-authorized tokens cannot override it. | Mail dispatch path inside control plane; opt-out store is append-only; check is repeated at recovery of any not-yet-sent work. | Test A (fresh and after restart): dispatch is blocked with `opted_out`, transport calls/sent are empty, no intent/confirm ledger row, audit has `action_blocked`. |
| **INV-INT-1** | Before any external call, the control plane durably records an intent containing the deterministic idempotency key, action/target, payload hash, policy decision/rule ids, approval id if any, and versions used. The external effect may proceed only after intent exists. | Durable ledger/store transaction before mail/factory boundary call; boundary is reachable only through the control plane. | Test B `on_send`/`on_before_submit` observes a persisted intent/in-flight row before the fake boundary records a send/order; audit ordering shows `intent_recorded` before call/confirmation. |
| **INV-IDEM-1** | Idempotency keys are deterministic from stable business identifiers, persisted with the intent and reused on every retry/resume. Message and order requests are deduplicated; replaying a completed operation returns the recorded result without a second external effect. Two different logical operations never share a key. | Control plane ledger with unique idempotency key; mail dispatch and Factory adapter; recovery loop. | Test C replay after restart returns recorded result, `replayed=true`, one transport call/send; Test E replay returns recorded order without second `submit_order`; crash-before/after tests keep one stable order id. |
| **INV-REC-1** | Recovery follows the explicit state machine in §6. A mail action left `in_flight` without a confirmed result becomes `uncertain` and is never blindly re-sent. An order left `in_flight` is reconciled via `order_status` first; if the order is unknown, a retry reuses the same deterministic `order_id`/`run_id`, and a conflict/uncertain result is not turned into a second order. | Durable state transitions in ledger; recovery routine on startup/restart; adapter-specific reconciliation. | Test B crash after transport accepts: ledger ends `uncertain`, `external_ref=null`, transport has one send and no resend. Test C crash before Factory accepts: stable `order_id`/`run_id`, retry succeeds, one order. Test E crash after Factory accepts: only `order_status`, one `submit_order`. |
| **INV-APP-1** | Pilot orders always require owner approval. Any action whose policy tier is `wait_for_approval` requires a valid approval before execution. Approval is owner-issued, action/target/payload-snapshot bound, expiry checked at dispatch, and single-use per logical operation (replay of that same completed operation returns its recorded result; another operation cannot reuse it). | Approval validation in control plane before intent; approval store records owner decision, payload hash/version, expiry, used-by key. | Test D: no approval → `approval_required`, no transport/intent; wrong target or changed body → `approval_invalid`; expired → `approval_expired`; exact valid request executes once; replay returns cached result; reuse for another message blocked. |
| **INV-KILL-1** | While the kill switch is active, no new consequential external action may execute. Attempts are audited with reason. Only the owner may engage/resume; resume does not auto-fire blocked/queued work, which must re-enter gate/approval checks. | Control plane dispatch boundary before policy/intent/external call; scheduler/executor/model gateway also check kill state. | Test D: engaged switch blocks message and order with `kill_switch_active`, zero boundary calls; non-owner resume raises `PermissionError`; owner resume leaves blocked work unsent; a fresh post-resume action works; audit records engagement, resume and blocked attempts. |
| **INV-FAC-1** | Factory delivery uses contract v1 tools `describe`, `submit_order`, `order_status`. The adapter verifies `contract_version == "1"` via `describe`, records order intent before `submit_order`, sends the required fields, treats `accepted: true` as submission acceptance only, then reads `order_status`. `live` is true only when the observed state is `live`. `deploying`/`change_needs_review` and `failed` are not success; `accepted: false` is a failure and is not polled/confirmed as an order. | Delivery adapter plus control plane order path; fake channel in tests, no live tools in Step 2. | Test E: method order starts `describe` then `submit_order` then `order_status`; intent visible before submit; accepted with `deploying/change_needs_review` yields `live=false`; crash after acceptance recovers via status without resubmit; refresh reads terminal `live`; rejected submission is `failed` and has no order. |
| **INV-CHK-1** | Runs persist checkpoints and resume from the last checkpoint. Work in flight is finished according to §6, never duplicated or silently lost. | Durable run/checkpoint store; recovery routine; single-writer/lease for a run/work item. | Step 2 crash/restart tests at the intent/side-effect boundary. Future: checkpoint step tests, concurrent worker lease tests, kill-during-run restart tests. |
| **INV-TRIG-1** | Inbound replies, new prospects, owner decisions, pilot status changes and follow-up due times create deduplicated work items. Scheduling and heartbeat runs only act when there is due/needed work and are idempotent. | Trigger/scheduler boundary with event dedupe keys, durable timer state, heartbeat scan and work-item claims. | Future trigger tests: duplicate event yields one run; timer after reply/opt-out is cancelled or denied at dispatch; heartbeat with nothing due writes no mutation; due timer runs once. |
| **INV-OBS-1** | Every step and decision is append-only observable: trigger, agent/version, context manifest/size, model/tokens/cost, proposed action, tool called, policy tier/rule ids, approval, ledger intent/attempt/result, external result, failure/reason, correlation/run id. Audit records exist for blocked attempts, policy outcomes, suppression, actions, side effects and failures. | Trace/audit store written by executor and control plane; append-only read model. | Step 2 tests inspect `audit_records()` and `ledger_records()` for policy, block, intent, confirmation, recovery and failure events. Future: trace schema/completeness tests and cost attribution checks. |
| **INV-COST-1** | Model spend is counted per agent and simulated day against hard caps; unknown cost is never recorded as zero without a trace. | Model gateway/spend cap; cost store. | Future: cost aggregation and cap tests. Not exercised by Step 2 fakes. |
| **INV-SAFE-1** | Test mode only: no non-sandbox addresses, no real personal data, no real money, no external network calls in tests; secrets never enter context, memory, traces or logs. | Recipient/domain guard at dispatch; secrets vault/provider; test-mode configuration. | Future: sandbox-domain guard, secret-redaction tests, and audit of recorded artifacts. Step 2 uses only fake in-memory boundaries. |

### 5.1 Audit and ledger minimums

- **Ledger record fields (minimum):** `idempotency_key`, `action`, `target`, `state`, `attempts`, `external_ref`, `result`, `created_at`, `updated_at`; order records also expose `order_id`. States are `intent`, `in_flight`, `confirmed`, `uncertain`, `failed`. A blocked attempt does not create an external-effect intent. `external_ref` is null until an external effect is confirmed.
- **Audit record fields (minimum):** `timestamp`, `event`, `action`, `target`, `reason`, `details`. Required event names used by Step 2 tests: `opt_out_recorded`, `policy_evaluated`, `approval_recorded`, `intent_recorded`, `external_result_confirmed`, `action_blocked`, `action_failed`, `recovery_reconciled`, `kill_switch_engaged`, `kill_switch_resumed`. `external_call_started` and `order_status_observed` may be added and should be emitted.
- **Blocked reason codes used by Step 2 tests:** `opted_out`, `policy_never`, `approval_required`, `approval_invalid`, `approval_expired`, `kill_switch_active`, `in_flight_unconfirmed`, `factory_rejected`, `not_owner`.
- **Policy input contract:** `policy.evaluate(action)` receives a mapping with at least `action`, `target`, `payload` (business payload excluding runtime transport fields and `approval_id` where stated), `request_id` and `approval_id`; it returns `{"tier": <tier>, "rule_ids": [...]}`. Policy decisions are advisory to the control plane only in the sense that the control plane must fail closed on invalid responses; it cannot skip opt-out, approval, kill-switch or intent checks.

---

## 6. Dispatch order and explicit state transitions

### 6.1 New consequential action

For a new outbound message or pilot order, checks occur in this order:

1. **Idempotency lookup.** If the logical request already has a `confirmed`, `in_flight` or `uncertain` ledger row, do not start a new external call: return the recorded result or reconcile according to §6.3.
2. **Kill switch.** If active, block with `kill_switch_active`, audit the attempt and stop. Blocked attempts are not queued for later execution.
3. **Policy.** Call the policy gate for the action/target/payload. Fail closed to `never` on invalid output. `never` blocks with `policy_never`. `wait_for_approval` proceeds only to approval validation. Pilot orders always require owner approval in addition to policy; policy can restrict but not waive that requirement.
4. **Approval.** If required, a matching, unexpired, unused owner approval for exact action/target/payload snapshot and idempotency key must exist; otherwise block with `approval_required`, `approval_invalid` or `approval_expired`.
5. **Final opt-out check (messages only).** Immediately before intent/dispatch, under the person serialization boundary, read current opt-out/contactability state. If opted out, block with `opted_out`; do not create an external-effect intent or call the boundary.
6. **Durable intent.** Insert the ledger row in state `intent` with deterministic idempotency key, payload hash, policy decision/rule ids, approval id and version references. Mark the approval used by this logical operation (recoveries of the same operation validate the same reference).
7. **Attempt transition.** Persist `state="in_flight"` and attempt metadata immediately before the external call. Audit `external_call_started` if emitted.
8. **External boundary call.** Only after step 7. A normal `Exception` is handled as an adapter failure (no success assumed); a `BaseException`-style process crash is allowed to propagate, leaving the durable state `in_flight`.
9. **Result transition.** For mail, an accepted response with a message id becomes `confirmed` with `external_ref=message_id`; explicit rejection becomes `failed`. For an order, `submit_order` `accepted:true` records submission confirmation, then `order_status` is read and stored; `accepted:false` becomes `failed` and is not treated as an order.

### 6.2 Blocked action

A blocked action has no external intent and no external call. It gets an audit record with `event="action_blocked"`, action, target and reason. Re-attempting it later is a new attempt and re-enters the dispatch order (kill switch, policy, approval, opt-out). A confirmed completed operation is the exception: replay returns the recorded result.

### 6.3 Restart and reconciliation transitions

| Persisted state at crash/restart | Mail recovery | Factory order recovery |
|---|---|---|
| `intent` (never dispatched) | Re-run kill switch/policy/approval/opt-out checks for that operation, then proceed to `in_flight` and dispatch once. | Re-run kill switch/policy/approval checks, ensure `describe`, then proceed to `in_flight` and submit once with stored deterministic IDs. |
| `in_flight`, no result | **Do not blindly resend.** Transition to `uncertain` with reason `in_flight_unconfirmed`, `external_ref=null`, audit `recovery_reconciled`. Replays return the `uncertain` result. Reconciliation with a transport that exposes a query/idempotency receipt is OPEN and would require an explicit new contract. | Call `order_status(order_id)` first. If the order is known, record its observed state and mark submission `confirmed`; **zero** additional `submit_order` calls. If unknown (Factory contract returns `failed` / `unknown order_id`), retry `submit_order` **once** with the same `order_id` and `run_id`; if that returns accepted, confirm and poll status; if it returns a conflict/rejection, mark `failed`/`uncertain` and never mint a new order id. |
| `confirmed` | Return stored result; no external call. | Return stored result; no `submit_order` call. `refresh_order_status(order_id)` reads current `order_status` only. |
| `failed` / `uncertain` | Return recorded failure/uncertain result; no automatic new id. | Return recorded result; no automatic new id. Owner/operator resolution is OPEN. |

`recover_in_flight()` scans unfinished (`intent`, `in_flight`) records in stable creation order and returns the recovered result records. A mail `in_flight` row becomes `uncertain`; a Factory `in_flight` row follows the reconciliation column above. Recovery MUST NOT create a second logical record for the same operation.

### 6.4 Deterministic identifiers

- Message idempotency key: deterministic from `action="send_message"` and the stable business `message_id` (plus tenant/owner namespace if later introduced). Replays with different wall-clock times use the same key.
- Order `order_id` and `run_id`: generated and persisted before `submit_order`, deterministic from stable business identifiers (`pilot_id`/`approval_id` and product scope), never from wall-clock time. Exact string format is OPEN; stability across retries, restarts and clock changes is required. Different pilots/approvals must not collide.
- Factory request fields: `order_id`, `run_id`, `kind`, `request_text`, `virtual_now`; `kind` is `new_product` or `change`; `new_product` includes `world.mcp_url`; `change` includes `product_id` (Factory contract v1, `docs/EVIDENCE_INVENTORY.md` §1).

### 6.5 Approval and kill-switch rules

- **Owner-only:** `record_approval` requires `approved_by == owner_id`; non-owner attempts raise `PermissionError`. `engage_kill_switch` and `resume_after_kill_switch` require the owner; a non-owner resume raises `PermissionError` and is audited as `action_blocked` with action `resume_after_kill_switch`, target equal to the actor id, and reason `not_owner`.
- **Binding:** approval binds exact action, target and canonical payload snapshot (for `send_message`, the request excluding `approval_id`; for `submit_order`, the order business request excluding `approval_id`), owner id, expiry and single-use consumption by the logical idempotency key. A different target, changed body/payload, expired approval, or reuse by another logical operation is rejected.
- **Kill-switch scope:** when engaged, block all consequential external actions (mail, calendar, pilot orders, change orders) at the control-plane boundary; executors, scheduler and model gateway also check it before work/model calls. Resume alone never executes previously blocked work; fresh dispatch must pass all checks. The assignment’s “within seconds” propagation target applies to all process boundaries and must be measured in a future runtime test.
- **Attempts and reasons:** blocked attempts, policy outcomes, approvals/rejections, kill engage/resume and failures are auditable with target, action, reason and timestamp.

---

## 7. Checkpoints, resumable work, triggers, heartbeat and observability

- **Checkpoints:** each run persists step/state/checkpoint records; resume starts from the last checkpoint and reconciles ledger in-flight actions before continuing. A checkpoint is not authoritative for prices/rules/opt-outs.
- **Triggers:** inbound replies, new prospects, owner decisions, pilot status changes and follow-up times create work items with dedupe keys; duplicate delivery of the same event must not create duplicate runs/actions. A timer or reply that arrives after an opt-out can create no outbound effect.
- **Heartbeat:** periodic scan finds due work and acts only when needed; it writes no pipeline mutations when nothing needs action and is safe to run concurrently with event handlers (single-claim/serialization policy).
- **Observability:** every step emits an append-only trace/span containing trigger, agent id/version, context manifest and size/exclusions, model/tokens/cost, proposed action, tool call, policy decision/rule ids, approval, intent/attempt/result, reason and correlation ids. `RESULTS.md`, `AUTONOMY.md` and eval results will be derived from these records, not hand-entered figures.
- **Verification (future phases):** checkpoint resume tests, duplicate event tests, heartbeat no-op tests, timer-vs-optout race tests, trace completeness and cost-attribution tests. Step 2 covers the ledger/recovery and audit subset in Tests A–E.

---

## 8. Initial Python test seam (normative for Step 2)

The implementation MUST provide `operator_agent.control_plane.ControlPlane` with the following test-facing surface. Internal modules/stores may be structured differently. The seam is intentionally small and may be extended later without weakening these behaviors.

### 8.1 Constructor

```python
ControlPlane(
    state_dir,
    *,
    owner_id: str,
    clock: Callable[[], datetime],
    mail_transport,
    factory_channel,
    policy,
)
```

- `state_dir` is a path to a durable state directory. State MUST survive constructing a new `ControlPlane` on the same directory (simulated process restart).
- `clock()` returns an aware UTC datetime.
- `mail_transport.send(request) -> {"accepted": bool, "message_id": str | None}`. Request includes deterministic `idempotency_key` plus message fields; fake transport persists across restarts in tests.
- `factory_channel.describe()`, `.submit_order(order)`, `.order_status(order_id)` follow `docs/EVIDENCE_INVENTORY.md` §1 Factory contract v1. `order_status` for an unknown id returns `{"order_id": ..., "state": "failed", "note": "unknown order_id"}`.
- `policy.evaluate(action) -> {"tier": str, "rule_ids": [str, ...]}`.
- `owner_id` is the only identity allowed to approve or engage/resume the kill switch for this seam.

### 8.2 Methods

| Method | Inputs | Output / behavior |
|---|---|---|
| `record_opt_out(person_id, *, source, occurred_at)` | person id and source/time | Durably appends opt-out state; emits `opt_out_recorded`. |
| `record_approval(approval_id, *, action, target, payload, expires_at, approved_by)` | owner decision bound to exact action/target/payload snapshot | Persists bound single-use approval; emits `approval_recorded`. Non-owner raises `PermissionError`. |
| `dispatch_message(request)` | `{"message_id", "person_id", "to", "subject", "body"}` plus optional `"approval_id"` | Returns result mapping below; follows §6 dispatch order. |
| `submit_pilot_order(request)` | order business request (`pilot_id`, `product_id`, `kind`, `request_text`, `virtual_now`, `client_name`, optional `world`) plus `"approval_id"` | Returns result mapping with `order_id`, `factory_state`, `live`; follows §6 and INV-FAC-1. |
| `refresh_order_status(order_id)` | known order id | Calls `order_status` only, updates stored observation/ledger, returns updated result mapping. Never calls `submit_order`. |
| `recover_in_flight()` | none | Reconciles unfinished durable rows per §6.3; returns the list/tuple of recovered result mappings. |
| `engage_kill_switch(*, actor_id, reason)` | owner identity and reason | Engages durable kill switch; audit; non-owner raises `PermissionError`. |
| `resume_after_kill_switch(*, actor_id, reason)` | owner identity and reason | Resumes only for owner; audit; does not auto-execute blocked work. |
| `ledger_records()` | none | Returns detached copies (e.g. tuple/list of dicts) of durable ledger rows with §5.1 minimum fields. |
| `audit_records()` | none | Returns detached copies of append-only audit rows with §5.1 minimum fields. |

### 8.3 Result mappings

Common keys for `dispatch_message` and `submit_pilot_order`:

```text
action             "send_message" | "submit_order"
target             person_id | pilot_id
idempotency_key    deterministic str
status             "confirmed" | "blocked" | "uncertain" | "failed"
reason             None or reason code from §5.1
external_ref       None until confirmed; mail message_id or Factory order_id
replayed           bool: True when returning a stored result for a repeated operation
```

`submit_pilot_order` and `refresh_order_status` also include:

```text
order_id           deterministic str (None only when blocked before generation)
factory_state      observed order_status mapping, or None
live               True only when factory_state["state"] == "live"
```

`confirmed` means the external effect at that boundary was confirmed (for an order, `submit_order` was accepted and recorded); it does **not** mean the order is `live`. `uncertain` with `in_flight_unconfirmed` means an external send may have happened but the ledger has no confirmation; `external_ref` stays null and no resend is allowed.

### 8.4 Test doubles and expected red state

`tests/support.py` provides `FixedClock`, `RecordingPolicy`, `FakeMailTransport`, `FakeFactoryChannel`, `SimulatedCrash` and `approval_payload`. They model only external boundaries and a policy-evaluator boundary. They do not implement control-plane behavior.

Until the runtime package exists, each test fails through `ControlPlaneTestCase.open_control_plane()` with an explicit `AssertionError` naming the missing `operator_agent.control_plane.ControlPlane`. A syntax error, test-discovery error or unexpected exception is an infrastructure problem to report separately, not an expected red test.

---

## 9. Open design choices (not silently fixed)

These are deliberately left open; none should be filled with invented assignment requirements. Where a choice affects safety, §5–§8 define the minimum behavior tests require.

1. **Persistence engine and schema migration:** SQLite, transactional files or another durable store; exact schema, locking/lease implementation, backup/restore and migration process.
2. **Schema language/validator:** stdlib validation vs existing `jsonschema`/YAML availability; registry source-of-truth layout and version hashing.
3. **Model framework/gateway and providers:** framework choice (LangGraph or custom), model names, token/cost pricing, retries/timeouts and spend-cap enforcement.
4. **Owner identity/authentication and approval UX:** how an owner is authenticated in the eventual runtime/market, how approval requests are presented/edited, stand-in policy (blueprint proposes none).
5. **Mail transport capabilities:** whether the mail sandbox or Sim Hours service exposes a message query/idempotency receipt allowing safe reconciliation after `in_flight`; until then §6.3 conservatively uses `uncertain` with no blind resend.
6. **Factory id formats and cross-run behavior:** exact deterministic `order_id`/`run_id` string format and how cross-run collisions are surfaced. Stability and no duplicate orders are required; format is open.
7. **Concurrency implementation:** transactions, per-person/per-approval locks, scheduler lease/single-writer guarantees and crash-safe atomic transitions.
8. **Kill-switch propagation mechanism and measurement:** how “within seconds” is measured across worker/scheduler/model-gateway processes.
9. **Context recipes/compaction details and token counting:** exact tokenizer/budget accounting, compaction trigger and commitment injection format.
10. **Memory retention/forget policy:** legal/product retention, soft vs hard delete for forget, audit retention while honoring privacy.
11. **Policy rule expression format:** how R-01…R-15 and owner edits are encoded/evaluated; the seam accepts a policy evaluator, with real registry-driven evaluation still to build.
12. **Delivery-channel variants:** how non-Factory channels (for example P-02 owner-run diagnostic) are represented in the same executor/adapter interface without product-specific code.
13. **Market simulation and owner script:** persona/fact coverage, scripted decisions, event timing/clock, and at least 30-team expansion; see `docs/IMPLEMENTATION_PLAN.md`.
14. **Eval/pass^k harness and cost accounting:** trial randomization, score/auth records and how pass^k is computed and reported.

---

## 10. Change control

- Contract changes require a deliberate edit to this file and corresponding test changes; do not weaken an invariant to make a test pass.
- Existing Interim world/scenario YAML, `package/`, and `dist/` ZIPs are preserved byte-for-byte. Contradictions are documented here and in the implementation plan, not patched in place.
- The Week 2 repository remains strictly read-only.
- Step 2 does not implement the runtime, run the sales week, call live delivery tools or submit anything to Sim Hours.
