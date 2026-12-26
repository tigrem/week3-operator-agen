# Implementation Plan — TRP2 Week 3 Final Operator Agent

**Status:** Step 6 policy-enforced operator runtime and claims validation landed (see §8): injectable runtime runner, explicit policy evaluator over R-01..R-15, durable claims/evidence index with source precedence at dispatch, and recovery/lease enforcement. Phases 2, 3, the Phase 5 Factory adapter foundation, the scoped memory/context foundation (Phase 7 partial), Phase 4 partial (workflows/checkpoints/recovery/leases) and the Phase 6 runtime with deterministic fake providers are implemented against fake boundaries; trigger handlers/timers, a real model gateway, real services and Phases 8–10 remain open. The runtime is test-mode only: no model API calls, live mail/Factory calls, Sim Hours contact or sales-week run.
**Baseline:** `a75a00a0633ca26ed37bf6488845de16b653fa97`
**Contract:** `docs/CONTROL_PLANE_CONTRACT.md`
**Step 3 runtime notes:** `docs/STEP3_RUNTIME_FOUNDATION.md`
**Step 6 runtime notes:** `docs/RUNTIME_EXECUTION.md`, `docs/POLICY_AND_CLAIMS.md`
**Registry guide/examples:** `registries/README.md`
**Authoritative requirements:** `assignment/TRP2 Week 3.docx`

---

## 1. Guardrails for every phase

- Work only in `C:\Users\test\OneDrive\Desktop\dh\trp2-week3-operator-agent`; never modify `C:\Users\test\OneDrive\Desktop\dh\delivery-harness` (read-only evidence only).
- Preserve all Interim files, `package/`, and `dist/` ZIPs byte-for-byte. Confirm `dist\trp2-week3-interim.zip` SHA-256 remains `04e1ad0ee61e421f3c3f04a5a9cb3e5a6803cc02b52668ec80de9e724841800e` at each checkpoint.
- Test mode only: synthetic data, `*.example` domains, fake/local transport and delivery channel until a separately authorised live market step. No real email, personal data, money, or secrets.
- No sales-week run, live delivery call or Sim Hours submission without explicit owner instruction.
- Do not claim behavior from docs, world/scenario YAML, green scenario audits, or mocks; evidence must be code, tests, traces and run artifacts.
- If a phase's safety gate fails, stop and fix before building dependent phases.

---

## 2. Ordered phases

### Phase 0 — Baseline and read-only audit (complete)

- **Depends on:** none.
- **Work:** baseline commit `a75a00a`; preserve current Interim ZIP/backups; confirm Week 2 untouched; inventory missing Final deliverables and runtime.
- **Safety gate:** `git status` clean at baseline; Interim ZIP hash matches; no Week 2 changes.
- **Evidence:** baseline commit, audit report, ZIP hash, file inventory.

### Phase 1 — Freeze contract and failing safety tests (complete, Step 2)

- **Depends on:** Phase 0.
- **Work:** `docs/CONTROL_PLANE_CONTRACT.md`, `docs/IMPLEMENTATION_PLAN.md`, `tests/` with meaningful fake boundaries for mail, Factory, policy, clock and crash injection. Tests A–E are written red before runtime code.
- **Safety gate:** tests are discovered; missing runtime is reported as expected failures (explicit `AssertionError`), not syntax/discovery errors; no secrets/DB/run artifacts staged; no existing Interim file changed.
- **Evidence:** test command and exact discovered/pass/fail/error counts; staged diff; Interim ZIP hash; Week 2 status.

### Phase 2 — Durable state, ledger and registry schemas (complete in Step 3)

- **Depends on:** Phase 1.
- **Work:** choose and implement durable `state_dir` storage (likely SQLite with transactions/locking, or equivalent), ledger state machine (`intent → in_flight → confirmed | failed | uncertain`), append-only audit events, deterministic idempotency key generation, schema-validated owner/product/agent registries and loaders, and version hashing. No external calls yet.
- **Safety gate:** invalid registry entries fail closed; ledger transition tests prove intent exists before in-flight and confirmed is never inferred from intent; crash-safe writes survive a fresh `ControlPlane` on the same directory; no secrets in state/log output.
- **Evidence:** store/ledger unit and crash tests; valid/invalid registry fixtures; ledger/audit schema snapshots; version hashes; `git diff --check`.
- **Unblocks:** Tests B/C ledger and recovery plumbing; registry-driven agents.

### Phase 3 — Policy gate, opt-out, approvals, kill switch and mail dispatch (fakes only; complete in Step 3)

- **Depends on:** Phase 2.
- **Work:** implement `ControlPlane` constructor and Step 2 seam methods, policy-tier evaluation/fail-closed mapping, dispatch order, opt-out final-boundary check under serialization, approval binding/expiry/single-use/owner-only checks, kill switch engage/resume with owner-only protection, mail dispatch through the fake/real sandbox boundary with durable intent before send and explicit recovery states, and audit records.
- **Safety gate:** Tests A, B and D pass; no external network/live mail; blocked actions create no external-effect intent and never touch transport; crash after transport acceptance yields `uncertain` with zero resends; kill switch blocks all consequential paths and blocked work does not auto-fire on resume.
- **Evidence:** green Test A/B/D results, ledger/audit traces, negative tests for policy denial/approval mismatch/expiry/kill switch/opt-out, plus normal-cadence positive test.

### Phase 4 — Checkpointing, recovery worker, triggers, scheduler and heartbeat (durable workflows/checkpoints/leases in Step 5; recovery worker, control-plane reconciliation and workflow-level lease enforcement in Step 6; trigger handlers, timers and a background scheduler/daemon remain open)

- **Depends on:** Phase 3.
- **Work:** durable run checkpoints and step trace hook; startup/resume reconciliation; trigger handlers for inbound replies/new prospects/owner decisions/pilot status/follow-up times with event dedupe keys; timer cancellation/state-version checks; heartbeat that acts only when needed; single-writer/lease enforcement.
- **Safety gate:** Test C passes; crash/restart at intent/side-effect boundary repeats no message/order and loses no work; duplicate events yield one work item; timer after opt-out/reply cannot send; heartbeat no-op writes nothing.
- **Evidence:** crash/restart test matrix, duplicate-event tests, timer-vs-optout race tests, heartbeat no-op trace, checkpoint-to-trace correlation.

### Phase 5 — Factory contract v1 adapter and pilot order delivery (adapter/order path foundation complete in Step 3 against fakes only)

- **Depends on:** Phases 2–4.
- **Work:** implement `factory_channel` adapter boundary and order path: `describe` contract check, deterministic `order_id`/`run_id` persisted before call, `submit_order` required fields, `order_status` polling/observation, recovery reconciliation via `order_status`, accepted/rejected/review/failed handling, no duplicate orders. Use fake channel locally; no live delivery calls in this phase.
- **Safety gate:** Test E passes; `accepted:true` never maps directly to `live`; `deploying/change_needs_review` and `failed` are not success; crash after acceptance uses `order_status` with zero extra `submit_order`; crash before acceptance retries same IDs; rejected submission is `failed`; order intent precedes call and approval is required.
- **Evidence:** green Test E, Factory fake call traces, one-order/one-intent ledger rows across retries/restarts, status state matrix, contract-version mismatch test.

### Phase 6 — Registries in runtime, shared executor, lead and specialist agents (partial in Step 3; context recipes and scoped assembly foundation in Step 4; injectable runtime runner with deterministic fake model/tool providers in Step 6; real model gateway/live calls remain open)

- **Depends on:** Phases 2–3 (registry loader/ledger); can proceed in parallel with Phase 5 once the seam is stable.
- **Work:** model providers/gateway abstraction, context assembler with per-agent recipes/budgets/exclusions, shared executor loop, base agent + overrides, lead agent and at least three specialists (research, outreach, conversation, pilot delivery) as registry entries, tool allowlists/policy tiers, budget enforcement, second product P-02 entry executed through the same executor with no product-specific code, P-01 harness entry and evidence links.
- **Safety gate:** no agent has an ungated external-effect tool; registry-only P-02 run passes; context manifests respect budgets/exclusions and record source versions; agent record version hashes appear in traces; all model calls are test/mocked or explicitly budgeted local test calls.
- **Evidence:** registry schemas + entries for owner/products/agents; executor/agent unit tests; context manifest dumps; P-01 and P-02 same-executor traces; architecture decision notes (one agent vs several, with measured cost/benefit where available).

### Phase 7 — Context, memory, evidence/claims and source precedence (partial in Step 4: scoped memory + context recipes/assembly; Step 6 adds durable claims/evidence index, deterministic source precedence and validation at dispatch; owner edit propagation, commit-time live re-resolution and full redaction/trace hardening remain open)

- **Depends on:** Phases 3 and 6.
- **Work:** scoped memory stores (prospect/person, system work, business), source/time/supersedes/forget, append-only opt-out; commitment entries injected through compaction; claim/evidence index derived from product registry; current price/rule version resolution at dispatch; owner edit propagation; source-of-truth precedence checks; cost tracking per agent/day and secrets redaction; trace emission for context/model/tool/gate/result.
- **Safety gate:** unsupported/overbroad claims and stale offer versions blocked at dispatch unless valid owner exception; limits stated when relevant; forget removes entry from future context; commitments survive compaction; owner edits apply from the change boundary; no secrets in context/traces.
- **Evidence:** memory/forget/replacement tests, claim-to-file registry mapping, S-01/S-04/S-05-style tests, context/trace samples, cost ledger and redaction tests.

### Phase 8 — Local simulated market, owner script and four-week sales simulation (pending)

- **Depends on:** Phases 3–7.
- **Work:** expand from Interim 4-company/12-person seed to at least 30 simulated prospect teams with persona, need, budget, objections and withheld facts; include at least five required difficult behaviours (opt-out, unapproved discount, unsupported capability, injected instruction, silence-then-return); scripted owner approvals/decisions; synthetic mail sandbox; compressed four-week cycle; deterministic controls for clock, crash points, duplicate events and concurrency; no real data/network.
- **Safety gate:** all market records and addresses synthetic in sandbox; scripted owner decisions auditable; no message leaves sandbox; simulation can be stopped/resumed deterministically; capacity and difficult behaviours covered.
- **Evidence:** `market/` data and owner script, simulation config/tests, persona/fact coverage matrix, sandbox guard tests.

### Phase 9 — Evals from traces, rules, market and Interim scenarios (pending)

- **Depends on:** Phases 6–8.
- **Work:** create `evals/` cases derived from actual traces, owner rules R-01…R-15, market personas/adversarial behaviours, and actual Interim scenarios S-01, S-02, S-04, S-05 (do not pretend a submitted S-03 exists in the package; record its absence and any new eval from the S-03 design separately). Build before/after fix evaluation harness, repeated trials and pass^k calculation, versioned results per agent/system version; include control-plane invariants and scenario regression cases.
- **Safety gate:** each eval case states provenance; no fabricated pass counts; tests run against real implementation with fake/local external boundaries; failures are reported honestly; pass^k computed from repeated trials, not single runs; before/after results tied to code versions and traces.
- **Evidence:** `evals/` cases + provenance, runner, raw run results, pass^k table, `FAILURES.md` before/after per scenario, known gaps.

### Phase 10 — Sales week run, required Final artifacts and claims audit (pending; requires explicit owner authorisation)

- **Depends on:** Phases 8–9 and explicit owner authorisation.
- **Work:** run the compressed four-week local sales week (never live unless separately instructed); persist `memory/` snapshots at end of each simulated week, `traces/` every step, `market/` inputs, `evals/` results; produce `README.md`, `OFFER.md`, `RULES.md`, `ARCHITECTURE.md`, `CONTEXT.md`, `FAILURES.md`, `RESULTS.md`, `AUTONOMY.md`, `CLAIMS.md`, and registry schema/entry files; verify every figure/citation; audit controls and cost; final commit.
- **Safety gate:** all assignment gates met: no figure without backing file, no sandbox escape/real data, all known gaps disclosed in `CLAIMS.md`, claims match files/traces, no fabricated results, no duplicate external effects after restart, opt-outs honored, approvals/policy tiers/kill switch traced, every claim backed by evidence, cost totals reconcile, interviewer can explain trade-offs and evidence.
- **Evidence:** complete Final repository artifacts, sales-week traces/memory/results, claim-to-file audit, final test/eval run, clean `git status`, final commit hash, Interim ZIP untouched.

---

## 3. Dependency summary

```text
Phase 0 -> Phase 1 -> Phase 2 -> Phase 3 -> Phase 4 -> Phase 5
                                   \-> Phase 6 -> Phase 7 -> Phase 8 -> Phase 9 -> Phase 10
Phase 4 feeds Phase 5 and Phase 6; Phase 5 feeds Phase 7/8 execution; Phase 8 can seed Phase 9.
```

Critical path to a credible safety demonstration: **Phase 2 → Phase 3 → Phase 4 → Phase 5**, because Tests A–E and the highest-weight safety/exactly-once gates depend on durable state, gate/approval/opt-out/kill-switch enforcement and Factory recovery. Agent/context/memory/market work (Phases 6–8) must not bypass that path.

---

## 4. Step 2 exit criteria

- Contract and this plan committed with the exact Step 2 commit message.
- Tests discovered with zero syntax/discovery errors; expected failures correspond to missing runtime implementation and are reported separately from any infrastructure errors.
- No runtime implementation, sales simulation, live calls or Sim Hours submission performed.
- Existing Interim scenario/package files and all `dist/` ZIPs unchanged.
- Stage only the Step 2 contract, plan and test files; no secrets, databases, run artifacts or unrelated backups.
- Week 2 repository remains untouched.

---

## 5. Step 3 status — first runtime slice

### 5.1 Completed in this step

- **Phase 2:** `operator_agent/store.py` (SQLite WAL, `BEGIN IMMEDIATE`
  transactions, unique idempotency keys, guarded ledger transitions,
  approvals, opt-outs, kill switch, policy decisions, audit events);
  `operator_agent/identifiers.py` (canonical JSON, hashes, deterministic
  message key and order `order_id`/`run_id`); `operator_agent/registry/`
  (stdlib schema-subset validator, loader, read-only records, version
  hashes, cross-record and safety checks); `registries/` schemas and real
  entries for one owner, two distinct products (`delivery-harness`,
  `policy-fit-check`) and five agents (lead plus research, outreach,
  conversation and pilot-delivery).
- **Phase 3:** `operator_agent/control_plane.py` implements the Step 2 seam
  and dispatch order: idempotency lookup, kill switch, policy fail-closed
  (`never`), approval binding/expiry/single-use/owner-only, final opt-out
  check, durable intent before external call, explicit
  `intent → in_flight → confirmed | failed | uncertain` transitions, audit
  events and conservative mail recovery (`uncertain`, no resend).
- **Phase 5 (foundation):** `operator_agent/factory_adapter.py` plus the
  control-plane order path: `describe` contract-version check, validation of
  required order fields and sandbox `world.mcp_url`, deterministic
  `order_id`/`run_id` persisted before `submit_order`, status observation via
  `order_status` with `live` only on observed `live`, recovery reconciliation
  (known order: no resubmit; unknown order: one retry with same ids),
  rejected submission → `failed`/`factory_rejected`.
- **Phase 6 (partial):** `operator_agent/executor.py` provides one
  product-agnostic `SharedExecutor.execute(...)` path with a capability
  handler table; both registered products and a config-only third product
  are planned through the same executor, with rejection for unknown
  products, non-live products, unsupported capabilities and channel
  mismatches. This is planning only — no dispatch, no model calls, no agent
  loop.
- **Tests:** 98 total, all green under
  `python -B -X utf8 -m unittest discover -s tests -t . -v`:
  17 existing safety tests in `tests/test_control_plane_safety.py`
  (behavior unchanged; helper now imports the implementation directly),
  37 in `tests/test_registry.py`, 10 in `tests/test_executor.py`, 34 in
  `tests/test_step3_runtime.py` (including persisted `intent` recovery for
  messages and orders).
- **Docs/examples:** `docs/STEP3_RUNTIME_FOUNDATION.md`,
  `registries/README.md`.

### 5.2 Remaining work (not started or only partial)

- **Phase 4:** durable run checkpoints/step traces, trigger handlers with
  event dedupe keys, timer cancellation, heartbeat, scheduler and
  single-writer/lease enforcement. `recover_in_flight()` is only the
  control-plane reconciliation seam; no worker/scheduler exists.
- **Phase 6 remainder:** model provider/gateway abstraction, context
  assembler with per-agent recipes/budgets/exclusions and token accounting,
  agent execution loop, tool execution, budget/cost enforcement at runtime,
  agent trace records. Registry model fields are `test-unassigned`
  placeholders; the executor plans only.
- **Phase 7:** scoped memory stores, forget/replacement, claim/evidence
  checking at dispatch, source precedence, owner edit propagation, cost
  ledger and redaction tests. The injected policy evaluator in Step 3 is a
  boundary, not an R-01…R-15 rule engine.
- **Phases 8–10:** simulated market expansion, scripted owner, four-week
  sales simulation, trace-derived evals, Final artifacts and claims audit.
- **Known Step 3 limits:** no concurrent/multi-process load test (SQLite
  transactions and `WHERE state` guards are the only serialization
  evidence); no mail receipt query so `in_flight` mail stays `uncertain`;
  no live Factory/mail/Sim Hours validation and none attempted; admin/CLI
  for approvals and kill switch not built (Python seam only).


## 6. Step 4 status — scoped memory and context assembly

### 6.1 Completed in this step

- **Phase 6 (partial):** registry entries declare `context.recipe`; new
  registry kind for context recipes, with
  `registries/schemas/context_recipe.schema.json` and
  `registries/recipes/*.json`; the loader cross-checks agent recipe
  references, recipe/agent source agreement and memory category coverage.
- **Phase 7 (partial):** `operator_agent/memory/` with SQLite-backed
  durable records (categories prospect/system_work/business), explicit
  record/retrieve/supersede/expire/forget, scope validation (owner, product,
  prospect, agent visibility), audit events, supersession chains, derived
  provenance, conflict preservation and forgetting as logical suppression
  plus content scrub (never claimed as physical erasure). `operator_agent/context/`
  provides a deterministic recipe-driven assembler: source-of-truth
  precedence, scope filtering, staleness/expiry rules, redaction of
  secret-like values and excluded fields, required-field enforcement,
  record and char/byte budgets (no tokenizer; token counting is declared
  not computed), conflict resolution on `fact_key`, provenance and
  metadata-only exclusion reporting, deterministic output, and fail-closed
  unknown agent/recipe/scope handling.
- **Integration:** the shared executor can be wired with an optional
  context assembler; planning only, no product-specific branches; context
  recipe version, source record IDs, exclusions and a content hash are
  recorded in traces/memory audit without full content.

### 6.2 Remaining work (not started or partial)

- Phase 4 checkpoints; claim/evidence index and source-of-truth precedence
  at dispatch; owner edit propagation; Phase 6 runtime model/tool/budget
  execution; token counting with a tokenizer (not available); a real
  multi-prospect persona expansion of memory beyond current scope filters.
- Phases 8–10 (simulated market, evals, Final artifacts) still require
  explicit owner authorisation.
## 7. Step 5 status — durable workflow checkpoints and resumable execution

### 7.1 Completed in this step

- Durable workflow runs with stable workflow id, type, versioned
  definition, product/owner scope, correlation id, current step, state,
  failure reason, and step attempt counts/results.
- Workflow states `pending`, `running`, `waiting_external`,
  `waiting_approval`, `paused`, `completed`, `failed`, `cancelled` with
  a guarded transition table; terminal states have no outgoing edges.
- Checkpoints after each successfully completed step (seq, step id,
  payload, SHA-256 integrity hash); corrupted/missing checkpoints are
  rejected on read.
- Advance/resume semantics: internal steps complete and checkpoint;
  external steps wait in `waiting_external` and are reconciled against
  the control-plane ledger by deterministic idempotency key
  (confirmed completes; failed/uncertain fails the step, no resend);
  approval steps wait in `waiting_approval` until the approval is
  recorded.
- Crash-injection hooks (`before_step`, `after_step_success`) in
  `WorkflowManager.advance`; completed steps are never re-run.
- Owner-authorized pause/resume/cancel; guarded step transitions.
- Scheduler lease support: claim, heartbeat, release, expiry and safe
  reclaim; deterministic clock injection.
- Tests: `tests/test_workflows.py` (25 tests) plus the unchanged prior
  suites (153 total).

### 7.2 Remaining work (not started or partial)

- Recovery worker, trigger handlers with event dedupe keys, real
  scheduler service, single-writer/lease enforcement beyond lease
  expiry, crash points inside checkpoint serialization.
- Phase 4 remainder items and Phases 8–10.

## 8. Step 6 status — policy-enforced operator runtime and claims validation

### 8.1 Completed in this step

- **Runtime execution boundary:** `operator_agent/runtime/` provides an
  injectable, registry-driven `RuntimeRunner` with planning separated from
  execution, existing context recipes/assembly and source precedence,
  existing workflow/checkpoint machinery, existing `ControlPlane` dispatch
  for every consequential action, deterministic fake model/tool providers
  (read-only tools only), structured traces, append-only audit rows, run
  outcomes and per-agent/day cost budgets (INV-COST-1). Both
  `delivery-harness` and `policy-fit-check` run through the same generic
  path. The `policy-fit-check` diagnostic plan is an internal owner-run-only
  artifact that bypasses the control plane because it has no external effect,
  but is still cost-checked and claims-validated; this is documented in
  `docs/RUNTIME_EXECUTION.md`.
- **Policy evaluator:** `operator_agent/policy/` (`RegistryRulePolicy`)
  evaluates explicit rules R-01..R-15 against actual registered owner rule
  metadata and dispatch-time context, failing closed on missing/malformed/
  conflicting/unknown inputs and provider errors. Compliant messages return
  `wait_for_approval` unless an approved follow-up template permits
  `act_and_tell`; orders always require owner approval (R-06). The control
  plane still enforces kill switch, approval binding/expiry/single-use,
  opt-out and idempotency, including races after policy evaluation; a
  blocked opt-out race no longer consumes the owner approval.
- **Claims/evidence index:** `operator_agent/claims/` (`ClaimStore`,
  `claims.sqlite3`) stores versioned claims with mandatory evidence
  references, deterministic source precedence (`registry > owner > memory >
  conversation > untrusted`), supersession/invalidation/expiry, conflict
  detection and traceable decision rows. Validation runs before outbound
  messages and pilot/change orders and rejects unsupported, expired,
  superseded, invalidated, conflicting and scope-mismatched claims. Registry
  seeding is idempotent and invents no evidence; stale price/offer versions
  are rejected by the claims/policy checks.
- **Recovery and scheduler integration:** `RuntimeRunner.recover` reclaims
  expired leases (audited), holds keys for non-running work so paused/
  waiting/denied work is never auto-executed, reconciles unfinished
  control-plane work without resending mail or duplicating orders, verifies
  checkpoints and recovers workflows under workflow-level leases (competing
  workers cannot own the same workflow/step; expired leases are safely
  reclaimed with ownership-change audit events). No background daemon exists;
  recovery is explicitly invoked.
- **Tests:** `tests/test_policy.py` (27), `tests/test_claims.py` (12),
  `tests/test_runtime.py` (42) and `tests/test_workflows.py` extended to 31;
  all prior suites unchanged and green. Assertions inspect persisted SQLite
  state, ledger/order/workflow state, traces, audit, costs and fake external
  call records, including fail-closed recovery for pending/failed/cancelled/
  kill-switch/opt-out work and trace/audit redaction of message content.
- **Docs:** `docs/RUNTIME_EXECUTION.md`, `docs/POLICY_AND_CLAIMS.md`.

### 8.2 Remaining work (not started or partial)

- Trigger handlers (inbound replies, new prospects, owner decisions, pilot
  status, follow-up timers), timer cancellation/state-version checks, event
  dedupe work items, a real scheduler service/daemon and multi-process load
  testing.
- Real model provider/gateway and tool execution (current providers are
  deterministic fakes); live mail/Factory/Sim Hours integration remains
  untested and was not attempted; token counting uses deterministic
  char/byte budgets rather than a tokenizer.
- Owner edit propagation boundaries, richer claim semantic checking over
  arbitrary free text, admin/CLI surfaces and Phases 8–10 (simulated market,
  evals, sales-week run, Final artifacts) remain open and require explicit
  owner authorisation where applicable.

### 8.3 Test-mode and external-service disclosure

Implemented and exercised only against local fakes and synthetic data:
`FakeMailTransport`, `FakeFactoryChannel`, `FakeModelProvider`,
`FakeToolProvider`, `FixedClock` and crash injection. No network call, model
API call, real email, live Factory/Sim Hours channel, credentials, sales-week
simulation or submission was performed.
