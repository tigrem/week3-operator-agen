# Runtime Execution — policy-enforced operator runtime (Step 6)

Status: Step 6 implementation (test mode only). This document describes the
implemented runtime execution boundary, recovery and scheduler behaviour. It
is not a claim of live model, mail or Factory integration: every external
boundary is a deterministic fake and no network or paid API call is made.

Related docs: `docs/CONTROL_PLANE_CONTRACT.md`,
`docs/POLICY_AND_CLAIMS.md`, `docs/STEP5_WORKFLOWS.md`,
`docs/IMPLEMENTATION_PLAN.md`.

## 1. Module layout

- `operator_agent/runtime/__init__.py` — public exports (`RuntimeRunner`,
  `RunResult`, `RuntimeStore`, error types).
- `operator_agent/runtime/runner.py` — injectable `RuntimeRunner`:
  registry-driven planning, deterministic model draft, claims validation,
  policy context construction, durable workflow creation/advance, control
  plane dispatch and recovery orchestration.
- `operator_agent/runtime/store.py` — SQLite store (`runtime.sqlite3`, schema
  version 1, WAL, `synchronous=FULL`, busy timeout). Tables:
  `runtime_runs`, `runtime_trace`, `runtime_costs`, `runtime_audit`.
- `operator_agent/runtime/providers.py` — deterministic test providers:
  `FakeModelProvider` (structured draft from task facts, optional simulated
  cost/failure) and `FakeToolProvider` (read-only registry tools:
  `read_product`, `read_offer`, `read_claims`, `read_owner_rules`; any
  consequential or unknown tool is rejected with `ProviderError`).
- `operator_agent/runtime/errors.py` — `RunError`, `UnknownRunError`,
  `BudgetExceededError`.
- Reused existing components: `operator_agent.control_plane.ControlPlane`
  (all consequential dispatch), `operator_agent.workflows` (durable
  workflows, steps, checkpoints, leases and recovery), `operator_agent.claims`
  (durable claims/evidence index), `operator_agent.policy`
  (`RegistryRulePolicy`), `operator_agent.context` (recipe-driven context
  assembly) and `operator_agent.executor.SharedExecutor` (product capability
  plan; no product-specific branches).

## 2. Injectable runner

`RuntimeRunner` takes explicit dependencies:

- `registry` — validated owner, product, agent and recipe records;
- `clock` — callable returning a timezone-aware `datetime`;
- `control_plane` — the existing dispatch boundary;
- `runtime_store`, `workflow_store` (+ optional `workflow_manager`);
- `claim_store` — durable claims/evidence store; the runner seeds registry
  claims on construction if the store is empty;
- optional `context_assembler` / `memory_store`;
- optional `model_provider` / `tool_provider` (defaults to the deterministic
  fakes).

No dependency opens a network connection, starts a background thread/daemon
or reads real credentials. All state is local SQLite under a caller-supplied
`state_dir`; tests use temporary directories and a `FixedClock`.

## 3. Planning separate from execution

`runner.plan(...)` is side-effect free with respect to external and durable
state. It:

1. resolves the product and agent from the registry (rejecting unknown,
   non-live products or unknown/inactive agents);
2. builds a capability plan through the shared `SharedExecutor` for product
   delivery capabilities (`pilot_order`, `change_order`, `diagnostic_plan`);
   message capabilities (`first_touch`, `follow_up`, `send_message`) are
   agent skills planned from the agent's context recipe via the existing
   `ContextAssembler` and registry offer/claims;
3. reports the current offer version/price, claim ids, context manifest
   (recipe id, content hash, source record ids, exclusions/missing sources),
   workflow shape, approval requirement and test-mode flag;
4. calls neither the model provider, tool provider, mail transport, Factory
   channel nor any durable workflow/runtime/claims decision writer.

`runner.run(...)` performs the same planning plus the execution sequence:

1. validate input shapes (`RunError` on malformed inputs/context);
2. create the durable runtime run and emit `run_started`;
3. precheck kill switch, step cost and model simulated cost against the
   lower of the agent daily cap and owner per-agent cap; block/audit any
   over-cap step before a model or external call (INV-COST-1);
4. invoke the deterministic model provider to produce/confirm drafts (an
   explicit caller-provided `subject`/`body` wins over the draft so an
   approval bound to those exact fields stays valid); a provider error is a
   blocked `model_error` with no workflow or external effect;
5. validate the selected claims against the durable claims index for the
   action/target; unsupported, expired, superseded, invalidated, conflicting
   or scope-mismatched claims block with `claims_invalid` before any
   workflow creation, approval use or external intent;
6. build the policy context from registry/context/ledger/claims facts and
   merge any explicit context (conflicting keys fail closed);
7. create the durable workflow (`prepare`, `act` external with the real
   control-plane idempotency key, `record`) and advance deterministic
   internal steps, saving checkpoints;
8. charge the simulated cost, then execute through the control plane
   (message or order) or, for `diagnostic_plan`, complete the internal-only
   workflow;
9. reconcile the workflow outcome against the control-plane ledger and
   finish the runtime run with structured trace, audit rows, outcome and
   workflow state.

All consequential actions (outbound messages, pilot/change orders) go through
`ControlPlane.dispatch_message` / `ControlPlane.submit_pilot_order`. The
runner never calls a mail transport or Factory channel directly.

### Diagnostic path

`diagnostic_plan` for `policy-fit-check` is an internal, owner-run-only
planning artifact (`prepare_checklist` / `owner_review`) with no outbound
message and no Factory order. It is still cost-checked and claims-validated
through the same runner/store path, and it is deliberately documented as
bypassing the control-plane dispatch boundary because there is no
consequential external action. It is not used to send messages; the
`policy-fit-check` message capability still goes through `send_message` and
policy (`R-13` allows an owner-run written diagnostic, not a pilot order).

### Both products on one generic path

`delivery-harness` (message and `pilot_order`/`change_order`) and
`policy-fit-check` (message and `diagnostic_plan`) execute through the same
`RuntimeRunner.run`/`plan` methods with no product-specific branch in the
runner. Product differences come from registry entries: capabilities,
delivery channel/operations, offer versions/prices, claims and agent recipes.
A product with no compatible capability is rejected by the shared executor
or returns `unsupported_capability`.

## 4. State, traces, audit and cost

- `runtime_runs` records run id, agent/product/owner/version, workflow id,
  correlation id, registry hash, status (`running`, `completed`, `blocked`,
  `failed`, `recovered`) and reason.
- `runtime_trace` is append-only per run with monotonically increasing
  sequence numbers. Events include `run_started`, `tool_read_completed`,
  `plan_completed`, `model_draft_completed`, `claims_validated` /
  `claims_blocked`, `workflow_created`, `message_intent_prepared` /
  `order_intent_prepared`, `message_outcome` / `order_outcome`,
  `control_plane_outcome`, `kill_switch_blocked`, `budget_blocked`,
  `model_failed`, `workflow_completed`, `diagnostic_outcome` and
  recovery-related events. Trace details contain ids, versions, hashes,
  reasons and costs, never message bodies or secrets.
- `runtime_audit` is append-only and records run lifecycle events
  (`run_completed`, `run_blocked`, `run_failed`, recovery/reconciliation,
  lease reclamation, skipped recovery) with correlation ids.
- `runtime_costs` records simulated USD cost per agent/day/run. The total is
  checked before model/external execution and after the model returns its
  simulated cost; invalid or negative costs raise `RunError`.
- Execution outcomes are explicit dictionaries (`action`, `status`, `reason`,
  `idempotency_key`, `external_ref`/`order_id`, `replayed`, `live`).

## 5. Recovery and scheduler semantics

`RuntimeRunner.recover(worker_id=...)` is an explicitly invoked recovery pass
(no background daemon). It is idempotent and safe to call repeatedly or after
process restart with fresh store/control-plane instances.

1. **Expired lease reclamation.** `WorkflowStore.reclaim_expired_leases()`
   marks leases past `lease_until` as `expired` and records
   `lease_expired` audit events (`reason=lease_ttl_elapsed`,
   `ownership_change=true`); the runtime store records `leases_reclaimed`.
2. **Held keys for non-active work.** For every workflow whose state is not
   `running` or `waiting_external` (for example `paused`,
   `waiting_approval`, `pending`, `failed`, `cancelled`), its external
   step idempotency keys are excluded from control-plane recovery. Denied or
   owner-held work can therefore never be auto-executed on restart.
3. **Control-plane reconciliation.** `ControlPlane.recover_in_flight` is
   called with the held key set (when supported by the injected control
   plane; custom fakes may ignore the keyword). It re-evaluates the policy
   gate and approval/opt-out rules for unfinished ledger rows. Mail rows
   still `in_flight` become `uncertain` (`in_flight_unconfirmed`) and are
   never resent; intents without required approval fail closed
   (`approval_required`); orders reconcile via `order_status` and never
   duplicate a submitted order.
4. **Workflow recovery.** For each non-terminal workflow, the runner claims
   a workflow-level lease (`claim_lease`). A live lease held by another
   worker on any step of that workflow makes the claim fail, is audited as
   `workflow_recovery_skipped` (`reason=lease_not_acquired`), and the
   workflow is left untouched. The claim and expired-lease reclamation use
   `BEGIN IMMEDIATE` so competing workers cannot both own the same step.
   `WorkflowManager.recover_workflow` verifies every stored checkpoint
   integrity hash, reconciles a running/waiting external step against the
   exact ledger row using the step spec's `idempotency_key` (never
   resending), completes confirmed steps, fails failed/uncertain/missing
   rows closed, re-runs an interrupted deterministic internal step with
   `recovered: true`, leaves paused/approval-pending work blocked with
   `recovery_blocked` audit rows, and drains pending internal steps. The
   lease is released in a `finally` block.
5. **Run reconciliation.** Running runtime runs whose workflow recovery
   completed/failed are marked `recovered` with reason
   `workflow_<state>`. Audit rows record `workflow_recovered`,
   `workflow_recovery_failed`, `control_plane_recovery` and
   `leases_reclaimed`.

### Crash boundaries exercised by tests

- **Message crash after transport accept:** ledger `in_flight`, workflow
  `waiting_external`, run `running`. Recovery marks the ledger `uncertain`,
  fails the step/workflow and never sends a second message.
- **Order crash after accept:** `order_status` confirms the existing order;
  no resubmission; ledger becomes `confirmed`.
- **Order crash before accept:** status is unknown; recovery retries once
  with the same deterministic order id and confirms exactly one submitted
  order.
- **Blocked/unapproved message intent:** recovery fails the ledger row with
  `approval_required` and does not send.
- **Paused/waiting-approval workflows:** their queued keys are held and the
  workflows are not auto-advanced.
- **Pending/failed/cancelled workflows:** their queued keys are held too, the
  ledger rows stay `intent`, terminal workflows are skipped entirely, and no
  step status changes on recovery.
- **Kill switch engaged before recovery:** the unfinished intent fails with
  `kill_switch_active`, the row moves `intent` → `failed`, and no transport
  call occurs.
- **Person opted out before recovery:** recovery re-evaluates policy, R-02
  returns `never`, the intent fails with `policy_never`, and nothing is sent.

## 6. Tests and evidence

- `tests/test_runtime.py` (42 tests): planning separation both products,
  one generic runner for message/order/diagnostic, approval binding/expiry/
  reuse, policy and claim blocks, cost caps, opt-out and kill-switch races,
  crash recovery at safe and ambiguous boundaries, no duplicate effects
  after restart, held pending/paused/waiting/failed/cancelled work,
  kill-switch and opt-out fail-closed recovery, lease competition/
  reclamation, and runtime trace/audit redaction of message subject, body
  and secret values (asserted against the persisted SQLite rows, with a
  positive control proving the content exists at the boundary and ledger).
  Assertions inspect persisted SQLite rows, ledger/order/workflow state,
  transport/factory calls, traces, audit and costs.
- `tests/test_policy.py` (27 tests): explicit R-01..R-15 allow/deny/missing
  input coverage and policy fail-closed metadata/provider tests.
- `tests/test_claims.py` (12 tests): claims lifecycle, evidence, precedence,
  conflicts, supersession, invalidation, expiry, scope and decisions.
- `tests/test_workflows.py` (31 tests): adds lease ownership, expiry and
  reclaim audits, workflow-level lease exclusivity, missing-ledger recovery
  blocking and paused/waiting-approval recovery.

## 7. Implemented vs incomplete; simulated vs untested real services

Implemented in Step 6:

- injectable registry-driven runtime runner, planning vs execution split;
- explicit `RegistryRulePolicy` over the actual owner rules R-01..R-15
  (see `docs/POLICY_AND_CLAIMS.md`);
- durable claims/evidence index with validation before outbound messages
  and orders;
- workflow-level leases, expired reclamation, checkpoint recovery,
  control-plane reconciliation without duplicate effects;
- structured runtime traces, audit rows, cost budgets and deterministic
  providers;
- docs and tests listed above.

Incomplete / not implemented:

- no real model provider/gateway, live mail transport, live Factory/Sim
  Hours channel, tokenizer-based token accounting, or LLM-based drafting;
- no background scheduler/daemon, trigger handlers for inbound replies,
  follow-up timers or event-dedupe queues; recovery is invoked explicitly;
- no CLI/admin UI for owner approvals/kill switch beyond the Python seam;
- no multi-process stress/load test beyond SQLite `BEGIN IMMEDIATE` and
  competing-worker unit tests;
- diagnostic plan is an internal owner-run artifact and does not exercise
  the control plane.

Simulated vs untested:

- mail, Factory contracts/orders, model and tool calls are deterministic
  fakes (`FakeMailTransport`, `FakeFactoryChannel`, `FakeModelProvider`,
  `FakeToolProvider`) with fixed clocks and crash injection;
- no live service or real network call was attempted or validated. Live
  mail, Factory/Sim Hours contract compatibility, real model cost/quality
  and real-world concurrency remain untested by design.
