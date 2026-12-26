"""Fail-closed context assembly errors."""

from __future__ import annotations


class ContextAssemblyError(ValueError):
    """Base error for rejected context assembly."""

    reason = "context_assembly_error"

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class UnknownAgentError(ContextAssemblyError):
    reason = "unknown_agent"


class InvalidRequestError(ContextAssemblyError):
    reason = "invalid_context_request"


class InvalidRecipeError(ContextAssemblyError):
    reason = "invalid_context_recipe"


class UnsafeScopeError(ContextAssemblyError):
    reason = "unsafe_context_scope"


class MissingEvidenceError(ContextAssemblyError):
    reason = "missing_evidence"
