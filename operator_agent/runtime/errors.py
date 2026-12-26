"""Runtime-layer error types."""

from __future__ import annotations


class RunError(RuntimeError):
    """Base class for runtime runner failures."""


class UnknownRunError(RunError):
    """A referenced run id does not exist."""


class BudgetExceededError(RunError):
    """A daily cost cap would be exceeded by executing more work."""
