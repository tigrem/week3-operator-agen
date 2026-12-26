"""Claims/evidence index error types (fail closed)."""

from __future__ import annotations


class ClaimsError(RuntimeError):
    """Base class for claims index failures."""


class InvalidClaimError(ClaimsError):
    """A claim or evidence input is missing, malformed or unsafe."""


class UnknownClaimError(ClaimsError):
    """A referenced claim id does not exist."""


class ClaimConflictError(ClaimsError):
    """Two active claims state contradictory values at equal precedence."""


class UnsafeClaimContentError(ClaimsError):
    """Claim content contains secret-like or otherwise forbidden values."""
