"""Content-safety checks shared by memory storage and context assembly.

Memory and context are test-mode only. Credentials, secrets, raw traces,
hidden reasoning and unnecessary direct identifiers are rejected at write
time and redacted again at assembly time (defence in depth).
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

# Keys that are never allowed in memory content, regardless of recipe.
FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "secret",
        "secrets",
        "password",
        "passwd",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "api_token",
        "private_key",
        "credentials",
        "credential",
        "client_secret",
        "authorization",
        "cookie",
        "set_cookie",
        "session_token",
        "bearer_token",
    }
)

# Unnecessary sensitive identifiers rejected at memory write time. Contact
# fields such as email/phone may be stored when operationally needed but are
# redacted by context recipes (all default recipes list them).
FORBIDDEN_SENSITIVE_KEYS = frozenset(
    {
        "ssn",
        "social_security_number",
        "tax_id",
        "card_number",
        "credit_card",
        "credit_card_number",
        "cvv",
        "bank_account",
        "bank_account_number",
        "iban",
        "passport_number",
        "driver_license",
    }
)

# Raw traces / hidden reasoning are not memory material.
FORBIDDEN_TRACE_KEYS = frozenset(
    {
        "raw_trace",
        "raw_traces",
        "raw_prompt",
        "raw_prompts",
        "model_hidden_reasoning",
        "hidden_reasoning",
        "chain_of_thought",
        "reasoning_trace",
        "system_prompt",
        "tool_trace",
    }
)

FORBIDDEN_ALL_KEYS = FORBIDDEN_SECRET_KEYS | FORBIDDEN_SENSITIVE_KEYS | FORBIDDEN_TRACE_KEYS

SECRET_VALUE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b"),
)

# Concept exclusions that are enforced even if a recipe forgets them.
MANDATORY_CONCEPT_EXCLUSIONS = frozenset(
    {"secrets", "raw_traces", "model_hidden_reasoning", "other_prospects"}
)

UNTRUSTED_SOURCE_TYPES = frozenset(
    {"inbound_email", "inbound_reply", "tool_output", "import", "web_content"}
)


def _normal_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_").replace(" ", "_")


def _path_matches(path: tuple[str, ...], excluded_field: str) -> bool:
    """Match a dotted excluded field name against a content path."""

    parts = tuple(_normal_key(part) for part in excluded_field.split("."))
    if not parts:
        return False
    if len(parts) == 1:
        return parts[0] in path
    return len(path) >= len(parts) and path[-len(parts) :] == parts


def find_safety_violation(value: Any, path: str = "$") -> str | None:
    """Return a description of the first forbidden key/value, or None."""

    if isinstance(value, Mapping):
        for key, item in value.items():
            normal = _normal_key(key)
            if normal in FORBIDDEN_SECRET_KEYS:
                return f"{path}.{key}: credential or secret field is not allowed"
            if normal in FORBIDDEN_SENSITIVE_KEYS:
                return f"{path}.{key}: unnecessary sensitive identifier is not allowed"
            if normal in FORBIDDEN_TRACE_KEYS:
                return f"{path}.{key}: raw traces or hidden reasoning are not memory material"
            nested = find_safety_violation(item, f"{path}.{key}")
            if nested is not None:
                return nested
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            nested = find_safety_violation(item, f"{path}[{index}]")
            if nested is not None:
                return nested
    elif isinstance(value, str):
        for pattern in SECRET_VALUE_PATTERNS:
            if pattern.search(value):
                return f"{path}: value looks like a credential; test-mode memory only"
    return None


def redact_content(
    content: Any,
    *,
    excluded_fields: Iterable[str],
    replacement: str,
    extra_secret_keys: bool = True,
) -> tuple[Any, list[str]]:
    """Return a redacted deep copy and the dotted paths that were redacted.

    Excluded fields are replaced with ``replacement``; keys that look like
    secrets, raw traces or unnecessary direct identifiers are always replaced
    even if the recipe did not list them. Secret-looking string values are
    replaced too. The returned paths never contain the redacted values.
    """

    excluded = [field for field in excluded_fields if isinstance(field, str)]
    redacted_paths: list[str] = []

    def walk(value: Any, path: tuple[str, ...]) -> Any:
        if isinstance(value, Mapping):
            output: dict[str, Any] = {}
            for key, item in value.items():
                key_str = str(key)
                normal = _normal_key(key)
                child_path = path + (normal,)
                dotted = ".".join(child_path)
                is_secret = extra_secret_keys and normal in FORBIDDEN_ALL_KEYS
                is_excluded = any(_path_matches(child_path, field) for field in excluded)
                if is_secret or is_excluded:
                    redacted_paths.append(dotted)
                    output[key_str] = replacement
                else:
                    output[key_str] = walk(item, child_path)
            return output
        if isinstance(value, (list, tuple)):
            return [
                walk(item, path + (f"[{index}]",)) for index, item in enumerate(value)
            ]
        if isinstance(value, str) and extra_secret_keys:
            redacted = value
            changed = False
            for pattern in SECRET_VALUE_PATTERNS:
                new_value, count = pattern.subn(replacement, redacted)
                if count:
                    changed = True
                    redacted = new_value
            if changed:
                redacted_paths.append(".".join(path))
                return redacted
        return value

    result = walk(content, ())
    return result, redacted_paths
