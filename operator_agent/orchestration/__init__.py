"""LangGraph orchestration layer for the operator workflow.

Public surface:

* :class:`OperatorOrchestrator` -- durable LangGraph runner with SQLite
  checkpoints, owner-approval interrupts/resume, bounded retries and
  idempotent replay.
* :class:`OperatorGraphState` -- typed graph state.
* :class:`OrchestrationError` -- fail-closed orchestration error.

The orchestration layer wraps the existing registry-driven executor,
runtime runner, control plane, policy engine and stores; it does not
replace them.
"""

from .graph import (
    DECISION_APPROVE,
    DECISION_REFUSE,
    OperatorGraphState,
    OperatorOrchestrator,
    OrchestrationError,
)

__all__ = [
    "DECISION_APPROVE",
    "DECISION_REFUSE",
    "OperatorGraphState",
    "OperatorOrchestrator",
    "OrchestrationError",
]
