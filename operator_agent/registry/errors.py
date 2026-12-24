"""Registry validation errors."""

from __future__ import annotations


class RegistryError(ValueError):
    """Base class for fail-closed registry loading errors."""


class SchemaValidationError(RegistryError):
    """An entry did not satisfy its JSON schema subset."""


class DuplicateIdentifierError(RegistryError):
    """Two entries in one registry share an id."""


class InvalidReferenceError(RegistryError):
    """An entry references an owner, product, agent, claim or base that is absent."""


class UnsafeConfigurationError(RegistryError):
    """An entry is syntactically valid but violates a safety policy."""
