"""Policy-layer error types (fail closed)."""

from __future__ import annotations


class PolicyError(RuntimeError):
    """Base class for policy evaluator failures."""


class InvalidPolicyInputError(PolicyError):
    """A policy input (registry rule or action input) is missing or malformed."""


class ConflictingPolicyInputError(PolicyError):
    """Two policy inputs state contradictory facts."""
