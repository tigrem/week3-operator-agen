"""Adapter foundation for the Week 2 delivery harness Factory contract v1.

The adapter wraps an injected client object (a fake in tests) and validates
that the client speaks contract version 1 and receives a well-formed order.
It never creates a client, reads credentials or contacts a live endpoint.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping
from urllib.parse import urlparse

SUPPORTED_CONTRACT_VERSION = "1"
ALLOWED_ORDER_STATES = frozenset(
    {"queued", "discovering", "building", "testing", "deploying", "live", "failed"}
)
ALLOWED_ORDER_KINDS = frozenset({"new_product", "change"})
REQUIRED_ORDER_FIELDS = ("order_id", "run_id", "kind", "request_text", "virtual_now")


class FactoryContractError(RuntimeError):
    """Raised when the delivery channel violates Factory contract v1."""


def is_sandbox_url(url: str) -> bool:
    """Return True only for synthetic .example/.test hosts with no credentials."""

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    if parsed.username or parsed.password:
        return False
    return host == "example" or host.endswith(".example") or host == "test" or host.endswith(".test")


class FactoryContractV1Adapter:
    """Thin contract-checking boundary around an injected channel client."""

    def __init__(self, channel: Any) -> None:
        for method in ("describe", "submit_order", "order_status"):
            if not callable(getattr(channel, method, None)):
                raise TypeError(f"factory channel must provide callable {method}()")
        self._channel = channel

    def describe(self) -> dict[str, Any]:
        info = self._channel.describe()
        if not isinstance(info, Mapping):
            raise FactoryContractError("describe() must return a mapping")
        result = deepcopy(dict(info))
        if str(result.get("contract_version")) != SUPPORTED_CONTRACT_VERSION:
            raise FactoryContractError(
                "unsupported Factory contract_version: "
                f"{result.get('contract_version')!r}; expected '1'"
            )
        return result

    def submit_order(self, order: Mapping[str, Any]) -> dict[str, Any]:
        payload = deepcopy(dict(order))
        self._validate_order(payload)
        response = self._channel.submit_order(payload)
        if not isinstance(response, Mapping):
            raise FactoryContractError("submit_order() must return a mapping")
        result = deepcopy(dict(response))
        if not isinstance(result.get("accepted"), bool):
            raise FactoryContractError("submit_order() response needs boolean accepted")
        return result

    def order_status(self, order_id: str) -> dict[str, Any]:
        if not isinstance(order_id, str) or not order_id:
            raise ValueError("order_id must be a non-empty string")
        raw = self._channel.order_status(order_id)
        if not isinstance(raw, Mapping):
            raise FactoryContractError("order_status() must return a mapping")
        result = deepcopy(dict(raw))
        if result.get("order_id") != order_id:
            raise FactoryContractError("order_status() response has wrong order_id")
        state = result.get("state")
        if state not in ALLOWED_ORDER_STATES:
            raise FactoryContractError(f"order_status() returned invalid state {state!r}")
        return result

    @staticmethod
    def _validate_order(order: Mapping[str, Any]) -> None:
        for field in REQUIRED_ORDER_FIELDS:
            value = order.get(field)
            if not isinstance(value, str) or not value:
                raise FactoryContractError(f"submit_order requires non-empty {field}")
        if order["kind"] not in ALLOWED_ORDER_KINDS:
            raise FactoryContractError(f"unsupported order kind {order['kind']!r}")
        if "approval_id" in order:
            raise FactoryContractError("approval_id must not be sent to Factory")
        if order["kind"] == "new_product":
            world = order.get("world")
            if not isinstance(world, Mapping) or not isinstance(world.get("mcp_url"), str):
                raise FactoryContractError("new_product requires world.mcp_url")
            if not is_sandbox_url(world["mcp_url"]):
                raise FactoryContractError("new_product world.mcp_url must be a sandbox URL")
        elif not isinstance(order.get("product_id"), str) or not order.get("product_id"):
            raise FactoryContractError("change order requires product_id")
