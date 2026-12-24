# Step 5 workflows — durable checkpoints and resumable execution

Status: Step 5 implementation (test mode only). This document describes the
implemented workflow layer; it is not an end-to-end agent capability claim.

Baseline: Step 4 commit `88d5fab9396e905f47d2c0f446d5e74575889bca`.

Related docs: `docs/CONTROL_PLANE_CONTRACT.md`, `docs/MEMORY_AND_CONTEXT.md`.

## 1. Module layout

- `operator_agent/workflows/store.py` — SQLite store (`workflows.sqlite3`,
  schema version 1, WAL, `synchronous=FULL`). Tables: `workflow_runs`,
  `workflow_steps`, `checkpoints`, `workflow_leases`, `workflow_audit`.
- `operator_agent/workflows/manager.py` — `WorkflowManager` driving
  advance/resume/pause/cancel, step completion, checkpoint saving and
  external reconciliation.
- `operator_agent/workflows/errors.py` — fail-closed error types with
  reason codes.

## 2. Workflow model

A workflow has a stable `workflow_id`, `type`, semver `version`,
product/owner scope (`product_id`, `owner_id`), `correlation_id`, and an
ordered list of steps. Each step has an id, a kind (`internal`, `external`
or `approval`) and a spec. Invalid definitions (bad kind, duplicate ids,
empty step list) are rejected.

Step statuses: `pending -> running -> completed | failed`.
Attempts are counted per step; a completed step is never re-run.

## 3. Workflow states and transitions

States: `pending`, `running`, `waiting_external`, `waiting_approval`,
`paused`, `completed`, `failed`, `cancelled`.

Permitted transitions (guarded; anything else raises
`InvalidWorkflowError`):

```text
pending   -> running | paused | cancelled
running   -> waiting_external | waiting_approval | paused | failed | completed
waiting_external -> running | failed | cancelled
waiting_approval -> running | failed | cancelled
paused    -> running | cancelled
completed / failed / cancelled are terminal
```

`completed` requires a reason (all steps completed). Owner-authorized
`pause`, `resume` and `cancel` are enforced by `WorkflowManager`
(`NotOwnerError` otherwise).

## 4. Checkpoints

After each successfully completed internal or reconciled external step,
a checkpoint is saved: `seq`, `step_id`, payload (workflow id, state,
completed step ids, correlation id). The payload's SHA-256 integrity hash
is stored. `get_checkpoint` verifies integrity; tampered or missing
checkpoints raise `CheckpointIntegrityError`. Checkpoints are metadata
only: they reference step/record ids and never copy private content.

## 5. Crash injection and resume

`WorkflowManager.advance(..., crash_hook=...)` accepts an injectable hook
called as `crash_hook(workflow_id, phase)` for phases
`before_step` and `after_step_success`. A truthy return raises
`_CrashHookTriggered`, simulating a crash. After a crash:
- a step that reached `running` but not `completed` is retried on the
  next advance (attempts increase);
- a step already `completed` is never re-run;
- the checkpoint for a completed step is only written after the
  `after_step_success` hook, so a crash before the checkpoint leaves the
  step completed without a checkpoint (documented behavior; the step is
  not duplicated on resume).

## 6. External steps and approval waits

- An `external` step moves the workflow to `waiting_external`; the step
  stays `running`. `reconcile_external(workflow_id)` looks up the
  control-plane ledger row by the deterministic idempotency key
  `wf-<workflow_id>-<step_id>`. `confirmed` completes the step (and
  saves a checkpoint); `failed` or `uncertain` fails the step and the
  workflow. Uncertain mail is never automatically resent; the action is
  reconciled only.
- An `approval` step moves the workflow to `waiting_approval`; the step
  stays `running` until `record_approval(workflow_id, step_id, approval_id)`
  records the approval, after which the workflow continues.

## 7. Scheduler leases and heartbeat

`WorkflowStore` provides lease operations: `claim_lease`, `heartbeat`,
`release_lease`, `list_leases`, `reclaim_expired_leases`. Leases are
claimed for a pending step of a non-terminal workflow; only non-expired
leases block a new claim. Heartbeat extends `lease_until`. Expired
leases can be reclaimed. Deterministic clocks are injectable.

## 8. Known limitations

- No real worker/scheduler daemon; leases are claimed explicitly.
- Only internal/external/approval step kinds are modeled; external steps
  are reconciled against the control-plane ledger, not dispatched by
  the workflow code.
- Checkpoint integrity protects the stored payload; it does not
  cryptographic-proof the source of truth.
- Trigger handlers, recovery worker and single-writer lease enforcement
  beyond lease expiry remain open (Phase 4 remainder).
