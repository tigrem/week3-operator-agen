"""Shared, registry-driven executor foundation.

The executor performs product lookup, status/capability checks and workflow
routing through a capability handler table. It contains no branching on
product ids. The default handlers only build deterministic plans: no model is
called and no external side effect is performed in Step 3.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .context.errors import ContextAssemblyError
from .registry.loader import ProductConfig, Registry, _REQUIRED_FACTORY_OPERATIONS

CapabilityHandler = Callable[[ProductConfig, Mapping[str, Any]], dict[str, Any]]


class WorkflowRejected(Exception):
    """A capability handler refused the workflow with a reason code."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class ExecutionResult:
    status: str
    reason: str | None
    product_id: str
    product_version: str | None
    capability: str
    workflow: str | None
    plan: dict[str, Any] | None
    trace: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "product_id": self.product_id,
            "product_version": self.product_version,
            "capability": self.capability,
            "workflow": self.workflow,
            "plan": deepcopy(self.plan),
            "trace": [deepcopy(event) for event in self.trace],
        }


def _require_nonempty_str(inputs: Mapping[str, Any], field: str) -> str:
    value = inputs.get(field)
    if not isinstance(value, str) or not value.strip():
        raise WorkflowRejected("invalid_input", f"workflow input requires non-empty {field}")
    return value


def _factory_order_handler(kind: str) -> CapabilityHandler:
    def handler(product: ProductConfig, inputs: Mapping[str, Any]) -> dict[str, Any]:
        delivery = product["delivery"]
        if delivery["channel"] != "factory_contract_v1":
            raise WorkflowRejected(
                "unsupported_delivery_channel",
                f"capability requires factory_contract_v1, product names {delivery['channel']!r}",
            )
        if delivery["contract_version"] != "1":
            raise WorkflowRejected(
                "unsupported_delivery_channel",
                "factory_contract_v1 requires contract version 1",
            )
        operations = set(delivery["operations"])
        missing = _REQUIRED_FACTORY_OPERATIONS - operations
        if missing:
            raise WorkflowRejected(
                "unsupported_delivery_channel",
                f"delivery configuration missing operations {sorted(missing)}",
            )
        pilot_id = _require_nonempty_str(inputs, "pilot_id")
        client_name = inputs.get("client_name", "")
        if not isinstance(client_name, str):
            raise WorkflowRejected("invalid_input", "client_name must be a string")
        price_versions = {
            item["version"]: item for item in product["offer"]["price_versions"]
        }
        current_price = price_versions[product["offer"]["current_price_version"]]
        return {
            "kind": kind,
            "product_id": product.id,
            "product_version": product.version,
            "pilot_id": pilot_id,
            "client_name": client_name,
            "delivery_channel": delivery["channel"],
            "operations": sorted(operations),
            "offer_version": product["offer"]["current_price_version"],
            "price_usd": current_price["amount_usd"],
            "claim_ids": [claim["id"] for claim in product["claims"]],
            "requires_owner_approval": True,
            "test_mode_only": True,
        }

    return handler


def _owner_diagnostic_handler(product: ProductConfig, inputs: Mapping[str, Any]) -> dict[str, Any]:
    delivery = product["delivery"]
    if delivery["channel"] != "owner_run_diagnostic":
        raise WorkflowRejected(
            "unsupported_delivery_channel",
            f"diagnostic capability requires owner_run_diagnostic, product names {delivery['channel']!r}",
        )
    prospect_id = _require_nonempty_str(inputs, "prospect_id")
    client_name = inputs.get("client_name", "")
    if not isinstance(client_name, str):
        raise WorkflowRejected("invalid_input", "client_name must be a string")
    price_versions = {item["version"]: item for item in product["offer"]["price_versions"]}
    current_price = price_versions[product["offer"]["current_price_version"]]
    return {
        "product_id": product.id,
        "product_version": product.version,
        "prospect_id": prospect_id,
        "client_name": client_name,
        "delivery_channel": delivery["channel"],
        "checklist": list(delivery["operations"]),
        "offer_version": product["offer"]["current_price_version"],
        "price_usd": current_price["amount_usd"],
        "claim_ids": [claim["id"] for claim in product["claims"]],
        "owner_run_only": True,
        "test_mode_only": True,
    }


def default_capability_handlers() -> dict[str, CapabilityHandler]:
    return {
        "pilot_order": _factory_order_handler("new_product"),
        "change_order": _factory_order_handler("change"),
        "diagnostic_plan": _owner_diagnostic_handler,
    }


class SharedExecutor:
    """One execution path for every registered product."""

    def __init__(
        self,
        registry: Registry,
        *,
        handlers: Mapping[str, CapabilityHandler] | None = None,
        context_assembler: Any = None,
    ) -> None:
        self._registry = registry
        self._handlers: dict[str, CapabilityHandler] = dict(
            default_capability_handlers() if handlers is None else handlers
        )
        if context_assembler is not None and not callable(
            getattr(context_assembler, "assemble", None)
        ):
            raise TypeError("context_assembler must provide callable assemble()")
        self._context_assembler = context_assembler

    @property
    def supported_capabilities(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))

    def execute(
        self,
        product_id: str,
        capability: str,
        inputs: Mapping[str, Any] | None = None,
    ) -> ExecutionResult:
        trace: list[dict[str, Any]] = [
            {
                "event": "execution_started",
                "product_id": product_id,
                "capability": capability,
                "registry_hash": self._registry.version_hash,
            }
        ]
        if not isinstance(capability, str) or not capability:
            return self._reject(trace, product_id, capability, None, "unsupported_capability")

        try:
            product = self._registry.product(product_id)
        except KeyError:
            return self._reject(trace, product_id, capability, None, "unknown_product")

        trace.append(
            {
                "event": "product_resolved",
                "product_id": product.id,
                "product_version": product.version,
                "product_hash": product.version_hash,
                "status": product["status"],
                "delivery_channel": product["delivery"]["channel"],
            }
        )
        if product["status"] != "live":
            return self._reject(
                trace, product_id, capability, product.version, "product_not_live"
            )
        if capability not in product["capabilities"]:
            return self._reject(
                trace,
                product_id,
                capability,
                product.version,
                "unsupported_capability",
            )
        handler = self._handlers.get(capability)
        if handler is None:
            return self._reject(
                trace,
                product_id,
                capability,
                product.version,
                "unsupported_capability",
            )
        trace.append({"event": "capability_resolved", "capability": capability})
        payload: Mapping[str, Any] = {} if inputs is None else inputs
        if not isinstance(payload, Mapping):
            return self._reject(
                trace, product_id, capability, product.version, "invalid_input"
            )
        assembled = None
        if self._context_assembler is not None:
            agent_id = payload.get("agent_id")
            if not isinstance(agent_id, str) or not agent_id.strip():
                trace.append(
                    {
                        "event": "context_assembly_rejected",
                        "reason": "agent_required",
                    }
                )
                return self._reject(
                    trace, product_id, capability, product.version, "agent_required"
                )
            source_inputs = payload.get("source_inputs")
            if source_inputs is not None and not isinstance(source_inputs, Mapping):
                trace.append(
                    {
                        "event": "context_assembly_rejected",
                        "reason": "invalid_context_inputs",
                    }
                )
                return self._reject(
                    trace,
                    product_id,
                    capability,
                    product.version,
                    "invalid_context_inputs",
                )
            try:
                assembled = self._context_assembler.assemble(
                    agent_id,
                    product_id=product_id,
                    prospect_id=payload.get("prospect_id"),
                    inputs=source_inputs,
                )
            except ContextAssemblyError as exc:
                trace.append(
                    {
                        "event": "context_assembly_rejected",
                        "agent_id": agent_id,
                        "reason": exc.reason,
                    }
                )
                return self._reject(
                    trace, product_id, capability, product.version, exc.reason
                )
            manifest = assembled.manifest
            trace.append(
                {
                    "event": "context_assembled",
                    "agent_id": assembled.agent_id,
                    "agent_version": manifest["agent_version"],
                    "agent_hash": manifest["agent_hash"],
                    "recipe_id": manifest["recipe_id"],
                    "recipe_version": manifest["recipe_version"],
                    "recipe_hash": manifest["recipe_hash"],
                    "content_hash": manifest["content_hash"],
                    "source_record_ids": list(manifest["source_record_ids"]),
                    "exclusions": deepcopy(manifest["exclusions"]),
                    "size_chars": manifest["size_chars"],
                    "size_bytes": manifest["size_bytes"],
                    "size_budget_chars": manifest["size_budget_chars"],
                    "size_budget_bytes": manifest["size_budget_bytes"],
                    "budget_truncated": manifest["budget_truncated"],
                    "missing_sources": list(manifest["missing_sources"]),
                }
            )
        try:
            plan = handler(product, payload)
        except WorkflowRejected as exc:
            trace.append(
                {
                    "event": "workflow_rejected",
                    "reason": exc.reason,
                    "detail": exc.detail,
                }
            )
            return ExecutionResult(
                status="rejected",
                reason=exc.reason,
                product_id=product.id,
                product_version=product.version,
                capability=capability,
                workflow=capability,
                plan=None,
                trace=tuple(trace),
            )
        plan = deepcopy(plan)
        if assembled is not None:
            plan["context"] = [deepcopy(item) for item in assembled.items]
            plan["context_manifest"] = deepcopy(assembled.manifest)
        trace.append(
            {
                "event": "workflow_completed",
                "capability": capability,
                "delivery_channel": product["delivery"]["channel"],
            }
        )
        return ExecutionResult(
            status="planned",
            reason=None,
            product_id=product.id,
            product_version=product.version,
            capability=capability,
            workflow=capability,
            plan=plan,
            trace=tuple(trace),
        )

    @staticmethod
    def _reject(
        trace: list[dict[str, Any]],
        product_id: str,
        capability: str,
        product_version: str | None,
        reason: str,
    ) -> ExecutionResult:
        trace.append({"event": "execution_rejected", "reason": reason})
        return ExecutionResult(
            status="rejected",
            reason=reason,
            product_id=product_id,
            product_version=product_version,
            capability=capability,
            workflow=None,
            plan=None,
            trace=tuple(trace),
        )
