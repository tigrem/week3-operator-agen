"""Schema-driven owner, product and agent registries."""

from .errors import (
    DuplicateIdentifierError,
    InvalidReferenceError,
    RegistryError,
    SchemaValidationError,
    UnsafeConfigurationError,
)
from .loader import (
    DEFAULT_REGISTRY_DIR,
    AgentConfig,
    OwnerConfig,
    ProductConfig,
    RecipeConfig,
    Registry,
    load_registry,
)
from .schema import SchemaValidator

__all__ = [
    "DEFAULT_REGISTRY_DIR",
    "AgentConfig",
    "DuplicateIdentifierError",
    "InvalidReferenceError",
    "OwnerConfig",
    "ProductConfig",
    "RecipeConfig",
    "Registry",
    "RegistryError",
    "SchemaValidationError",
    "SchemaValidator",
    "UnsafeConfigurationError",
    "load_registry",
]
