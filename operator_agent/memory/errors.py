"""Memory subsystem errors (all fail closed)."""

from __future__ import annotations


class MemoryErrorBase(ValueError):
    """Base error for rejected memory operations."""

    reason = "memory_error"

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class MemoryValidationError(MemoryErrorBase):
    """A record is malformed or missing required metadata."""

    reason = "invalid_memory_record"


class MemoryScopeError(MemoryErrorBase):
    """A caller tried to read or write outside its owner/product/prospect/agent scope."""

    reason = "memory_scope_violation"


class UnsafeMemoryContentError(MemoryValidationError):
    """Content contains credentials, secrets or forbidden sensitive/raw-trace fields."""

    reason = "unsafe_memory_content"


class DuplicateRecordError(MemoryErrorBase):
    """A record with the same stable record id already exists."""

    reason = "duplicate_record_id"


class RecordUnavailableError(MemoryErrorBase):
    """A record cannot be superseded/updated because it is forgotten, expired or absent."""

    reason = "record_unavailable"


class InvalidMemoryTransition(MemoryErrorBase):
    """A record status transition is not permitted."""

    reason = "invalid_memory_transition"
