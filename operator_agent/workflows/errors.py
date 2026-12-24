"""Fail-closed workflow/checkpoint/scheduler errors."""


class WorkflowError(ValueError):
    reason = "workflow_error"

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class UnknownWorkflowError(WorkflowError):
    reason = "unknown_workflow"


class InvalidWorkflowError(WorkflowError):
    reason = "invalid_workflow"


class WorkflowVersionMismatchError(WorkflowError):
    reason = "workflow_version_mismatch"


class InvalidStateTransitionError(WorkflowError):
    reason = "invalid_state_transition"


class CheckpointIntegrityError(WorkflowError):
    reason = "checkpoint_integrity"


class UnknownStepError(WorkflowError):
    reason = "unknown_step"


class LeaseNotFoundError(WorkflowError):
    reason = "lease_not_found"


class LeaseExpiredError(WorkflowError):
    reason = "lease_expired"


class NotOwnerError(WorkflowError):
    reason = "not_owner"
