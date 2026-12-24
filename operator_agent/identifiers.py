"""Canonical JSON, hashing and deterministic business identifiers.

Identifiers are derived only from stable business fields, never from the
wall clock or process state, so retries and restarts reuse them.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


def canonical_json(value: Any) -> str:
    """Return a stable JSON encoding used for hashing and equality."""

    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def sha256_hex(value: Any) -> str:
    if isinstance(value, bytes):
        data = value
    elif isinstance(value, str):
        data = value.encode("utf-8")
    else:
        data = canonical_json(value).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def payload_hash(payload: Mapping[str, Any]) -> str:
    return sha256_hex(dict(payload))


def message_idempotency_key(message_id: str) -> str:
    digest = sha256_hex({"action": "send_message", "message_id": message_id})
    return f"send_message:{digest}"


def order_business_identity(
    *,
    pilot_id: str,
    product_id: str,
    kind: str,
    approval_id: str | None,
) -> dict[str, str]:
    """Stable fields used to derive order keys; time is deliberately absent."""

    return {
        "action": "submit_order",
        "pilot_id": pilot_id,
        "product_id": product_id,
        "kind": kind,
        "approval_id": approval_id or "",
    }


def order_identifiers(
    *,
    pilot_id: str,
    product_id: str,
    kind: str,
    approval_id: str | None,
) -> dict[str, str]:
    identity = order_business_identity(
        pilot_id=pilot_id,
        product_id=product_id,
        kind=kind,
        approval_id=approval_id,
    )
    digest = sha256_hex(identity)
    return {
        "idempotency_key": f"submit_order:{digest}",
        "order_id": f"order-{digest[:24]}",
        "run_id": f"run-{digest[:24]}",
    }
