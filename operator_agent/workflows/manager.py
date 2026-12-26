"""Workflow manager: advance, resume, pause, cancel and lease handling."""

from __future__ import annotations

from typing import Any, Mapping

from .errors import InvalidWorkflowError, NotOwnerError, UnknownStepError
from .store import WorkflowStore

_TERMINAL = frozenset({"completed", "failed", "cancelled"})


def _idempotency_key(workflow_id: str, step_id: str) -> str:
    return f"wf-{workflow_id}-{step_id}"


class _CrashHookTriggered(Exception):
    def __init__(self, workflow_id: str, phase: str) -> None:
        super().__init__(f"crash hook at {phase} for {workflow_id!r}")
        self.workflow_id = workflow_id
        self.phase = phase


class WorkflowManager:
    """Durable workflow execution on top of :class:`WorkflowStore`.

    Internal steps are deterministic and complete immediately when
    advanced. External steps move the workflow to ``waiting_external`` and
    wait for reconciliation against the control-plane ledger (the manager
    never calls mail transport or Factory submission directly). Approval
    steps move the workflow to ``waiting_approval`` until an approval is
    recorded.
    """

    def __init__(
        self,
        store: WorkflowStore,
        *,
        clock=None,
        control_plane_store=None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._control_plane_store = control_plane_store

    # ------------------------------------------------------------- lifecycle

    def create(
        self,
        workflow_id: str,
        *,
        type: str,
        version: str,
        product_id: str,
        owner_id: str,
        correlation_id: str,
        steps: list[Mapping[str, Any]],
    ) -> dict[str, Any]:
        return self._store.create_workflow(
            workflow_id,
            type=type,
            version=version,
            product_id=product_id,
            owner_id=owner_id,
            correlation_id=correlation_id,
            steps=steps,
        )

    def get(self, workflow_id: str) -> dict[str, Any]:
        return self._store.get_workflow(workflow_id)

    def verify_version(self, workflow_id: str, version: str) -> dict[str, Any]:
        return self._store.verify_version(workflow_id, version)

    # -------------------------------------------------------------- execution

    def advance(self, workflow_id: str, *, crash_hook=None) -> dict[str, Any]:
        workflow = self._store.get_workflow(workflow_id)
        if workflow["state"] == "pending":
            workflow = self._store.transition(
                workflow_id, "running", actor_id=self._owner_of(workflow), reason="start"
            )
        step = self._next_pending_step(workflow_id)
        if step is None:
            if workflow["state"] in ("waiting_external", "waiting_approval"):
                return workflow
            return self._finish(workflow_id)
        self._store.set_step_status(workflow_id, step["step_id"], "running", attempts=1)
        if crash_hook is not None and crash_hook(workflow_id, "before_step"):
            raise _CrashHookTriggered(workflow_id, "before_step")
        if step["kind"] == "internal":
            result = {"status": "completed", "attempts": 1}
            self._store.set_step_status(
                workflow_id, step["step_id"], "completed", result=result
            )
            if crash_hook is not None and crash_hook(workflow_id, "after_step_success"):
                raise _CrashHookTriggered(workflow_id, "after_step_success")
            self._save_checkpoint(workflow_id, step["step_id"])
            return self._store.get_workflow(workflow_id)
        if step["kind"] == "external":
            self._store.transition(
                workflow_id,
                "waiting_external",
                actor_id=self._owner_of(workflow),
                reason=f"external step {step['step_id']}",
            )
            return self._store.get_workflow(workflow_id)
        if step["kind"] == "approval":
            self._store.transition(
                workflow_id,
                "waiting_approval",
                actor_id=self._owner_of(workflow),
                reason=f"approval step {step['step_id']}",
            )
            return self._store.get_workflow(workflow_id)
        raise InvalidWorkflowError(f"step {step['step_id']!r} has unknown kind")

    def resume(
        self,
        workflow_id: str,
        actor_id: str | None = None,
        *,
        crash_hook=None,
    ) -> dict[str, Any]:
        """Resume a paused/waiting workflow.

        With ``actor_id`` (the owner-driven API) the owner check is
        enforced and the workflow transitions to ``running`` without
        advancing, matching the Step 5 contract. Without ``actor_id`` the
        internal resume path transitions and advances from the last
        checkpoint.
        """

        workflow = self._store.get_workflow(workflow_id)
        if actor_id is not None and actor_id != workflow["owner_id"]:
            raise NotOwnerError(f"only owner {workflow['owner_id']!r} may resume")
        if actor_id is not None:
            if workflow["state"] not in ("paused", "waiting_external", "waiting_approval"):
                raise InvalidWorkflowError(f"workflow {workflow_id!r} is not resumable")
            return self._store.transition(
                workflow_id, "running", actor_id=actor_id, reason="owner resume"
            )
        state = workflow["state"]
        if state in ("paused", "waiting_external", "waiting_approval"):
            self._store.transition(
                workflow_id,
                "running",
                actor_id=self._owner_of(workflow),
                reason="resume",
            )
        return self.advance(workflow_id, crash_hook=crash_hook)

    def reconcile_external(self, workflow_id: str) -> dict[str, Any]:
        """Reconcile an external step against the control-plane ledger.

        The step spec may carry the real control-plane idempotency key
        (``idempotency_key``) so reconciliation matches the exact ledger
        row for the business action, not a derived workflow key. Never
        resends: uncertain, failed or missing external actions fail the
        step; an action still in intent/in_flight stays waiting.
        """
        workflow = self._store.get_workflow(workflow_id)
        step = self._next_running_step(workflow_id)
        if step is None or step["kind"] != "external":
            return workflow
        spec_key = step.get("spec", {}).get("idempotency_key")
        key = spec_key if spec_key else _idempotency_key(workflow_id, step["step_id"])
        if self._control_plane_store is None:
            raise InvalidWorkflowError("control plane store is not configured")
        rows = self._control_plane_store.list_ledger()
        row = next((r for r in rows if r.get("idempotency_key") == key), None)
        if row is None:
            # Crash before the control plane recorded an intent (or the
            # action was blocked/never existed). Fail closed: no resend.
            self._store.set_step_status(
                workflow_id,
                step["step_id"],
                "failed",
                result={
                    "status": "failed",
                    "reason": "external_not_found",
                    "idempotency_key": key,
                },
                attempts=1,
            )
            workflow = self._store.get_workflow(workflow_id)
            if workflow["state"] not in _TERMINAL:
                self._store.transition(
                    workflow_id,
                    "failed",
                    actor_id=self._owner_of(workflow),
                    reason=f"external action {key!r} not found in control plane",
                )
            self._audit_recovery(
                workflow_id,
                "recovery_blocked",
                {
                    "step_id": step["step_id"],
                    "idempotency_key": key,
                    "reason": "external_not_found",
                    "resend": False,
                },
            )
            return self._store.get_workflow(workflow_id)
        if row["state"] == "confirmed":
            self._store.set_step_status(
                workflow_id,
                step["step_id"],
                "completed",
                result={
                    "status": "completed",
                    "external_ref": row["external_ref"],
                    "idempotency_key": key,
                },
                attempts=1,
            )
            self._save_checkpoint(workflow_id, step["step_id"])
            self._audit_recovery(
                workflow_id,
                "external_reconciled",
                {"step_id": step["step_id"], "idempotency_key": key, "outcome": "confirmed"},
            )
            workflow = self._store.get_workflow(workflow_id)
            if workflow["state"] == "waiting_external":
                self._store.transition(
                    workflow_id,
                    "running",
                    actor_id=self._owner_of(workflow),
                    reason="external reconciled",
                )
            return self._drain(workflow_id)
        if row["state"] in ("failed", "uncertain"):
            self._store.set_step_status(
                workflow_id,
                step["step_id"],
                "failed",
                result={
                    "status": "failed",
                    "external_state": row["state"],
                    "idempotency_key": key,
                },
                attempts=1,
            )
            workflow = self._store.get_workflow(workflow_id)
            if workflow["state"] not in _TERMINAL:
                self._store.transition(
                    workflow_id,
                    "failed",
                    actor_id=self._owner_of(workflow),
                    reason=f"external action {key!r} did not complete",
                )
            self._audit_recovery(
                workflow_id,
                "external_reconciled",
                {
                    "step_id": step["step_id"],
                    "idempotency_key": key,
                    "outcome": row["state"],
                    "resend": False,
                },
            )
            return self._store.get_workflow(workflow_id)
        # intent / in_flight: leave the step leased/waiting; never resend.
        self._audit_recovery(
            workflow_id,
            "external_pending",
            {
                "step_id": step["step_id"],
                "idempotency_key": key,
                "outcome": row["state"],
                "resend": False,
            },
        )
        return self._store.get_workflow(workflow_id)

    def recover_workflow(self, workflow_id: str) -> dict[str, Any]:
        """Recover an interrupted workflow from its latest valid checkpoint.

        Verifies checkpoint integrity first, then reconciles any running
        external step against the control-plane ledger. Internal steps
        interrupted before completion are deterministic and re-run; paused
        and waiting-approval workflows are left blocked for the owner.
        No completed step is ever re-run and no external effect is resent.
        """

        workflow = self._store.get_workflow(workflow_id)
        if workflow["state"] in _TERMINAL:
            return workflow
        # Integrity-check every stored checkpoint before acting.
        checkpoints = self._store.list_checkpoints(workflow_id)
        for checkpoint in checkpoints:
            self._store.get_checkpoint(workflow_id, checkpoint["seq"])
        if workflow["state"] == "pending":
            self._audit_recovery(
                workflow_id, "recovery_started", {"state": "pending", "action": "none"}
            )
            return workflow
        self._audit_recovery(
            workflow_id,
            "recovery_started",
            {
                "state": workflow["state"],
                "checkpoints_verified": len(checkpoints),
            },
        )
        running = self._next_running_step(workflow_id)
        if running is not None and running["kind"] == "external":
            result = self.reconcile_external(workflow_id)
            self._audit_recovery(
                workflow_id, "recovery_completed", {"state": result["state"]}
            )
            return result
        if workflow["state"] in ("waiting_external",):
            result = self.reconcile_external(workflow_id)
            self._audit_recovery(
                workflow_id, "recovery_completed", {"state": result["state"]}
            )
            return result
        if workflow["state"] in ("waiting_approval", "paused"):
            self._audit_recovery(
                workflow_id,
                "recovery_blocked",
                {"state": workflow["state"], "resend": False},
            )
            return workflow
        if running is not None and running["kind"] == "internal":
            # Deterministic internal step interrupted before completion:
            # finish it once, checkpoint, then continue with pending steps.
            self._store.set_step_status(
                workflow_id,
                running["step_id"],
                "completed",
                result={"status": "completed", "recovered": True},
                attempts=max(int(running.get("attempts") or 0), 1),
            )
            self._save_checkpoint(workflow_id, running["step_id"])
            self._audit_recovery(
                workflow_id,
                "internal_step_recovered",
                {"step_id": running["step_id"]},
            )
        if running is not None and running["kind"] == "approval":
            self._audit_recovery(
                workflow_id,
                "recovery_blocked",
                {"state": workflow["state"], "reason": "approval_pending"},
            )
            return self._store.get_workflow(workflow_id)
        # running with no external step in flight: continue from the next
        # pending step (the completed prefix is never re-executed).
        result = self._drain(workflow_id)
        self._audit_recovery(
            workflow_id,
            "recovery_completed",
            {"state": result["state"]},
        )
        return result

    def block_workflow(
        self, workflow_id: str, step_id: str, reason: str
    ) -> dict[str, Any]:
        """Fail a workflow and its current step without external re-execution."""

        if not isinstance(reason, str) or not reason.strip():
            raise InvalidWorkflowError("blocked reason must be a non-empty string")
        workflow = self._store.get_workflow(workflow_id)
        if workflow["state"] in _TERMINAL:
            return workflow
        step = self._store.get_step(workflow_id, step_id)
        if step["status"] == "pending":
            self._store.set_step_status(workflow_id, step_id, "running", attempts=1)
        if step["status"] in ("pending", "running"):
            self._store.set_step_status(
                workflow_id,
                step_id,
                "failed",
                result={"status": "failed", "reason": reason, "resend": False},
                attempts=max(int(step.get("attempts") or 0), 1),
            )
        workflow = self._store.get_workflow(workflow_id)
        if workflow["state"] not in _TERMINAL:
            self._store.transition(
                workflow_id,
                "failed",
                actor_id=self._owner_of(workflow),
                reason=reason,
            )
        self._audit_recovery(
            workflow_id,
            "work_blocked",
            {"step_id": step_id, "reason": reason, "resend": False},
        )
        return self._store.get_workflow(workflow_id)

    def _audit_recovery(self, workflow_id: str, event: str, details: Mapping[str, Any]) -> None:
        record_audit = getattr(self._store, "record_audit", None)
        if callable(record_audit):
            record_audit(
                workflow_id=workflow_id,
                event=event,
                record_id=workflow_id,
                details=dict(details),
            )

    def record_approval(
        self, workflow_id: str, step_id: str, approval_id: str
    ) -> dict[str, Any]:
        step = self._store.get_step(workflow_id, step_id)
        if step["kind"] != "approval":
            raise InvalidWorkflowError(f"step {step_id!r} is not an approval step")
        if step["status"] not in ("running",):
            raise InvalidWorkflowError(f"approval step {step_id!r} is not running")
        self._store.set_step_status(
            workflow_id,
            step_id,
            "completed",
            result={"status": "completed", "approval_id": approval_id},
            attempts=1,
        )
        self._save_checkpoint(workflow_id, step_id)
        workflow = self._store.get_workflow(workflow_id)
        if workflow["state"] == "waiting_approval":
            self._store.transition(
                workflow_id, "running", actor_id=self._owner_of(workflow),
                reason="approval recorded",
            )
        return self.advance(workflow_id)

    # -------------------------------------------------------------- lifecycle ops

    def pause(self, workflow_id: str, actor_id: str) -> dict[str, Any]:
        workflow = self._store.get_workflow(workflow_id)
        if actor_id != workflow["owner_id"]:
            raise NotOwnerError(f"only owner {workflow['owner_id']!r} may pause")
        if workflow["state"] in _TERMINAL:
            raise InvalidWorkflowError(f"workflow {workflow_id!r} is terminal")
        return self._store.transition(
            workflow_id, "paused", actor_id=actor_id, reason="owner pause"
        )

    def cancel(self, workflow_id: str, actor_id: str, reason: str) -> dict[str, Any]:
        workflow = self._store.get_workflow(workflow_id)
        if actor_id != workflow["owner_id"]:
            raise NotOwnerError(f"only owner {workflow['owner_id']!r} may cancel")
        if workflow["state"] in _TERMINAL:
            raise InvalidWorkflowError(f"workflow {workflow_id!r} is terminal")
        return self._store.transition(
            workflow_id, "cancelled", actor_id=actor_id, reason=reason or "cancelled"
        )

    def fail_workflow(self, workflow_id: str, step_id: str, reason: str) -> dict[str, Any]:
        step = self._store.get_step(workflow_id, step_id)
        if step["status"] not in ("running",):
            raise InvalidWorkflowError(f"step {step_id!r} cannot fail")
        self._store.set_step_status(
            workflow_id,
            step_id,
            "failed",
            result={"status": "failed", "reason": reason},
            attempts=1,
        )
        return self._store.transition(
            workflow_id, "failed", actor_id="owner", reason=reason
        )

    # --------------------------------------------------------------- internals

    def _owner_of(self, workflow: Mapping[str, Any]) -> str:
        return workflow["owner_id"]

    def _next_pending_step(self, workflow_id: str) -> dict[str, Any] | None:
        for step in self._store.list_steps(workflow_id):
            if step["status"] == "pending":
                return step
        return None

    def _next_running_step(self, workflow_id: str) -> dict[str, Any] | None:
        for step in self._store.list_steps(workflow_id):
            if step["status"] == "running":
                return step
        return None

    def _save_checkpoint(self, workflow_id: str, step_id: str) -> None:
        workflow = self._store.get_workflow(workflow_id)
        completed = [
            step["step_id"]
            for step in self._store.list_steps(workflow_id)
            if step["status"] == "completed"
        ]
        seq = len(self._store.list_checkpoints(workflow_id)) + 1
        self._store.save_checkpoint(
            workflow_id,
            seq,
            step_id,
            {
                "workflow_id": workflow_id,
                "state": workflow["state"],
                "completed_steps": completed,
                "correlation_id": workflow["correlation_id"],
            },
        )

    def _finish(self, workflow_id: str) -> dict[str, Any]:
        workflow = self._store.get_workflow(workflow_id)
        if any(step["status"] != "completed" for step in workflow["steps"]):
            raise InvalidWorkflowError(f"workflow {workflow_id!r} has unfinished steps")
        self._store.transition(
            workflow_id,
            "completed",
            actor_id=self._owner_of(workflow),
            reason="all steps completed",
        )
        return self._store.get_workflow(workflow_id)

    def _drain(self, workflow_id: str) -> dict[str, Any]:
        """Advance deterministic pending steps until blocked or terminal.

        Used after reconciling an external action or recovering an
        interrupted workflow. Never re-executes a completed step and stops
        at the next external/approval wait.
        """

        for _ in range(256):
            workflow = self._store.get_workflow(workflow_id)
            if workflow["state"] in _TERMINAL:
                return workflow
            if workflow["state"] not in ("pending", "running"):
                return workflow
            if self._next_pending_step(workflow_id) is None:
                if all(step["status"] == "completed" for step in workflow["steps"]):
                    return self._finish(workflow_id)
                return workflow
            self.advance(workflow_id)
        return self._store.get_workflow(workflow_id)
