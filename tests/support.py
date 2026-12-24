"""Fakes for the external boundaries used by the Step 2 safety tests.

These are test doubles for boundaries outside the operator-agent control
plane (mail transport, Factory delivery channel, policy evaluator, clock).
They do not implement any control-plane behavior.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping


class SimulatedCrash(BaseException):
    """Abrupt process failure used to test restart recovery.

    Inherits from BaseException so a normal ``except Exception`` block does
    not swallow it. The control plane must let it propagate.
    """


class FixedClock:
    """Deterministic, UTC-aware callable clock."""

    def __init__(self, start: datetime) -> None:
        if start.tzinfo is None:
            raise ValueError("FixedClock requires a timezone-aware datetime")
        self._now = start

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        return self._now


class RecordingPolicy:
    """Policy evaluator boundary that records every action it receives."""

    def __init__(self, tier: str = "act", rule_ids: tuple[str, ...] = ("R-07",)) -> None:
        self.tier = tier
        self.rule_ids = list(rule_ids)
        self.calls: list[dict[str, Any]] = []

    def evaluate(self, action: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append(deepcopy(dict(action)))
        return {"tier": self.tier, "rule_ids": list(self.rule_ids)}


class FakeMailTransport:
    """In-memory mail boundary.

    ``calls`` records every invocation; ``sent`` records accepted external
    effects. ``crash_after_accept`` simulates a crash after the transport
    accepted a message but before the caller received/recorded the result.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.on_send: Callable[[dict[str, Any]], None] | None = None
        self.crash_after_accept = False

    def send(self, request: Mapping[str, Any]) -> dict[str, Any]:
        payload = deepcopy(dict(request))
        self.calls.append(payload)
        if self.on_send is not None:
            self.on_send(deepcopy(payload))
        response = {
            "accepted": True,
            "message_id": f"mail-{len(self.sent) + 1}",
        }
        self.sent.append({"request": payload, "response": deepcopy(response)})
        if self.crash_after_accept:
            self.crash_after_accept = False
            raise SimulatedCrash("simulated crash after mail transport accepted")
        return response


class FakeFactoryChannel:
    """In-memory Factory contract v1 delivery-channel boundary."""

    def __init__(self, *, default_status: Mapping[str, Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.submit_attempts: list[dict[str, Any]] = []
        self.submitted: list[dict[str, Any]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.status_attempts: list[str] = []
        self.on_before_submit: Callable[[dict[str, Any]], None] | None = None
        self.submit_crash_once: str | None = None
        self.accept_next = True
        self._default_status = deepcopy(
            dict(default_status or {"state": "queued"})
        )

    def describe(self) -> dict[str, Any]:
        self.calls.append({"method": "describe", "payload": None})
        return {
            "contract_version": "1",
            "name": "Verified Delivery Harness - Halden Trail Refund Desk",
            "version": "1.0.0",
            "repo_url": "https://example.test/delivery-harness",
            "harnesses": ["deterministic-python-3.14"],
            "models": [],
        }

    def submit_order(self, order: Mapping[str, Any]) -> dict[str, Any]:
        payload = deepcopy(dict(order))
        self.calls.append({"method": "submit_order", "payload": payload})
        self.submit_attempts.append(payload)
        if self.on_before_submit is not None:
            self.on_before_submit(deepcopy(payload))

        crash = self.submit_crash_once
        self.submit_crash_once = None
        if crash == "before_accept":
            raise SimulatedCrash("simulated crash before factory accepted order")

        if not self.accept_next:
            return {
                "accepted": False,
                "message": "order rejected by test delivery channel",
            }

        order_id = payload["order_id"]
        self.orders[order_id] = {
            "request": payload,
            "status": deepcopy(self._default_status),
        }
        self.submitted.append(payload)
        response = {
            "accepted": True,
            "product_id": f"product-{len(self.submitted)}",
            "message": "new_product accepted; processing in background.",
        }
        if crash == "after_accept":
            raise SimulatedCrash("simulated crash after factory accepted order")
        return response

    def order_status(self, order_id: str) -> dict[str, Any]:
        self.calls.append({"method": "order_status", "payload": {"order_id": order_id}})
        self.status_attempts.append(order_id)
        if order_id not in self.orders:
            return {
                "order_id": order_id,
                "state": "failed",
                "note": "unknown order_id",
            }
        return {"order_id": order_id, **deepcopy(self.orders[order_id]["status"])}

    def set_status(self, order_id: str, status: Mapping[str, Any]) -> None:
        if order_id not in self.orders:
            raise KeyError(order_id)
        self.orders[order_id]["status"] = deepcopy(dict(status))


def approval_payload(request: Mapping[str, Any]) -> dict[str, Any]:
    """Payload snapshot an owner approves: the request minus approval_id."""
    return deepcopy({k: v for k, v in request.items() if k != "approval_id"})
