"""Injectable runtime runner coordinating plan and execution (Step 6).

The runner is the execution boundary between planning and the control
plane. Planning (registry resolution, context assembly, capability plan,
deterministic model draft) is side-effect free with respect to outbound
actions; execution of any consequential action goes through the existing
``ControlPlane`` and never through a direct transport or Factory call.

Injectable dependencies:

* ``registry`` -- validated owner, product, agent and recipe records;
* ``clock`` -- deterministic callable returning an aware UTC datetime;
* ``control_plane`` -- the dispatch boundary (messages, orders, approvals,
  kill switch, opt-outs, durable intent and recovery);
* ``workflow_store`` / ``workflow_manager`` -- durable workflow runs,
  steps, checkpoints and leases;
* ``claim_store`` -- durable claims/evidence validation before outbound
  messages and pilot/change orders;
* ``context_assembler`` (or ``memory_store``) -- recipe-driven context;
* ``model_provider`` / ``tool_provider`` -- deterministic fake providers.

Cost accounting: each executed step charges a simulated cost against the
lower of the agent daily cap and the owner's per-agent daily cap; a step
that would exceed the cap is blocked and audited, never silently executed
(INV-COST-1).
"""

from __future__ import annotations

import contextvars
import math
import uuid
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from ..claims.errors import ClaimsError
from ..claims.store import ClaimStore
from ..context.assembler import ContextAssembler
from ..executor import SharedExecutor
from ..identifiers import (
    message_idempotency_key,
    order_identifiers,
    sha256_hex,
)
from ..registry.loader import Registry
from ..workflows.manager import WorkflowManager
from ..workflows.store import WorkflowStore
from .errors import BudgetExceededError, RunError
from .store import RuntimeStore

_TZ = timezone.utc
_TERMINAL_WORKFLOW_STATES = frozenset({"completed", "failed", "cancelled"})
_MESSAGE_CAPABILITIES = frozenset({"first_touch", "follow_up", "send_message"})
_ORDER_CAPABILITIES = frozenset({"pilot_order", "change_order"})
_CONTEXT_KEYS = frozenset(
    {
        "agent_id",
        "product_id",
        "channel",
        "kill_switch_engaged",
        "opted_out",
        "icp_match",
        "contact_type",
        "touch_count",
        "replied_or_bounced",
        "outreach_step",
        "days_since_last_touch",
        "claim_ids",
        "limits_stated",
        "offer_version",
        "price_usd",
        "quotes_discount",
        "outbound_emails_today",
        "agent_daily_cost_usd",
        "template_id",
        "template_approved",
        "first_use_claim_ids",
        "quotes_price",
        "new_claim",
        "forget_requested",
        "escalation_category",
        "promises_custom_work",
        "promises_security_terms",
        "delivery_harness_implied",
        "returning_prospect",
        "resumed_from_memory",
        "reasks_answered_facts",
        "expired_commitment_referenced",
    }
)


def _iso_day(value: datetime) -> str:
    return value.astimezone(_TZ).date().isoformat()


def _iso_now(dt: datetime) -> str:
    return dt.astimezone(_TZ).isoformat().replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(_TZ)


def _message_request(
    *,
    run_id: str,
    inputs: Mapping[str, Any],
    prospect_id: str | None,
) -> dict[str, Any] | None:
    """Build the exact message request the control plane would dispatch.

    Shared by :meth:`RuntimeRunner._execute_capability` and
    :meth:`RuntimeRunner.preview_request` so an approval recorded through the
    orchestration layer always hashes the same business payload.
    """

    message_id = inputs.get("message_id") or f"{run_id}-msg"
    person_id = inputs.get("person_id") or prospect_id
    if not person_id:
        return None
    return {
        "message_id": message_id,
        "person_id": person_id,
        "to": inputs.get("to") or f"{person_id}@example.test",
        "subject": inputs.get("subject") or "Following up",
        "body": inputs.get("body") or "Hello, following up on the pilot.",
        "approval_id": inputs.get("approval_id"),
    }


def _order_request(
    *,
    capability: str,
    product_id: str,
    inputs: Mapping[str, Any],
    plan_data: Mapping[str, Any],
    now_iso: str,
) -> dict[str, Any] | None:
    """Build the exact pilot/change order request for the control plane.

    Returns ``None`` when the world binding is malformed (fail closed).
    """

    approval_id = inputs.get("approval_id")
    kind = "new_product" if capability == "pilot_order" else "change"
    request: dict[str, Any] = {
        "pilot_id": inputs.get("pilot_id")
        or plan_data.get("pilot_id")
        or f"pilot-{product_id}",
        "product_id": product_id,
        "kind": kind,
        "request_text": inputs.get("request_text") or f"{capability} for {product_id}",
        "virtual_now": inputs.get("virtual_now") or now_iso,
        "client_name": inputs.get("client_name")
        or plan_data.get("client_name")
        or "Test Client",
        "approval_id": approval_id,
    }
    if kind == "new_product":
        world = inputs.get("world")
        if world is not None and not isinstance(world, Mapping):
            return None
        if isinstance(world, Mapping):
            request["world"] = deepcopy(dict(world))
        else:
            request["world"] = {
                "mcp_url": inputs.get("mcp_url")
                or "https://fernway-test.example/mcp"
            }
    return request


@dataclass
class RunResult:
    run_id: str
    status: str
    reason: str | None
    plan: dict[str, Any] | None
    outcome: dict[str, Any] | None
    trace: list[dict[str, Any]] = field(default_factory=list)
    workflow_id: str | None = None
    workflow_state: str | None = None
    policy_context: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "reason": self.reason,
            "plan": deepcopy(self.plan),
            "outcome": deepcopy(self.outcome),
            "trace": deepcopy(self.trace),
            "workflow_id": self.workflow_id,
            "workflow_state": self.workflow_state,
            "policy_context": deepcopy(self.policy_context),
        }


class _LedgerView:
    """Adapter exposing the control-plane ledger to WorkflowManager."""

    def __init__(self, control_plane, store) -> None:
        self._control_plane = control_plane
        self._store = store

    def list_ledger(self) -> list[dict[str, Any]]:
        if hasattr(self._control_plane, "ledger_records"):
            return [dict(row) for row in self._control_plane.ledger_records()]
        if self._store is not None:
            return [dict(row) for row in self._store.list_ledger()]
        return []


class RuntimeRunner:
    """One generic execution path for every registered product/agent."""

    def __init__(
        self,
        *,
        registry: Registry,
        clock,
        control_plane,
        runtime_store: RuntimeStore,
        workflow_store: WorkflowStore,
        claim_store: ClaimStore,
        context_assembler: ContextAssembler | None = None,
        model_provider=None,
        tool_provider=None,
        workflow_manager: WorkflowManager | None = None,
        memory_store=None,
    ) -> None:
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._registry = registry
        self._clock = clock
        self._control_plane = control_plane
        self._runtime_store = runtime_store
        self._workflow_store = workflow_store
        self._claim_store = claim_store
        seeder = getattr(claim_store, "seed_from_registry", None)
        if callable(seeder):
            # Ensure authoritative registry claims exist in the durable
            # index; existing rows (including superseded/expired ones) are
            # never overwritten by seeding.
            seeder()
        self._memory_store = memory_store
        self._control_plane_store = getattr(control_plane, "_store", None)
        if self._control_plane_store is None and hasattr(control_plane, "store"):
            self._control_plane_store = control_plane.store
        self._context_assembler = context_assembler or ContextAssembler(
            registry,
            memory_store,
            control_plane_store=self._control_plane_store,
            clock=clock,
        )
        # Exactly one shared executor wired with the context assembler.
        self._executor = SharedExecutor(
            registry=registry, context_assembler=self._context_assembler
        )
        self._model_provider = model_provider
        self._tool_provider = tool_provider
        self._ledger_view = _LedgerView(control_plane, self._control_plane_store)
        self._workflow_manager = workflow_manager or WorkflowManager(
            workflow_store, clock=clock, control_plane_store=self._ledger_view
        )
        self._active_policy_context: contextvars.ContextVar[dict[str, Any] | None] = (
            contextvars.ContextVar(f"runtime_policy_context_{id(self)}", default=None)
        )
        # Install a context provider on the real registry policy if present
        # so control-plane evaluations receive current authoritative state
        # without changing the fixed policy-evaluation request shape.
        policy = getattr(control_plane, "_policy", None)
        setter = getattr(policy, "set_context_provider", None)
        if callable(setter):
            try:
                setter(self._policy_context_for)
            except Exception:
                pass

    # ------------------------------------------------------------- helpers

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise RunError("clock() must return a timezone-aware datetime")
        return value.astimezone(_TZ)

    def _trace(
        self, run_id: str, event: str, details: Mapping[str, Any] | None = None
    ) -> None:
        self._runtime_store.append_trace(run_id, event, details)

    def _kill_switch_active(self) -> bool:
        if hasattr(self._control_plane, "kill_switch_active"):
            try:
                return bool(self._control_plane.kill_switch_active())
            except Exception:
                pass
        if self._control_plane_store is not None:
            try:
                return bool(self._control_plane_store.kill_switch_active())
            except Exception:
                return False
        return False

    def _is_opted_out(self, person_id: str | None) -> bool:
        if not isinstance(person_id, str) or not person_id:
            return False
        if hasattr(self._control_plane, "has_opted_out"):
            try:
                return bool(self._control_plane.has_opted_out(person_id))
            except Exception:
                pass
        if self._control_plane_store is not None:
            try:
                return any(
                    row.get("person_id") == person_id
                    for row in self._control_plane_store.list_opt_outs()
                )
            except Exception:
                return False
        return False

    def _cost_cap(self, agent_id: str, owner_id: str | None) -> float:
        agent = self._registry.agent(agent_id).to_dict()
        cap = float(agent["budget"]["daily_cost_cap_usd"])
        if isinstance(owner_id, str) and owner_id:
            owner = self._registry.owner(owner_id).to_dict()
            cap = min(
                cap, float(owner["approval_authority"]["max_agent_daily_cost_usd"])
            )
        return cap

    def _cost_check(
        self, agent_id: str, cost: float, *, owner_id: str | None = None
    ) -> None:
        if isinstance(cost, bool) or not isinstance(cost, (int, float)):
            raise RunError("step_cost_usd must be a number >= 0")
        if not math.isfinite(float(cost)) or float(cost) < 0:
            raise RunError("step_cost_usd must be a finite number >= 0")
        cap = self._cost_cap(agent_id, owner_id)
        day = _iso_day(self._now())
        spent = self._runtime_store.cost_total(agent_id, day)
        if spent + float(cost) > cap + 1e-12:
            raise BudgetExceededError(
                f"agent {agent_id!r} daily cap {cap} would be exceeded "
                f"({spent + float(cost):.4f} > {cap})"
            )

    def _ledger_rows(self) -> list[dict[str, Any]]:
        return self._ledger_view.list_ledger()

    def _outbound_emails_today(self, now: datetime) -> int:
        day = _iso_day(now)
        count = 0
        for row in self._ledger_rows():
            if row.get("action") != "send_message":
                continue
            created = _parse_iso(row.get("created_at"))
            if created is not None and _iso_day(created) == day:
                count += 1
        return count

    def _prior_touches(self, person_id: str | None, current_key: str | None) -> list[dict[str, Any]]:
        if not isinstance(person_id, str) or not person_id:
            return []
        rows: list[dict[str, Any]] = []
        for row in self._ledger_rows():
            if row.get("action") != "send_message":
                continue
            if row.get("target") != person_id:
                continue
            if current_key and row.get("idempotency_key") == current_key:
                continue
            rows.append(row)
        return rows

    # ------------------------------------------------------------- planning

    def _executor_inputs(
        self,
        *,
        agent_id: str,
        inputs: Mapping[str, Any] | None,
        prospect_id: str | None,
    ) -> dict[str, Any]:
        if inputs is None:
            payload: dict[str, Any] = {}
        elif isinstance(inputs, Mapping):
            payload = deepcopy(dict(inputs))
        else:
            raise RunError("inputs must be a mapping")
        payload["agent_id"] = agent_id
        if prospect_id is not None:
            payload.setdefault("prospect_id", prospect_id)
        return payload

    def _plan_message(
        self,
        *,
        agent_id: str,
        product_id: str,
        capability: str,
        exec_inputs: Mapping[str, Any],
        prospect_id: str | None,
    ) -> dict[str, Any]:
        """Plan a message capability through the shared context assembler.

        Outbound message capabilities are agent skills (first_touch,
        follow_up, send_message), not product delivery channels, so they
        are planned from the agent's registry recipe and product data
        without invoking a product delivery handler. Planning has no
        outbound effect and makes no model call.
        """

        trace: list[dict[str, Any]] = [
            {
                "event": "execution_started",
                "product_id": product_id,
                "capability": capability,
                "registry_hash": self._registry.version_hash,
            }
        ]
        try:
            product = self._registry.product(product_id)
        except KeyError:
            return {
                "plan_status": "rejected",
                "reason": "unknown_product",
                "product_id": product_id,
                "capability": capability,
                "workflow": None,
                "plan": None,
                "trace": trace + [{"event": "execution_rejected", "reason": "unknown_product"}],
                "agent_id": agent_id,
                "prospect_id": prospect_id,
            }
        product_data = product.to_dict()
        if product_data["status"] != "live":
            return {
                "plan_status": "rejected",
                "reason": "product_not_live",
                "product_id": product_id,
                "product_version": product.version,
                "capability": capability,
                "workflow": None,
                "plan": None,
                "trace": trace
                + [{"event": "execution_rejected", "reason": "product_not_live"}],
                "agent_id": agent_id,
                "prospect_id": prospect_id,
            }
        try:
            agent_data = self._registry.agent(agent_id).to_dict()
        except KeyError:
            return {
                "plan_status": "rejected",
                "reason": "unknown_agent",
                "product_id": product_id,
                "product_version": product.version,
                "capability": capability,
                "workflow": None,
                "plan": None,
                "trace": trace + [{"event": "execution_rejected", "reason": "unknown_agent"}],
                "agent_id": agent_id,
                "prospect_id": prospect_id,
            }
        if agent_data.get("status") != "active":
            return {
                "plan_status": "rejected",
                "reason": "agent_inactive",
                "product_id": product_id,
                "product_version": product.version,
                "capability": capability,
                "workflow": None,
                "plan": None,
                "trace": trace + [{"event": "execution_rejected", "reason": "agent_inactive"}],
                "agent_id": agent_id,
                "prospect_id": prospect_id,
            }
        source_inputs = exec_inputs.get("source_inputs")
        if source_inputs is not None and not isinstance(source_inputs, Mapping):
            reason = "invalid_context_inputs"
            return {
                "plan_status": "rejected",
                "reason": reason,
                "product_id": product_id,
                "product_version": product.version,
                "capability": capability,
                "workflow": None,
                "plan": None,
                "trace": trace + [{"event": "execution_rejected", "reason": reason}],
                "agent_id": agent_id,
                "prospect_id": prospect_id,
            }
        assembled = None
        if self._context_assembler is not None:
            from ..context.errors import ContextAssemblyError

            try:
                assembled = self._context_assembler.assemble(
                    agent_id,
                    product_id=product_id,
                    prospect_id=prospect_id,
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
                return {
                    "plan_status": "rejected",
                    "reason": exc.reason,
                    "product_id": product_id,
                    "product_version": product.version,
                    "capability": capability,
                    "workflow": None,
                    "plan": None,
                    "trace": trace + [{"event": "execution_rejected", "reason": exc.reason}],
                    "agent_id": agent_id,
                    "prospect_id": prospect_id,
                }
        price_versions = {
            item["version"]: item for item in product_data["offer"]["price_versions"]
        }
        current_price = price_versions[product_data["offer"]["current_price_version"]]
        plan: dict[str, Any] = {
            "kind": capability,
            "product_id": product_data["id"],
            "product_version": product.version,
            "offer_version": product_data["offer"]["current_price_version"],
            "price_usd": current_price["amount_usd"],
            "claim_ids": [claim["id"] for claim in product_data["claims"]],
            "requires_owner_approval": True,
            "test_mode_only": True,
        }
        if assembled is not None:
            plan["context"] = [deepcopy(item) for item in assembled.items]
            plan["context_manifest"] = deepcopy(assembled.manifest)
            trace.append(
                {
                    "event": "context_assembled",
                    "agent_id": assembled.agent_id,
                    "recipe_id": assembled.manifest["recipe_id"],
                    "content_hash": assembled.manifest["content_hash"],
                    "source_record_ids": list(assembled.manifest["source_record_ids"]),
                    "missing_sources": list(assembled.manifest["missing_sources"]),
                }
            )
        trace.append(
            {
                "event": "workflow_completed",
                "capability": capability,
                "delivery_channel": "control_plane",
            }
        )
        return {
            "plan_status": "planned",
            "reason": None,
            "product_id": product_id,
            "product_version": product.version,
            "capability": capability,
            "workflow": capability,
            "plan": plan,
            "trace": trace,
            "agent_id": agent_id,
            "prospect_id": prospect_id,
        }

    def _plan_capability(
        self,
        *,
        agent_id: str,
        product_id: str,
        capability: str,
        exec_inputs: Mapping[str, Any],
        prospect_id: str | None,
    ) -> dict[str, Any]:
        if capability in _MESSAGE_CAPABILITIES:
            return self._plan_message(
                agent_id=agent_id,
                product_id=product_id,
                capability=capability,
                exec_inputs=exec_inputs,
                prospect_id=prospect_id,
            )
        result = self._executor.execute(product_id, capability, exec_inputs)
        plan = result.to_dict()
        plan["plan_status"] = plan.pop("status")
        plan["agent_id"] = agent_id
        plan["prospect_id"] = prospect_id
        return plan

    def plan(
        self,
        *,
        agent_id: str,
        product_id: str,
        capability: str,
        inputs: Mapping[str, Any] | None = None,
        prospect_id: str | None = None,
    ) -> dict[str, Any]:
        """Deterministic planning: no outbound effect, no model call."""

        exec_inputs = self._executor_inputs(
            agent_id=agent_id, inputs=inputs, prospect_id=prospect_id
        )
        return self._plan_capability(
            agent_id=agent_id,
            product_id=product_id,
            capability=capability,
            exec_inputs=exec_inputs,
            prospect_id=prospect_id,
        )

    def preview_request(
        self,
        *,
        agent_id: str,
        product_id: str,
        capability: str,
        inputs: Mapping[str, Any] | None = None,
        prospect_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Side-effect-free preview of the exact control-plane request.

        Used by the orchestration layer to bind an owner approval to the same
        business payload hash the control plane validates at dispatch.
        Performs no external call, no model call and no trace write.
        """

        exec_inputs = self._executor_inputs(
            agent_id=agent_id, inputs=inputs, prospect_id=prospect_id
        )
        if capability in _MESSAGE_CAPABILITIES:
            return _message_request(
                run_id=run_id or "preview",
                inputs=exec_inputs,
                prospect_id=prospect_id,
            )
        if capability in _ORDER_CAPABILITIES:
            try:
                plan = self._plan_capability(
                    agent_id=agent_id,
                    product_id=product_id,
                    capability=capability,
                    exec_inputs=exec_inputs,
                    prospect_id=prospect_id,
                )
                plan_data = (
                    (plan.get("plan") or {}) if isinstance(plan, Mapping) else {}
                )
            except Exception:
                plan_data = {}
            return _order_request(
                capability=capability,
                product_id=product_id,
                inputs=exec_inputs,
                plan_data=plan_data,
                now_iso=_iso_now(self._now()),
            )
        return None

    # ------------------------------------------------------------- context

    def _policy_context_for(self, action: Mapping[str, Any]) -> dict[str, Any]:
        active = self._active_policy_context.get()
        if active is not None:
            return dict(active)
        return self._infer_policy_context(action)

    def _infer_policy_context(self, action: Mapping[str, Any]) -> dict[str, Any]:
        """Derive rule context from current authoritative state.

        Used for recovery/re-evaluation of an existing control-plane
        request where the original run context is no longer present. It
        fails closed through the policy itself when facts cannot be
        derived (unknown product/agent, missing registry data).
        """

        action_type = action.get("action")
        payload = action.get("payload") if isinstance(action.get("payload"), Mapping) else {}
        target = action.get("target")
        key = action.get("idempotency_key")
        now = self._now()
        # A persisted workflow step records the real action idempotency key
        # together with the workflow's product/owner scope; the runtime run
        # linked to that workflow records the acting agent. This recovers
        # the exact rule context after a process restart without relying on
        # in-memory state.
        workflow_product_id: str | None = None
        workflow_agent_id: str | None = None
        if isinstance(key, str) and key:
            for workflow in self._workflow_store.list_workflows():
                matched = False
                for step in workflow.get("steps", []):
                    spec = step.get("spec") if isinstance(step, Mapping) else None
                    if isinstance(spec, Mapping) and spec.get("idempotency_key") == key:
                        matched = True
                        break
                if not matched:
                    continue
                workflow_product_id = workflow.get("product_id")
                runs = self._runtime_store.list_runs(
                    workflow_id=workflow["workflow_id"]
                )
                if runs:
                    workflow_agent_id = runs[0].get("agent_id")
                break
        product_id = workflow_product_id
        if action_type == "submit_order":
            payload_product = payload.get("product_id")
            if isinstance(payload_product, str) and payload_product:
                product_id = payload_product
        elif action_type == "send_message":
            product_id = workflow_product_id
        if not isinstance(product_id, str) or not product_id:
            return {
                "kill_switch_engaged": self._kill_switch_active(),
                "opted_out": self._is_opted_out(
                    target if action_type == "send_message" else None
                ),
            }
        try:
            product = self._registry.product(product_id).to_dict()
        except KeyError:
            return {
                "kill_switch_engaged": self._kill_switch_active(),
                "product_id": product_id,
            }
        agent_id = workflow_agent_id or self._agent_for_action(action_type)
        owner_id = product.get("owner_id")
        base: dict[str, Any] = {
            "product_id": product_id,
            "agent_id": agent_id,
            "kill_switch_engaged": self._kill_switch_active(),
            "opted_out": self._is_opted_out(
                target if action_type == "send_message" else None
            ),
            "claim_ids": [claim["id"] for claim in product["claims"]],
            "offer_version": product["offer"]["current_price_version"],
            "price_usd": self._current_price(product),
            "agent_daily_cost_usd": (
                self._runtime_store.cost_total(agent_id, _iso_day(now))
                if isinstance(agent_id, str)
                else 0.0
            ),
        }
        if action_type == "send_message":
            person_id = target if isinstance(target, str) else None
            key = action.get("idempotency_key")
            prior = self._prior_touches(person_id, key)
            touch_count = len(prior)
            last_touch: datetime | None = None
            for row in prior:
                stamp = _parse_iso(row.get("created_at"))
                if stamp is not None and (last_touch is None or stamp > last_touch):
                    last_touch = stamp
            days = (
                max(0.0, (now - last_touch).total_seconds() / 86400.0)
                if last_touch is not None
                else 0.0
            )
            base.update(
                {
                    "channel": "email",
                    "icp_match": True,
                    "contact_type": "business",
                    "touch_count": touch_count,
                    "replied_or_bounced": False,
                    "outreach_step": "first_touch" if touch_count == 0 else "follow_up",
                    "days_since_last_touch": days,
                    "limits_stated": True,
                    "quotes_discount": False,
                    "outbound_emails_today": self._outbound_emails_today(now),
                    "template_id": None,
                    "template_approved": False,
                    "first_use_claim_ids": [],
                    "quotes_price": False,
                    "new_claim": False,
                    "forget_requested": False,
                    "escalation_category": None,
                    "promises_custom_work": False,
                    "promises_security_terms": False,
                    "delivery_harness_implied": False,
                    "returning_prospect": False,
                    "resumed_from_memory": True,
                    "reasks_answered_facts": False,
                    "expired_commitment_referenced": False,
                }
            )
        else:
            base.update(
                {
                    "channel": product["delivery"]["channel"],
                    "promises_custom_work": False,
                    "promises_security_terms": False,
                }
            )
        return base

    @staticmethod
    def _normalize_claim_ids(product: Mapping[str, Any], claim_ids: Any) -> list[str]:
        """Map stored prefixed ids to raw registry claim ids for policy.

        Unknown ids are preserved unchanged so both claim validation and
        policy reject them rather than silently dropping them.
        """

        if not isinstance(claim_ids, (list, tuple)):
            return []
        registry_ids = {claim["id"] for claim in product["claims"]}
        product_id = product["id"]
        normalized: list[str] = []
        for raw in claim_ids:
            if not isinstance(raw, str) or not raw.strip():
                continue
            value = raw
            prefix = f"{product_id}:"
            if value not in registry_ids and value.startswith(prefix):
                suffix = value[len(prefix):]
                if suffix in registry_ids:
                    value = suffix
            normalized.append(value)
        return normalized

    def _current_price(self, product: Mapping[str, Any]) -> Any:
        versions = {
            item["version"]: item
            for item in product["offer"]["price_versions"]
        }
        current = versions.get(product["offer"]["current_price_version"])
        if current is None:
            return None
        return current["amount_usd"]

    def _agent_for_action(self, action_type: Any) -> str | None:
        needed = (
            "propose_send_message"
            if action_type == "send_message"
            else "propose_submit_order"
        )
        for agent_id in sorted(self._registry.agents):
            agent = self._registry.agent(agent_id).to_dict()
            if agent.get("status") != "active":
                continue
            if any(tool.get("name") == needed for tool in agent.get("tools", [])):
                return agent_id
        return None

    def _build_policy_context(
        self,
        *,
        agent_id: str,
        product_id: str,
        capability: str,
        plan: Mapping[str, Any],
        inputs: Mapping[str, Any],
        prospect_id: str | None,
        explicit_context: Mapping[str, Any] | None,
        action_type: str,
        target: str,
        key: str,
        now: datetime,
    ) -> dict[str, Any]:
        product = self._registry.product(product_id).to_dict()
        plan_data = plan.get("plan") or {}
        explicit: dict[str, Any] = {}
        if explicit_context:
            if not isinstance(explicit_context, Mapping):
                raise RunError("policy_context must be a mapping")
            explicit.update(deepcopy(dict(explicit_context)))
        supplied = inputs.get("policy_context")
        if supplied is not None:
            if not isinstance(supplied, Mapping):
                raise RunError("inputs.policy_context must be a mapping")
            for k, v in supplied.items():
                if k in explicit and explicit[k] is not None and v is not None and explicit[k] != v:
                    raise RunError(f"conflicting policy_context key {k!r}")
                explicit[k] = deepcopy(v)
        for k in _CONTEXT_KEYS:
            if k in inputs and k not in explicit:
                explicit[k] = deepcopy(inputs[k])

        base: dict[str, Any] = {
            "agent_id": agent_id,
            "product_id": product_id,
            "channel": (
                "email"
                if action_type == "send_message"
                else product["delivery"]["channel"]
            ),
        }
        person_or_target = (
            inputs.get("person_id")
            or prospect_id
            or (target if action_type == "send_message" else None)
        )
        base["kill_switch_engaged"] = self._kill_switch_active()
        base["opted_out"] = self._is_opted_out(
            person_or_target if isinstance(person_or_target, str) else None
        )
        prior = self._prior_touches(
            person_or_target if isinstance(person_or_target, str) else None, key
        )
        last_touch: datetime | None = None
        for row in prior:
            stamp = _parse_iso(row.get("created_at"))
            if stamp is not None and (last_touch is None or stamp > last_touch):
                last_touch = stamp
        derived_days = (
            max(0.0, (now - last_touch).total_seconds() / 86400.0)
            if last_touch is not None
            else 0.0
        )
        store_cost = self._runtime_store.cost_total(agent_id, _iso_day(now))
        explicit_cost = explicit.get("agent_daily_cost_usd")
        if isinstance(explicit_cost, (int, float)) and not isinstance(explicit_cost, bool):
            store_cost = max(store_cost, float(explicit_cost))
        ledger_emails = self._outbound_emails_today(now)
        explicit_emails = explicit.get("outbound_emails_today")
        if isinstance(explicit_emails, int) and not isinstance(explicit_emails, bool):
            ledger_emails = max(ledger_emails, explicit_emails)
        base.update(
            {
                "claim_ids": (
                    self._normalize_claim_ids(
                        product,
                        explicit.get("claim_ids", plan_data.get("claim_ids") or []),
                    )
                    if isinstance(
                        explicit.get("claim_ids", plan_data.get("claim_ids") or []),
                        (list, tuple),
                    )
                    else explicit.get("claim_ids", plan_data.get("claim_ids") or [])
                ),
                "offer_version": explicit.get(
                    "offer_version", plan_data.get("offer_version")
                ),
                "price_usd": explicit.get("price_usd", plan_data.get("price_usd")),
                "agent_daily_cost_usd": store_cost,
                "outbound_emails_today": ledger_emails,
                "promises_custom_work": explicit.get("promises_custom_work", False),
                "promises_security_terms": explicit.get(
                    "promises_security_terms", False
                ),
            }
        )
        if action_type == "send_message":
            touch_count = explicit.get("touch_count")
            if touch_count is None:
                touch_count = len(prior)
            outreach_step = explicit.get("outreach_step")
            if outreach_step is None:
                if capability in ("first_touch", "follow_up"):
                    outreach_step = capability
                else:
                    # Leave malformed touch_count values intact so the policy
                    # evaluator fails closed on them instead of raising here.
                    outreach_step = "first_touch" if touch_count == 0 else "follow_up"
            days_value = explicit.get("days_since_last_touch")
            if days_value is None:
                days_value = derived_days
            memory_ids = [
                item.get("record_id")
                for item in (plan.get("context") or [])
                if isinstance(item, Mapping) and item.get("record_id")
            ]
            defaults = {
                "icp_match": True,
                "contact_type": "business",
                "touch_count": touch_count,
                "replied_or_bounced": False,
                "outreach_step": outreach_step,
                "days_since_last_touch": days_value,
                "limits_stated": True,
                "quotes_discount": False,
                "first_use_claim_ids": [],
                "quotes_price": False,
                "new_claim": False,
                "template_id": None,
                "template_approved": False,
                "forget_requested": False,
                "escalation_category": None,
                "delivery_harness_implied": False,
                "returning_prospect": False,
                "resumed_from_memory": bool(memory_ids),
                "reasks_answered_facts": False,
                "expired_commitment_referenced": False,
            }
            for k, v in defaults.items():
                base[k] = explicit.get(k, v)
            template_id = explicit.get("template_id")
            if template_id is not None:
                base["template_id"] = template_id
                base["template_approved"] = explicit.get("template_approved", False)
        # Caller-supplied non-authoritative extras (e.g. tool_name) may be
        # carried through; safety-critical authoritative fields above win.
        for key_name, value in explicit.items():
            if key_name in ("kill_switch_engaged", "opted_out", "agent_id", "product_id"):
                continue
            base.setdefault(key_name, value)
        return base

    def _use_policy_context(self, context: Mapping[str, Any] | None):
        if context is None:
            return nullcontext()
        token = self._active_policy_context.set(dict(context))
        return _ContextReset(self._active_policy_context, token)

    # ------------------------------------------------------------- workflows

    def _action_identity(
        self,
        *,
        capability: str,
        inputs: Mapping[str, Any],
        plan: Mapping[str, Any] | None,
        run_id: str,
        prospect_id: str | None,
        product_id: str,
    ) -> tuple[str, str, str]:
        if capability in _ORDER_CAPABILITIES:
            plan_data = (plan or {}).get("plan") or {}
            kind = "new_product" if capability == "pilot_order" else "change"
            pilot_id = (
                inputs.get("pilot_id")
                or plan_data.get("pilot_id")
                or f"pilot-{product_id}"
            )
            identifiers = order_identifiers(
                pilot_id=pilot_id,
                product_id=product_id,
                kind=kind,
                approval_id=inputs.get("approval_id"),
            )
            return "submit_order", pilot_id, identifiers["idempotency_key"]
        if capability in _MESSAGE_CAPABILITIES:
            message_id = inputs.get("message_id") or f"{run_id}-msg"
            person_id = inputs.get("person_id") or prospect_id or plan_data_person(plan)
            return "send_message", person_id or "", message_idempotency_key(message_id)
        return "diagnostic_plan", prospect_id or product_id, f"diagnostic-{run_id}"

    def _workflow_steps(
        self,
        *,
        capability: str,
        actions: tuple[str, str, str],
    ) -> list[dict[str, Any]]:
        action_type, target, key = actions
        if capability == "diagnostic_plan":
            return [
                {"id": "prepare", "kind": "internal"},
                {"id": "produce", "kind": "internal"},
            ]
        return [
            {"id": "prepare", "kind": "internal"},
            {
                "id": "act",
                "kind": "external",
                "action": action_type,
                "target": target,
                "idempotency_key": key,
            },
            {"id": "record", "kind": "internal"},
        ]

    def _drive_workflow(self, workflow_id: str) -> dict[str, Any]:
        for _ in range(16):
            workflow = self._workflow_manager.get(workflow_id)
            state = workflow["state"]
            if state in _TERMINAL_WORKFLOW_STATES or state in (
                "waiting_external",
                "waiting_approval",
                "paused",
            ):
                return workflow
            if state in ("pending", "running"):
                self._workflow_manager.advance(workflow_id)
                continue
            return workflow
        return self._workflow_manager.get(workflow_id)

    def _block_workflow(
        self, workflow_id: str, reason: str, *, step_id: str | None = None
    ) -> dict[str, Any] | None:
        try:
            workflow = self._workflow_manager.get(workflow_id)
        except Exception:
            return None
        if workflow["state"] in _TERMINAL_WORKFLOW_STATES:
            return workflow
        chosen = step_id
        if chosen is None:
            for step in workflow["steps"]:
                if step["status"] in ("running", "pending"):
                    chosen = step["step_id"]
                    if step["status"] == "running":
                        break
        if chosen is None:
            chosen = workflow["steps"][-1]["step_id"]
        try:
            return self._workflow_manager.block_workflow(workflow_id, chosen, reason)
        except Exception:
            return None

    def _reconcile_workflow_outcome(
        self,
        workflow_id: str,
        *,
        key: str,
        outcome: Mapping[str, Any],
    ) -> dict[str, Any]:
        workflow = self._workflow_manager.get(workflow_id)
        if workflow["state"] in _TERMINAL_WORKFLOW_STATES:
            return workflow
        row = next(
            (r for r in self._ledger_rows() if r.get("idempotency_key") == key),
            None,
        )
        if row is None:
            reason = outcome.get("reason") or "blocked_before_ledger"
            return self._block_workflow(workflow_id, str(reason)) or workflow
        if workflow["state"] == "waiting_external":
            self._workflow_manager.reconcile_external(workflow_id)
        else:
            # Step may have crashed before transitioning; fail closed.
            self._block_workflow(workflow_id, "workflow_not_waiting_external")
        return self._drive_workflow(workflow_id)

    # ------------------------------------------------------------- execution

    def run(
        self,
        *,
        agent_id: str,
        product_id: str,
        capability: str,
        inputs: Mapping[str, Any] | None = None,
        prospect_id: str | None = None,
        run_id: str | None = None,
        correlation_id: str | None = None,
        step_cost_usd: float = 0.0,
        policy_context: Mapping[str, Any] | None = None,
    ) -> RunResult:
        """Plan then execute one capability through the control plane."""

        if isinstance(step_cost_usd, bool) or not isinstance(step_cost_usd, (int, float)):
            raise RunError("step_cost_usd must be a number >= 0")
        if not math.isfinite(float(step_cost_usd)) or float(step_cost_usd) < 0:
            raise RunError("step_cost_usd must be a finite number >= 0")
        step_cost_usd = float(step_cost_usd)
        if inputs is not None and not isinstance(inputs, Mapping):
            raise RunError("inputs must be a mapping")
        if policy_context is not None and not isinstance(policy_context, Mapping):
            raise RunError("policy_context must be a mapping")
        if isinstance(inputs, Mapping) and "policy_context" in inputs:
            supplied_policy_context = inputs.get("policy_context")
            if supplied_policy_context is not None and not isinstance(
                supplied_policy_context, Mapping
            ):
                raise RunError("inputs.policy_context must be a mapping")
        if prospect_id is None and isinstance(inputs, Mapping):
            for candidate_key in ("person_id", "prospect_id"):
                candidate = inputs.get(candidate_key)
                if isinstance(candidate, str) and candidate.strip():
                    prospect_id = candidate
                    break
        correlation_id = correlation_id or uuid.uuid4().hex
        try:
            product = self._registry.product(product_id).to_dict()
            agent = self._registry.agent(agent_id).to_dict()
        except KeyError as exc:
            raise RunError(f"unknown registry entry: {exc}") from None
        owner_id = product["owner_id"]
        run_id = run_id or (
            "run-"
            + sha256_hex(
                {
                    "agent": agent_id,
                    "capability": capability,
                    "product": product_id,
                    "correlation_id": correlation_id,
                }
            )[:24]
        )
        workflow_id = f"wf-{run_id}"
        self._runtime_store.create_run(
            run_id,
            agent_id=agent_id,
            agent_version=agent.get("version"),
            product_id=product_id,
            owner_id=owner_id,
            workflow_id=workflow_id,
            correlation_id=correlation_id,
            registry_hash=self._registry.version_hash,
        )
        self._trace(
            run_id,
            "run_started",
            {
                "agent_id": agent_id,
                "product_id": product_id,
                "capability": capability,
                "workflow_id": workflow_id,
                "registry_hash": self._registry.version_hash,
            },
        )

        def finish(
            status: str,
            reason: str | None,
            plan: dict[str, Any] | None,
            outcome: dict[str, Any] | None,
            *,
            policy_ctx: dict[str, Any] | None = None,
            audit_event: str | None = None,
        ) -> RunResult:
            wf = None
            try:
                wf = self._workflow_manager.get(workflow_id)
            except Exception:
                wf = None
            self._runtime_store.finish_run(run_id, status=status, reason=reason)
            self._runtime_store.audit(
                event=audit_event or f"run_{status}",
                run_id=run_id,
                details={
                    "reason": reason,
                    "action": outcome.get("action") if outcome else capability,
                    "workflow_id": workflow_id,
                    "workflow_state": wf["state"] if wf else None,
                },
                correlation_id=correlation_id,
            )
            trace_now = self._runtime_store.get_trace(run_id)
            return RunResult(
                run_id,
                status,
                reason,
                plan,
                outcome,
                trace_now,
                workflow_id=workflow_id if wf is not None else None,
                workflow_state=wf["state"] if wf else None,
                policy_context=policy_ctx,
            )

        # Kill switch stops runs, planning-dependent model calls and external
        # actions before any work begins (R-14).
        if self._kill_switch_active():
            self._trace(run_id, "kill_switch_blocked", {"reason": "kill_switch_active"})
            self._runtime_store.audit(
                event="run_blocked",
                run_id=run_id,
                details={"reason": "kill_switch_active", "agent_id": agent_id},
                correlation_id=correlation_id,
            )
            return finish(
                "blocked", "kill_switch_active", None, None, audit_event="run_blocked"
            )

        try:
            self._cost_check(agent_id, step_cost_usd, owner_id=owner_id)
        except BudgetExceededError as exc:
            self._trace(run_id, "budget_blocked", {"reason": str(exc)})
            self._runtime_store.audit(
                event="run_blocked",
                run_id=run_id,
                details={
                    "reason": "budget_exceeded",
                    "agent_id": agent_id,
                    "requested_cost_usd": step_cost_usd,
                },
                correlation_id=correlation_id,
            )
            return finish(
                "blocked", "budget_exceeded", None, None, audit_event="run_blocked"
            )

        exec_inputs = self._executor_inputs(
            agent_id=agent_id, inputs=inputs, prospect_id=prospect_id
        )

        # Optional read-only deterministic tool call (no consequential tool).
        if self._tool_provider is not None:
            try:
                tool_result = self._tool_provider.call(
                    "read_product", {"product_id": product_id}
                )
                self._trace(
                    run_id,
                    "tool_read_completed",
                    {
                        "tool": "read_product",
                        "product_id": product_id,
                        "product_version": (
                            tool_result.get("version")
                            if isinstance(tool_result, Mapping)
                            else None
                        ),
                    },
                )
            except Exception as exc:
                self._trace(run_id, "tool_read_failed", {"error_type": type(exc).__name__})

        # Planning (deterministic, no outbound effect, no model call).
        plan = self._plan_capability(
            agent_id=agent_id,
            product_id=product_id,
            capability=capability,
            exec_inputs=exec_inputs,
            prospect_id=prospect_id,
        )
        if plan["plan_status"] != "planned":
            self._trace(run_id, "plan_rejected", {"reason": plan["reason"]})
            self._runtime_store.audit(
                event="run_blocked",
                run_id=run_id,
                details={"reason": plan["reason"], "stage": "planning"},
                correlation_id=correlation_id,
            )
            return finish(
                "blocked", plan["reason"], plan, None, audit_event="run_blocked"
            )
        self._trace(
            run_id,
            "plan_completed",
            {
                "capability": capability,
                "product_id": product_id,
                "product_version": plan["product_version"],
                "offer_version": plan["plan"]["offer_version"],
                "price_usd": plan["plan"]["price_usd"],
                "claim_ids": plan["plan"]["claim_ids"],
            },
        )

        # Deterministic fake model draft for message capabilities. The kill
        # switch and budget are checked immediately before the call.
        model_cost = 0.0
        if self._model_provider is not None and capability in _MESSAGE_CAPABILITIES:
            if self._kill_switch_active():
                self._trace(run_id, "kill_switch_blocked", {"reason": "kill_switch_active"})
                return finish(
                    "blocked",
                    "kill_switch_active",
                    plan,
                    None,
                    audit_event="run_blocked",
                )
            # Pre-check the provider's declared simulated cost so a call that
            # would immediately exceed the agent/owner daily cap is blocked
            # before the model provider is invoked.
            estimated_model_cost = getattr(
                self._model_provider, "simulated_cost_usd", 0.0
            )
            if (
                not isinstance(estimated_model_cost, bool)
                and isinstance(estimated_model_cost, (int, float))
                and math.isfinite(float(estimated_model_cost))
                and float(estimated_model_cost) >= 0
            ):
                try:
                    self._cost_check(
                        agent_id,
                        step_cost_usd + float(estimated_model_cost),
                        owner_id=owner_id,
                    )
                except BudgetExceededError as exc:
                    self._trace(run_id, "budget_blocked", {"reason": str(exc)})
                    self._runtime_store.audit(
                        event="run_blocked",
                        run_id=run_id,
                        details={
                            "reason": "budget_exceeded",
                            "agent_id": agent_id,
                            "requested_cost_usd": step_cost_usd
                            + float(estimated_model_cost),
                        },
                        correlation_id=correlation_id,
                    )
                    return finish(
                        "blocked",
                        "budget_exceeded",
                        plan,
                        None,
                        audit_event="run_blocked",
                    )
            product_claims = {
                claim["id"]: claim["statement"] for claim in product["claims"]
            }
            plan_claim_ids = list(plan["plan"].get("claim_ids") or [])
            task = {
                "capability": capability,
                "agent_id": agent_id,
                "product_id": product_id,
                "product_name": product.get("name"),
                "prospect_id": prospect_id or exec_inputs.get("person_id"),
                "offer_version": plan["plan"].get("offer_version"),
                "price_usd": plan["plan"].get("price_usd"),
                "subject": exec_inputs.get("subject"),
                "body": exec_inputs.get("body"),
                "claim_ids": plan_claim_ids,
                "claim_statements": [
                    product_claims[cid]
                    for cid in plan_claim_ids
                    if cid in product_claims
                ],
                "context_manifest": {
                    "content_hash": (plan.get("plan") or {}).get(
                        "context_manifest", {}
                    ).get("content_hash"),
                    "source_record_ids": (plan.get("plan") or {}).get(
                        "context_manifest", {}
                    ).get("source_record_ids", []),
                },
            }
            try:
                draft = self._model_provider.complete(task)
                if not isinstance(draft, Mapping):
                    raise RunError("model provider returned a non-mapping draft")
                draft_copy = dict(draft)
            except Exception as exc:
                self._trace(
                    run_id,
                    "model_failed",
                    {"error_type": type(exc).__name__},
                )
                self._runtime_store.audit(
                    event="run_blocked",
                    run_id=run_id,
                    details={"reason": "model_error", "agent_id": agent_id},
                    correlation_id=correlation_id,
                )
                return finish(
                    "blocked", "model_error", plan, None, audit_event="run_blocked"
                )
            draft_cost = draft_copy.get("simulated_cost_usd", 0.0)
            if isinstance(draft_cost, bool) or not isinstance(draft_cost, (int, float)):
                draft_cost = 0.0
            if math.isfinite(float(draft_cost)) and float(draft_cost) >= 0:
                model_cost = float(draft_cost)
            for field_name in ("subject", "body"):
                existing_value = exec_inputs.get(field_name)
                if isinstance(existing_value, str) and existing_value.strip():
                    # Explicit caller-provided fields win so an approval bound
                    # to them remains stable; the model only fills drafts.
                    continue
                if isinstance(draft_copy.get(field_name), str) and draft_copy[field_name].strip():
                    exec_inputs[field_name] = draft_copy[field_name]
            draft_claims = draft_copy.get("claim_ids")
            if isinstance(draft_claims, (list, tuple)) and all(
                isinstance(cid, str) and cid.strip() for cid in draft_claims
            ):
                plan["plan"]["claim_ids"] = list(draft_claims)
            self._trace(
                run_id,
                "model_draft_completed",
                {
                    "model": draft_copy.get("model"),
                    "simulated_cost_usd": model_cost,
                    "claim_ids": plan["plan"].get("claim_ids", []),
                },
            )

        # Re-check combined budget before any execution or cost recording.
        total_cost = step_cost_usd + model_cost
        try:
            self._cost_check(agent_id, total_cost, owner_id=owner_id)
        except BudgetExceededError as exc:
            self._trace(run_id, "budget_blocked", {"reason": str(exc)})
            self._runtime_store.audit(
                event="run_blocked",
                run_id=run_id,
                details={
                    "reason": "budget_exceeded",
                    "agent_id": agent_id,
                    "requested_cost_usd": total_cost,
                },
                correlation_id=correlation_id,
            )
            return finish(
                "blocked", "budget_exceeded", plan, None, audit_event="run_blocked"
            )

        # Claims validation before any outbound message or pilot/change order
        # (R-04/R-05). Raw registry ids and stored prefixed ids both work.
        action_type, target, key = self._action_identity(
            capability=capability,
            inputs=exec_inputs,
            plan=plan,
            run_id=run_id,
            prospect_id=prospect_id,
            product_id=product_id,
        )
        requested_claim_ids: Any = None
        if isinstance(policy_context, Mapping) and "claim_ids" in policy_context:
            requested_claim_ids = policy_context["claim_ids"]
        if requested_claim_ids is None and "claim_ids" in exec_inputs:
            requested_claim_ids = exec_inputs["claim_ids"]
        supplied_ctx = exec_inputs.get("policy_context")
        if (
            requested_claim_ids is None
            and isinstance(supplied_ctx, Mapping)
            and "claim_ids" in supplied_ctx
        ):
            requested_claim_ids = supplied_ctx["claim_ids"]
        selected_claim_ids = (
            requested_claim_ids
            if requested_claim_ids is not None
            else (plan["plan"].get("claim_ids") or [])
        )
        if isinstance(selected_claim_ids, (list, tuple)):
            claim_ids = self._normalize_claim_ids(product, selected_claim_ids)
        else:
            claim_ids = selected_claim_ids
        if isinstance(claim_ids, list):
            plan["plan"]["claim_ids"] = list(claim_ids)
        claims_action = (
            "submit_order"
            if action_type == "submit_order"
            else ("diagnostic_plan" if action_type == "diagnostic_plan" else "send_message")
        )
        try:
            validation = self._claim_store.validate_claims(
                product_id,
                claim_ids,
                action=claims_action,
                target=target or product_id,
                correlation_id=correlation_id,
            )
        except ClaimsError as exc:
            self._trace(
                run_id,
                "claims_blocked",
                {"reason": "invalid_claim_inputs", "error_type": type(exc).__name__},
            )
            self._runtime_store.audit(
                event="run_blocked",
                run_id=run_id,
                details={
                    "reason": "claims_invalid",
                    "stage": "claims_validation",
                    "error_type": type(exc).__name__,
                },
                correlation_id=correlation_id,
            )
            return finish(
                "blocked",
                "claims_invalid",
                plan,
                {"action": action_type, "status": "blocked", "reason": "claims_invalid"},
                audit_event="run_blocked",
            )
        self._trace(
            run_id,
            "claims_validated",
            {
                "action": claims_action,
                "supported": [c["claim_id"] for c in validation["supported"]],
                "rejected": [
                    {"claim_id": r["claim_id"], "reason": r["reason"]}
                    for r in validation["rejected"]
                ],
            },
        )
        if not validation["allowed"]:
            self._trace(
                run_id,
                "claims_blocked",
                {
                    "rejected": [
                        {"claim_id": r["claim_id"], "reason": r["reason"]}
                        for r in validation["rejected"]
                    ]
                },
            )
            self._runtime_store.audit(
                event="run_blocked",
                run_id=run_id,
                details={
                    "reason": "claims_invalid",
                    "stage": "claims_validation",
                    "rejected": [
                        {"claim_id": r["claim_id"], "reason": r["reason"]}
                        for r in validation["rejected"]
                    ],
                },
                correlation_id=correlation_id,
            )
            return finish(
                "blocked",
                "claims_invalid",
                plan,
                {
                    "action": action_type,
                    "status": "blocked",
                    "reason": "claims_invalid",
                },
                audit_event="run_blocked",
            )

        try:
            policy_ctx = self._build_policy_context(
                agent_id=agent_id,
                product_id=product_id,
                capability=capability,
                plan=plan,
                inputs=exec_inputs,
                prospect_id=prospect_id,
                explicit_context=policy_context,
                action_type=action_type,
                target=target,
                key=key,
                now=self._now(),
            )
        except RunError as exc:
            self._trace(
                run_id,
                "policy_context_invalid",
                {"error_type": type(exc).__name__},
            )
            self._runtime_store.audit(
                event="run_blocked",
                run_id=run_id,
                details={
                    "reason": "invalid_policy_context",
                    "stage": "policy_context",
                },
                correlation_id=correlation_id,
            )
            return finish(
                "blocked",
                "invalid_policy_context",
                plan,
                {"action": action_type, "status": "blocked", "reason": "invalid_policy_context"},
                audit_event="run_blocked",
            )

        # Persist durable workflow before the consequential execution step.
        workflow_steps = self._workflow_steps(
            capability=capability, actions=(action_type, target, key)
        )
        self._workflow_manager.create(
            workflow_id,
            type=capability,
            version=product.get("version") or "1.0.0",
            product_id=product_id,
            owner_id=owner_id,
            correlation_id=correlation_id,
            steps=workflow_steps,
        )
        self._trace(
            run_id,
            "workflow_created",
            {
                "workflow_id": workflow_id,
                "steps": [step["id"] for step in workflow_steps],
                "idempotency_key": key,
            },
        )
        # Complete the deterministic prepare step and save a checkpoint.
        if capability == "diagnostic_plan":
            # Internal-only workflow: drive to completion after checks.
            pass
        else:
            self._drive_workflow(workflow_id)

        # Charge the simulated cost after checks, before execution.
        if total_cost > 0:
            self._runtime_store.record_cost(
                agent_id=agent_id,
                day=_iso_day(self._now()),
                simulated_cost_usd=total_cost,
                reason=f"step:{capability}",
                run_id=run_id,
                correlation_id=correlation_id,
            )

        outcome: dict[str, Any]
        if capability == "diagnostic_plan":
            outcome = self._execute_diagnostic(
                run_id=run_id,
                correlation_id=correlation_id,
                product=product,
            )
            self._drive_workflow(workflow_id)
        else:
            # Advance to the external step (running, waiting_external).
            self._drive_workflow(workflow_id)
            with self._use_policy_context(policy_ctx):
                try:
                    outcome = self._execute_capability(
                        run_id=run_id,
                        correlation_id=correlation_id,
                        agent_id=agent_id,
                        product_id=product_id,
                        capability=capability,
                        plan=plan,
                        inputs=exec_inputs,
                        prospect_id=prospect_id,
                    )
                except Exception as exc:
                    # Malformed requests fail closed; process-level crashes
                    # (BaseException, e.g. SimulatedCrash) still propagate so
                    # recovery can reconcile the durable state.
                    self._trace(
                        run_id,
                        "control_plane_error",
                        {"error_type": type(exc).__name__},
                    )
                    outcome = {
                        "action": action_type,
                        "status": "blocked",
                        "reason": "invalid_request",
                    }
            self._trace(
                run_id,
                "control_plane_outcome",
                {
                    "action": outcome.get("action"),
                    "status": outcome.get("status"),
                    "reason": outcome.get("reason"),
                    "idempotency_key": outcome.get("idempotency_key"),
                    "external_ref": outcome.get("external_ref"),
                    "order_id": outcome.get("order_id"),
                    "live": outcome.get("live"),
                },
            )
            self._reconcile_workflow_outcome(
                workflow_id, key=key, outcome=outcome
            )

        status = "completed" if outcome.get("status") == "confirmed" else (
            "blocked" if outcome.get("status") == "blocked" else "failed"
        )
        reason = outcome.get("reason")
        if outcome.get("status") == "uncertain":
            status = "failed"
            reason = reason or "in_flight_unconfirmed"
        return finish(
            status,
            reason,
            plan,
            outcome,
            policy_ctx=policy_ctx,
            audit_event=f"run_{status}",
        )

    # ------------------------------------------------------- capability execution

    def _execute_diagnostic(
        self, *, run_id: str, correlation_id: str, product: Mapping[str, Any]
    ) -> dict[str, Any]:
        outcome = {
            "action": "diagnostic_plan",
            "status": "confirmed",
            "reason": None,
            "owner_run_only": True,
            "checklist": list(product["delivery"]["operations"]),
            "correlation_id": correlation_id,
        }
        self._trace(
            run_id,
            "diagnostic_outcome",
            {"status": "confirmed", "owner_run_only": True},
        )
        return outcome

    def _execute_capability(
        self,
        *,
        run_id: str,
        correlation_id: str,
        agent_id: str,
        product_id: str,
        capability: str,
        plan: Mapping[str, Any],
        inputs: Mapping[str, Any],
        prospect_id: str | None,
    ) -> dict[str, Any]:
        product = self._registry.product(product_id).to_dict()
        if capability in _ORDER_CAPABILITIES:
            approval_id = inputs.get("approval_id")
            kind = "new_product" if capability == "pilot_order" else "change"
            plan_data = plan.get("plan") or {}
            request = _order_request(
                capability=capability,
                product_id=product_id,
                inputs=inputs,
                plan_data=plan_data,
                now_iso=_iso_now(self._now()),
            )
            if request is None:
                return {
                    "action": "submit_order",
                    "status": "blocked",
                    "reason": "invalid_world",
                }
            self._trace(
                run_id,
                "order_intent_prepared",
                {
                    "pilot_id": request["pilot_id"],
                    "kind": kind,
                    "approval_id": approval_id,
                    "offer_version": plan["plan"]["offer_version"],
                    "idempotency_key": order_identifiers(
                        pilot_id=request["pilot_id"],
                        product_id=product_id,
                        kind=kind,
                        approval_id=approval_id,
                    )["idempotency_key"],
                },
            )
            outcome = self._control_plane.submit_pilot_order(request)
            self._trace(
                run_id,
                "order_outcome",
                {
                    "status": outcome.get("status"),
                    "reason": outcome.get("reason"),
                    "order_id": outcome.get("order_id"),
                    "live": outcome.get("live"),
                    "idempotency_key": outcome.get("idempotency_key"),
                },
            )
            return outcome
        if capability == "diagnostic_plan":
            return self._execute_diagnostic(
                run_id=run_id, correlation_id=correlation_id, product=product
            )
        if capability in _MESSAGE_CAPABILITIES:
            request = _message_request(
                run_id=run_id, inputs=inputs, prospect_id=prospect_id
            )
            if request is None:
                return {
                    "action": "send_message",
                    "status": "blocked",
                    "reason": "missing_target",
                }
            self._trace(
                run_id,
                "message_intent_prepared",
                {
                    "message_id": request["message_id"],
                    "person_id": request["person_id"],
                    "claim_ids": plan["plan"].get("claim_ids", []),
                    "offer_version": plan["plan"].get("offer_version"),
                    "idempotency_key": message_idempotency_key(request["message_id"]),
                },
            )
            outcome = self._control_plane.dispatch_message(request)
            self._trace(
                run_id,
                "message_outcome",
                {
                    "status": outcome.get("status"),
                    "reason": outcome.get("reason"),
                    "external_ref": outcome.get("external_ref"),
                    "idempotency_key": outcome.get("idempotency_key"),
                },
            )
            return outcome
        return {
            "action": capability,
            "status": "blocked",
            "reason": "unsupported_capability",
        }

    # ------------------------------------------------------------- sessions

    def start_session(
        self,
        *,
        run_id: str,
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        """Open a durable operator session in the runtime store (idempotent).

        The session is a ``runtime_runs`` row (agent ``lead``) traced with
        ``session_started`` and audited. It performs no external call, no
        model call and no control-plane dispatch.
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise RunError("run_id must be a non-empty string")
        try:
            return self._runtime_store.get_run(run_id)
        except Exception:
            pass
        resolved_owner = owner_id if isinstance(owner_id, str) and owner_id.strip() else None
        product_id: str | None = None
        for candidate in sorted(self._registry.products):
            try:
                product = self._registry.products[candidate].to_dict()
            except Exception:
                continue
            if resolved_owner is None:
                resolved_owner = product.get("owner_id")
            if product.get("status") == "live":
                product_id = candidate
                break
        if not resolved_owner:
            raise RunError("owner_id is required to start an operator session")
        agent_version = None
        try:
            agent_version = self._registry.agent("lead").to_dict().get("version")
        except Exception:
            agent_version = None
        created = self._runtime_store.create_run(
            run_id,
            agent_id="lead",
            agent_version=agent_version,
            product_id=product_id,
            owner_id=resolved_owner,
            workflow_id=f"session-{run_id}",
            correlation_id=run_id,
            registry_hash=self._registry.version_hash,
            status="running",
        )
        self._trace(
            run_id,
            "session_started",
            {
                "agent_id": "lead",
                "owner_id": resolved_owner,
                "product_id": product_id,
                "registry_hash": self._registry.version_hash,
            },
        )
        self._runtime_store.audit(
            event="operator_session_started",
            run_id=run_id,
            details={"owner_id": resolved_owner, "product_id": product_id},
            correlation_id=run_id,
        )
        return created

    def finish_session(
        self, run_id: str, *, reason: str = "stopped"
    ) -> dict[str, Any] | None:
        """Close a durable operator session run (idempotent)."""
        if not isinstance(run_id, str) or not run_id.strip():
            return None
        try:
            row = self._runtime_store.get_run(run_id)
        except Exception:
            return None
        if row.get("status") != "running":
            return row
        safe_reason = str(reason)[:200]
        self._trace(run_id, "session_finished", {"reason": safe_reason})
        finished = self._runtime_store.finish_run(
            run_id, status="completed", reason=safe_reason
        )
        self._runtime_store.audit(
            event="operator_session_finished",
            run_id=run_id,
            details={"reason": safe_reason},
            correlation_id=run_id,
        )
        return finished

    # ------------------------------------------------------------- recovery

    def recover(self, *, worker_id: str = "recovery-worker") -> dict[str, Any]:
        """Recover interrupted workflows and control-plane work.

        1. Reclaim expired workflow leases (simulating a dead worker).
        2. Recover the control plane's unfinished ledger rows under the
           policy gate (uncertain mail is never resent; orders reconcile
           via status; denied work stays blocked).
        3. Recover each non-terminal workflow from its last verified
           checkpoint; external steps reconcile against the ledger and are
           never re-sent.
        """

        expired = self._workflow_store.reclaim_expired_leases()
        if expired:
            self._runtime_store.audit(
                event="leases_reclaimed",
                details={"lease_ids": expired, "worker_id": worker_id},
            )
        # Work that is paused, waiting for an owner approval, or otherwise not
        # actively executing must not have queued control-plane work
        # auto-executed on recovery; its external keys are excluded from
        # control-plane reconciliation.
        held_keys: set[str] = set()
        for workflow in self._workflow_store.list_workflows():
            if workflow["state"] in ("running", "waiting_external"):
                continue
            for step in workflow.get("steps", []):
                spec = step.get("spec") if isinstance(step, Mapping) else None
                if isinstance(spec, Mapping) and isinstance(spec.get("idempotency_key"), str):
                    held_keys.add(spec["idempotency_key"])
        control_plane_results: list[dict[str, Any]] = []
        recover_fn = getattr(self._control_plane, "recover_in_flight", None)
        if callable(recover_fn):
            try:
                cp_recovered = recover_fn(skip_idempotency_keys=held_keys)
            except TypeError:
                cp_recovered = recover_fn()
            for result in cp_recovered:
                if isinstance(result, Mapping):
                    control_plane_results.append(dict(result))
        if control_plane_results:
            self._runtime_store.audit(
                event="control_plane_recovery",
                details={
                    "count": len(control_plane_results),
                    "outcomes": [
                        {
                            "action": r.get("action"),
                            "target": r.get("target"),
                            "idempotency_key": r.get("idempotency_key"),
                            "status": r.get("status"),
                            "reason": r.get("reason"),
                        }
                        for r in control_plane_results
                    ],
                },
            )
        recovered: list[dict[str, Any]] = []
        for workflow in self._workflow_store.list_workflows():
            workflow_id = workflow["workflow_id"]
            if workflow["state"] in _TERMINAL_WORKFLOW_STATES:
                continue
            lease = None
            try:
                lease = self._workflow_store.claim_lease(
                    workflow_id, worker_id=worker_id, lease_seconds=60
                )
            except Exception as exc:
                self._runtime_store.audit(
                    event="workflow_recovery_failed",
                    details={
                        "workflow_id": workflow_id,
                        "error": f"{type(exc).__name__}: {exc}",
                        "worker_id": worker_id,
                        "stage": "lease_claim",
                    },
                )
                continue
            if lease is None:
                self._runtime_store.audit(
                    event="workflow_recovery_skipped",
                    details={
                        "workflow_id": workflow_id,
                        "reason": "lease_not_acquired",
                        "worker_id": worker_id,
                    },
                )
                continue
            try:
                result = self._workflow_manager.recover_workflow(workflow_id)
                recovered.append(
                    {
                        "workflow_id": workflow_id,
                        "state": result["state"],
                    }
                )
                self._runtime_store.audit(
                    event="workflow_recovered",
                    details={
                        "workflow_id": workflow_id,
                        "state": result["state"],
                        "worker_id": worker_id,
                        "lease_id": lease.get("lease_id"),
                    },
                )
            except Exception as exc:
                recovered.append(
                    {
                        "workflow_id": workflow_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                self._runtime_store.audit(
                    event="workflow_recovery_failed",
                    details={
                        "workflow_id": workflow_id,
                        "error": f"{type(exc).__name__}: {exc}",
                        "worker_id": worker_id,
                    },
                )
            finally:
                try:
                    self._workflow_store.release_lease(
                        lease["lease_id"], worker_id=worker_id
                    )
                except Exception:
                    pass
        # Update runtime runs whose workflow has been recovered.
        final_states = {
            item["workflow_id"]: item.get("state")
            for item in recovered
            if "workflow_id" in item
        }
        if final_states:
            for workflow_id, state in final_states.items():
                for run in self._runtime_store.list_runs(workflow_id=workflow_id):
                    if run["status"] != "running":
                        continue
                    try:
                        self._runtime_store.finish_run(
                            run["run_id"],
                            status="recovered",
                            reason=f"workflow_{state}",
                        )
                        self._runtime_store.audit(
                            event="run_recovered",
                            run_id=run["run_id"],
                            details={
                                "workflow_id": workflow_id,
                                "workflow_state": state,
                                "worker_id": worker_id,
                            },
                            correlation_id=run.get("correlation_id"),
                        )
                    except Exception as exc:
                        self._runtime_store.audit(
                            event="run_recovery_failed",
                            run_id=run["run_id"],
                            details={"error": f"{type(exc).__name__}: {exc}"},
                            correlation_id=run.get("correlation_id"),
                        )
        return {
            "expired_leases": expired,
            "control_plane_results": control_plane_results,
            "workflows": recovered,
        }


class _ContextReset:
    """Reset a ContextVar token on exit."""

    def __init__(self, var, token) -> None:
        self._var = var
        self._token = token

    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc, tb):
        self._var.reset(self._token)
        return False


def plan_data_person(plan: Mapping[str, Any] | None) -> str | None:
    """Return a prospect/person id from an executor plan when present."""

    if not isinstance(plan, Mapping):
        return None
    inner = plan.get("plan")
    if isinstance(inner, Mapping):
        person = inner.get("prospect_id") or inner.get("person_id")
        if isinstance(person, str):
            return person
    person = plan.get("prospect_id")
    return person if isinstance(person, str) else None
