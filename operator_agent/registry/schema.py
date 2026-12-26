"""A small stdlib validator for the JSON-schema subset used by registries.

Supported schema keywords are listed in ``SUPPORTED_KEYWORDS``. Unknown
keywords in a schema definition are rejected rather than ignored, so a typo
cannot silently weaken validation. Cross-field and cross-record rules live in
``loader.py``.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from .errors import SchemaValidationError

_TYPE_NAMES = {
    "object",
    "array",
    "string",
    "number",
    "integer",
    "boolean",
    "null",
}
SUPPORTED_KEYWORDS = frozenset(
    {
        "$schema",
        "title",
        "description",
        "type",
        "required",
        "properties",
        "additionalProperties",
        "enum",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "items",
        "minItems",
        "maxItems",
        "uniqueItems",
        "format",
    }
)


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return False


def _validate_schema_definition(schema: Any, where: str) -> None:
    if not isinstance(schema, dict):
        raise SchemaValidationError(f"{where}: schema must be an object")
    unknown = set(schema) - SUPPORTED_KEYWORDS
    if unknown:
        raise SchemaValidationError(
            f"{where}: unsupported schema keyword(s): {sorted(unknown)}"
        )
    if "type" in schema:
        types = schema["type"]
        type_list = [types] if isinstance(types, str) else types
        if not isinstance(type_list, list) or not type_list:
            raise SchemaValidationError(f"{where}: type must be string or non-empty list")
        for name in type_list:
            if name not in _TYPE_NAMES:
                raise SchemaValidationError(f"{where}: unknown type {name!r}")
    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            raise SchemaValidationError(f"{where}: properties must be an object")
        for key, subschema in props.items():
            _validate_schema_definition(subschema, f"{where}.properties.{key}")
    if "items" in schema:
        _validate_schema_definition(schema["items"], f"{where}.items")
    if "additionalProperties" in schema and not isinstance(
        schema["additionalProperties"], bool
    ):
        raise SchemaValidationError(f"{where}: additionalProperties must be boolean")
    if "required" in schema:
        required = schema["required"]
        if not isinstance(required, list) or not all(
            isinstance(item, str) for item in required
        ):
            raise SchemaValidationError(f"{where}: required must be a list of strings")


class SchemaValidator:
    """Validate data instances against the supported schema subset."""

    def __init__(self, schemas: dict[str, dict[str, Any]]) -> None:
        self._schemas: dict[str, dict[str, Any]] = {}
        for name, schema in schemas.items():
            _validate_schema_definition(schema, name)
            self._schemas[name] = schema

    def validate(self, schema_name: str, instance: Any) -> None:
        if schema_name not in self._schemas:
            raise SchemaValidationError(f"unknown schema {schema_name!r}")
        errors: list[str] = []
        self._validate(self._schemas[schema_name], instance, "$", errors)
        if errors:
            raise SchemaValidationError(
                f"{schema_name} validation failed: " + "; ".join(errors)
            )

    def _validate(
        self, schema: dict[str, Any], value: Any, path: str, errors: list[str]
    ) -> None:
        if "type" in schema:
            types = schema["type"]
            type_list = [types] if isinstance(types, str) else types
            if not any(_matches_type(value, name) for name in type_list):
                errors.append(f"{path}: expected type {'/'.join(type_list)}")
                return
        if "enum" in schema and value not in schema["enum"]:
            errors.append(f"{path}: value {value!r} is not one of {schema['enum']!r}")
        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                errors.append(f"{path}: shorter than {schema['minLength']}")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                errors.append(f"{path}: longer than {schema['maxLength']}")
            if "pattern" in schema and re.search(schema["pattern"], value) is None:
                errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
            fmt = schema.get("format")
            if fmt == "date":
                try:
                    date.fromisoformat(value)
                except ValueError:
                    errors.append(f"{path}: not an ISO date")
            elif fmt == "date-time":
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    errors.append(f"{path}: not an ISO date-time")
                else:
                    if parsed.tzinfo is None:
                        errors.append(f"{path}: date-time must include a timezone")
            elif fmt is not None:
                errors.append(f"{path}: unsupported format {fmt!r}")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                errors.append(f"{path}: below minimum {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                errors.append(f"{path}: above maximum {schema['maximum']}")
        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                errors.append(f"{path}: fewer than {schema['minItems']} items")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                errors.append(f"{path}: more than {schema['maxItems']} items")
            if schema.get("uniqueItems"):
                import json

                seen = [json.dumps(item, sort_keys=True) for item in value]
                if len(seen) != len(set(seen)):
                    errors.append(f"{path}: items must be unique")
            if "items" in schema:
                for index, item in enumerate(value):
                    self._validate(schema["items"], item, f"{path}[{index}]", errors)
        if isinstance(value, dict):
            props = schema.get("properties", {})
            for key in schema.get("required", []):
                if key not in value:
                    errors.append(f"{path}: missing required field {key!r}")
            if schema.get("additionalProperties") is False:
                for key in value:
                    if key not in props:
                        errors.append(f"{path}: unknown field {key!r}")
            for key, subschema in props.items():
                if key in value:
                    self._validate(subschema, value[key], f"{path}.{key}", errors)
