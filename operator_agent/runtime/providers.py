"""Deterministic fake model and tool providers for the test-mode runtime.

Neither provider performs network access, calls a real model or touches an
external service. They exist so the runtime's planning and execution loop
can be exercised deterministically while keeping planning separate from
consequential execution (which always goes through the control plane).
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from ..registry.loader import Registry


class ProviderError(RuntimeError):
    """A fake provider could not produce a valid deterministic result."""


class FakeModelProvider:
    """Deterministic fake model boundary.

    ``complete(task)`` returns a structured draft derived only from the
    supplied task facts. It records every call (without secrets) so tests
    can assert that the kill switch or a budget cap prevented model calls.
    """

    def __init__(
        self,
        *,
        model_name: str = "test-deterministic-fake",
        simulated_cost_usd: float = 0.0,
        fail_with: str | None = None,
    ) -> None:
        if isinstance(simulated_cost_usd, bool) or not isinstance(
            simulated_cost_usd, (int, float)
        ):
            raise ValueError("simulated_cost_usd must be a number >= 0")
        if float(simulated_cost_usd) < 0:
            raise ValueError("simulated_cost_usd must be a number >= 0")
        self.model_name = model_name
        self.simulated_cost_usd = float(simulated_cost_usd)
        self.fail_with = fail_with
        self.calls: list[dict[str, Any]] = []

    def complete(self, task: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(task, Mapping):
            raise ProviderError("model task must be a mapping")
        record = deepcopy(dict(task))
        self.calls.append(record)
        if self.fail_with is not None:
            raise ProviderError(self.fail_with)
        capability = record.get("capability")
        product_name = record.get("product_name") or record.get("product_id") or "the product"
        prospect_name = record.get("prospect_id") or "there"
        supplied_subject = record.get("subject")
        subject = (
            supplied_subject
            if isinstance(supplied_subject, str) and supplied_subject.strip()
            else (
                f"A test-mode pilot for {product_name}"
                if capability == "first_touch"
                else "Following up on the pilot"
            )
        )
        claim_summaries = list(record.get("claim_statements") or [])
        body = record.get("body")
        if not isinstance(body, str) or not body.strip():
            lines = [
                f"Hello {prospect_name},",
                "",
                f"I am writing about the {product_name} test-mode scope.",
            ]
            if claim_summaries:
                lines.append("Supported scope: " + " ".join(claim_summaries))
            lines.append(
                "This is a synthetic test-mode message; limits apply and no production "
                "outcome is claimed."
            )
            body = "\n".join(lines)
        return {
            "subject": subject,
            "body": body,
            "claim_ids": list(record.get("claim_ids") or []),
            "offer_version": record.get("offer_version"),
            "price_usd": record.get("price_usd"),
            "model": self.model_name,
            "simulated_cost_usd": self.simulated_cost_usd,
        }


class FakeToolProvider:
    """Read-only deterministic tools backed by the registry.

    Only declared read tools are available. Any unknown or consequential
    tool name (such as a direct send or submit) is rejected: consequential
    actions must go through the control plane.
    """

    _ALLOWED = frozenset(
        {"read_product", "read_offer", "read_claims", "read_owner_rules"}
    )

    def __init__(self, registry: Registry) -> None:
        self._registry = registry
        self.calls: list[dict[str, Any]] = []

    def call(self, name: str, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if name not in self._ALLOWED:
            raise ProviderError(f"tool {name!r} is not an allowed read tool")
        if args is not None and not isinstance(args, Mapping):
            raise ProviderError("tool args must be a mapping")
        payload = deepcopy(dict(args or {}))
        self.calls.append({"name": name, "args": payload})
        if name == "read_owner_rules":
            owner_id = payload.get("owner_id") or next(iter(self._registry.owners))
            return deepcopy(self._registry.owner(owner_id).to_dict())
        product_id = payload.get("product_id")
        if not isinstance(product_id, str) or not product_id:
            raise ProviderError("product_id is required")
        product = self._registry.product(product_id).to_dict()
        if name == "read_product":
            return {
                "id": product["id"],
                "version": product["version"],
                "status": product["status"],
                "capabilities": list(product["capabilities"]),
                "delivery": deepcopy(product["delivery"]),
            }
        if name == "read_offer":
            return deepcopy(product["offer"])
        if name == "read_claims":
            return [
                {
                    "id": claim["id"],
                    "statement": claim["statement"],
                    "evidence_ref": claim["evidence_ref"],
                    "limits": claim.get("limits"),
                }
                for claim in product["claims"]
            ]
        raise ProviderError(f"unknown tool {name!r}")
