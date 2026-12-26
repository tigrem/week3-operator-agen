"""LangGraph orchestration layer for the operator workflow.

This module adds a durable, resumable orchestration graph *around* the
existing operator architecture; it never replaces it:

* planning, capability resolution and dispatch still run through
  :class:`operator_agent.runtime.RuntimeRunner` and the shared
  registry-driven :class:`operator_agent.executor.SharedExecutor`;
* every consequential action still goes through
  :class:`operator_agent.control_plane.ControlPlane`, whose policy gate,
  approval binding/expiry, opt-out, kill switch, idempotency ledger and
  audit log remain authoritative;
* the graph only adds durable workflow state (LangGraph ``SqliteSaver``
  checkpoints keyed by a stable ``thread_id``), an explicit owner-approval
  interrupt/resume boundary, bounded retries and idempotent node replay.

Safety invariants enforced here:

* A blocked run whose outcome is ``approval_required`` pauses at an
  ``interrupt()`` and performs no external side effect.
* Recording an owner approval only happens after the interrupt is resumed
  with a well-formed decision (``approve`` / ``refuse``); unknown or
  malformed decisions fail closed.
* After approval the graph routes *back through the full runtime*, so the
  policy gate, kill switch, opt-out, budget, claims validation and approval
  binding/expiry are all re-evaluated immediately before any side effect.
* Node replay after a crash uses deterministic run identifiers and the
  control-plane idempotency ledger, so a resumed workflow never produces a
  duplicate send or order.
"""

from __future__ import annotations

import operator as _operator
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Mapping, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ..identifiers import sha256_hex
from ..runtime.errors import UnknownRunError
from ..store import DuplicateApproval

DECISION_APPROVE = "approve"
DECISION_REFUSE = "refuse"
_DECISIONS = frozenset({DECISION_APPROVE, DECISION_REFUSE})
_MESSAGE_CAPABILITIES = frozenset({"first_touch", "follow_up", "send_message"})
_ORDER_CAPABILITIES = frozenset({"pilot_order", "change_order"})
_MAX_APPROVAL_TTL_SECONDS = 86_400.0
_DEFAULT_APPROVAL_TTL_SECONDS = 3_600.0


class OrchestrationError(RuntimeError):
    """Raised when the orchestration layer cannot proceed safely."""


class OperatorGraphState(TypedDict, total=False):
    """Typed state carried through the operator orchestration graph."""

    workflow_key: str
    agent_id: str
    product_id: str
    capability: str
    inputs: dict[str, Any]
    prospect_id: str | None
    max_retries: int
    attempts: int
    failures: int
    approval_id: str | None
    dispatch_inputs: dict[str, Any] | None
    owner_decision: dict[str, Any] | None
    outcome: dict[str, Any] | None
    status: str
    reason: str | None
    replayed: bool
    events: Annotated[list[dict[str, Any]], _operator.add]


class OperatorOrchestrator:
    """Durable LangGraph orchestration for operator actions.

    One instance may serve many workflows. The SQLite checkpoint file and
    the existing state directory together make pause/resume, restart
    recovery and idempotent replay work across process restarts.
    """

    def __init__(
        self,
        *,
        runner,
        control_plane,
        runtime_store,
        owner_id: str,
        checkpoint_db_path: str | Path,
        clock,
        approval_ttl_seconds: float = _DEFAULT_APPROVAL_TTL_SECONDS,
    ) -> None:
        if not callable(clock):
            raise ValueError("clock must be callable")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string")
        self._runner = runner
        self._control_plane = control_plane
        self._runtime_store = runtime_store
        self._owner_id = owner_id
        self._clock = clock
        self._approval_ttl_seconds = float(approval_ttl_seconds)
        db_path = Path(checkpoint_db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._checkpoint_db_path = db_path
        self._connection = sqlite3.connect(str(db_path), check_same_thread=False)
        self._saver = SqliteSaver(self._connection)
        self._graph = self._build()

    # ------------------------------------------------------------ lifecycle

    def close(self) -> None:
        """Close the durable checkpoint connection."""

        try:
            self._connection.close()
        except Exception:
            pass

    # -------------------------------------------------------------- public API

    def start(
        self,
        *,
        workflow_key: str,
        agent_id: str,
        product_id: str,
        capability: str,
        inputs: Mapping[str, Any] | None = None,
        prospect_id: str | None = None,
        max_retries: int = 1,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        """Start a workflow; returns a normalized result.

        If the action policy tier is ``wait_for_approval`` the graph pauses
        at an interrupt and the returned status is ``awaiting_approval``.
        """

        if not isinstance(workflow_key, str) or not workflow_key.strip():
            raise OrchestrationError("workflow_key must be a non-empty string")
        if inputs is not None and not isinstance(inputs, Mapping):
            raise OrchestrationError("inputs must be a mapping")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int):
            raise OrchestrationError("max_retries must be an int")
        if max_retries < 0 or max_retries > 10:
            raise OrchestrationError("max_retries must be between 0 and 10")
        thread = thread_id or workflow_key
        initial: OperatorGraphState = {
            "workflow_key": workflow_key,
            "agent_id": agent_id,
            "product_id": product_id,
            "capability": capability,
            "inputs": dict(inputs or {}),
            "prospect_id": prospect_id,
            "max_retries": max_retries,
            "attempts": 0,
            "failures": 0,
            "approval_id": None,
            "dispatch_inputs": None,
            "owner_decision": None,
            "outcome": None,
            "status": "pending",
            "reason": None,
            "replayed": False,
            "events": [],
        }
        raw = self._graph.invoke(initial, self._config(thread))
        return self._normalize(raw, thread)

    def resume(self, thread_id: str, decision: Any) -> dict[str, Any]:
        """Resume a paused workflow with an owner decision.

        ``decision`` is validated inside the graph node; any value that is
        not a mapping with ``decision`` in ``{"approve", "refuse"}`` fails
        closed with status ``blocked`` / reason ``owner_decision_invalid``
        and performs no side effect.
        """

        if not isinstance(thread_id, str) or not thread_id.strip():
            raise OrchestrationError("thread_id must be a non-empty string")
        if decision is None:
            # langgraph 1.3.6 cannot resume with a bare ``None`` payload
            # (internal UnboundLocalError). Normalise it to a malformed
            # decision so the node fails closed through validation.
            decision = {"decision": None}
        raw = self._graph.invoke(Command(resume=decision), self._config(thread_id))
        return self._normalize(raw, thread_id)

    def continue_run(self, thread_id: str) -> dict[str, Any]:
        """Continue a workflow whose last node raised (crash recovery).

        Re-invoking with no new input re-runs only the unfinished node; the
        control-plane ledger and deterministic run identifiers make that
        replay idempotent.
        """

        if not isinstance(thread_id, str) or not thread_id.strip():
            raise OrchestrationError("thread_id must be a non-empty string")
        raw = self._graph.invoke(None, self._config(thread_id))
        return self._normalize(raw, thread_id)

    def get_state(self, thread_id: str) -> dict[str, Any] | None:
        """Return the durable graph state for ``thread_id`` if present."""

        snapshot = self._graph.get_state(self._config(thread_id))
        if snapshot is None or not snapshot.values:
            return None
        return dict(snapshot.values)

    # ------------------------------------------------------------- internals

    def _config(self, thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    def _normalize(self, raw: Any, thread_id: str) -> dict[str, Any]:
        if not isinstance(raw, Mapping):
            return {
                "thread_id": thread_id,
                "status": "blocked",
                "reason": "invalid_graph_result",
                "outcome": None,
                "state": None,
            }
        data = dict(raw)
        interrupts = data.pop("__interrupt__", None)
        if interrupts:
            return {
                "thread_id": thread_id,
                "status": "awaiting_approval",
                "reason": "approval_required",
                "outcome": data.get("outcome"),
                "interrupt": [
                    {"value": getattr(item, "value", item)} for item in interrupts
                ],
                "state": data,
            }
        return {
            "thread_id": thread_id,
            "status": data.get("status"),
            "reason": data.get("reason"),
            "outcome": data.get("outcome"),
            "state": data,
        }

    def _run_exists(self, run_id: str) -> bool:
        try:
            self._runtime_store.get_run(run_id)
            return True
        except UnknownRunError:
            return False

    def _next_run_id(self, workflow_key: str, attempt_no: int) -> tuple[str, bool]:
        """Deterministic run id for one attempt, with replay derivation.

        The first execution of attempt ``n`` uses the base deterministic id.
        If that run already exists (the graph node is being re-executed after
        a crash), a deterministic replay id is derived so the runtime creates
        a fresh trace while the control-plane ledger enforces exactly-once.
        """

        base = "lg-" + sha256_hex({"workflow_key": workflow_key, "attempt": attempt_no})[:24]
        if not self._run_exists(base):
            return base, False
        for replay_n in range(2, 100):
            candidate = (
                "lg-"
                + sha256_hex(
                    {
                        "workflow_key": workflow_key,
                        "attempt": attempt_no,
                        "replay": replay_n,
                    }
                )[:24]
            )
            if not self._run_exists(candidate):
                return candidate, True
        raise OrchestrationError("too many replay attempts for one workflow step")

    # ----------------------------------------------------------------- nodes

    def _node_attempt(self, state: OperatorGraphState) -> dict[str, Any]:
        workflow_key = state["workflow_key"]
        attempt_no = int(state.get("attempts", 0)) + 1
        failures = int(state.get("failures", 0))
        run_id, replay = self._next_run_id(workflow_key, attempt_no)
        if replay:
            # A previous execution of this node crashed after creating its
            # runtime run. Reconcile durable control-plane/workflow state
            # first (idempotent); the ledger still guarantees exactly-once.
            try:
                self._runner.recover(worker_id=f"lg-recovery-{attempt_no}")
            except Exception:
                pass
        effective_inputs = dict(state.get("inputs") or {})
        if state.get("dispatch_inputs"):
            effective_inputs.update(dict(state["dispatch_inputs"]))
        if state.get("approval_id"):
            effective_inputs["approval_id"] = state["approval_id"]
        events = [
            {
                "node": "attempt",
                "attempt": attempt_no,
                "run_id": run_id,
                "replayed": replay,
            }
        ]
        try:
            result = self._runner.run(
                agent_id=state["agent_id"],
                product_id=state["product_id"],
                capability=state["capability"],
                inputs=effective_inputs,
                prospect_id=state.get("prospect_id"),
                run_id=run_id,
                correlation_id=workflow_key,
            )
        except Exception as exc:  # fail closed on non-crash errors
            outcome = {
                "action": state["capability"],
                "status": "blocked",
                "reason": "execution_error",
                "error_type": type(exc).__name__,
            }
            return {
                "attempts": attempt_no,
                "failures": failures + 1,
                "outcome": outcome,
                "status": "blocked",
                "reason": "execution_error",
                "replayed": False,
                "events": events,
            }
        outcome = dict(result.outcome or {}) if result.outcome else None
        status = result.status
        if status == "failed":
            failures += 1
        replayed = bool(outcome.get("replayed")) if outcome else False
        return {
            "attempts": attempt_no,
            "failures": failures,
            "outcome": outcome,
            "status": status,
            "reason": result.reason,
            "replayed": replayed or replay,
            "events": events,
        }

    def _node_owner_approval(self, state: OperatorGraphState) -> dict[str, Any]:
        workflow_key = state["workflow_key"]
        capability = state["capability"]
        # Predict the run id of the upcoming attempt so message/order defaults
        # (e.g. message_id, virtual_now) are frozen into the approval payload.
        next_attempt = int(state.get("attempts", 0)) + 1
        run_id, _ = self._next_run_id(workflow_key, next_attempt)
        inputs = dict(state.get("inputs") or {})
        if state.get("dispatch_inputs"):
            inputs.update(dict(state["dispatch_inputs"]))
        request = self._runner.preview_request(
            agent_id=state["agent_id"],
            product_id=state["product_id"],
            capability=capability,
            inputs=inputs,
            prospect_id=state.get("prospect_id"),
            run_id=run_id,
        )
        if not isinstance(request, Mapping):
            outcome = {
                "action": capability,
                "status": "blocked",
                "reason": "approval_action_unavailable",
            }
            return {
                "outcome": outcome,
                "status": "blocked",
                "reason": "approval_action_unavailable",
                "approval_id": None,
                "events": [{"node": "owner_approval", "result": "action_unavailable"}],
            }
        business = {k: v for k, v in dict(request).items() if k != "approval_id"}
        if capability in _MESSAGE_CAPABILITIES:
            action = "send_message"
            target = business.get("person_id")
        elif capability in _ORDER_CAPABILITIES:
            action = "submit_order"
            target = business.get("pilot_id")
        else:
            outcome = {
                "action": capability,
                "status": "blocked",
                "reason": "approval_action_unsupported",
            }
            return {
                "outcome": outcome,
                "status": "blocked",
                "reason": "approval_action_unsupported",
                "approval_id": None,
                "events": [{"node": "owner_approval", "result": "action_unsupported"}],
            }
        if not isinstance(target, str) or not target.strip():
            outcome = {
                "action": action,
                "status": "blocked",
                "reason": "approval_target_missing",
            }
            return {
                "outcome": outcome,
                "status": "blocked",
                "reason": "approval_target_missing",
                "approval_id": None,
                "events": [{"node": "owner_approval", "result": "target_missing"}],
            }

        # Human-in-the-loop pause. Everything above is side-effect free, so
        # LangGraph may safely re-execute this node from the top on resume.
        decision = interrupt(
            {
                "type": "owner_approval",
                "workflow_key": workflow_key,
                "action": action,
                "target": target,
                "agent_id": state["agent_id"],
                "product_id": state["product_id"],
                "capability": capability,
                "request": business,
            }
        )

        if not isinstance(decision, Mapping) or decision.get("decision") not in _DECISIONS:
            outcome = {
                "action": action,
                "status": "blocked",
                "reason": "owner_decision_invalid",
                "target": target,
            }
            return {
                "outcome": outcome,
                "status": "blocked",
                "reason": "owner_decision_invalid",
                "approval_id": None,
                "owner_decision": None,
                "events": [{"node": "owner_approval", "result": "invalid_decision"}],
            }
        kind = decision["decision"]
        if kind == DECISION_REFUSE:
            outcome = {
                "action": action,
                "status": "blocked",
                "reason": "owner_refused",
                "target": target,
            }
            return {
                "outcome": outcome,
                "status": "refused",
                "reason": "owner_refused",
                "approval_id": None,
                "owner_decision": {"decision": kind},
                "events": [{"node": "owner_approval", "result": "refused"}],
            }

        ttl = decision.get("expires_in_seconds", self._approval_ttl_seconds)
        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, (int, float))
            or not (0 < float(ttl) <= _MAX_APPROVAL_TTL_SECONDS)
        ):
            outcome = {
                "action": action,
                "status": "blocked",
                "reason": "owner_decision_invalid",
                "target": target,
            }
            return {
                "outcome": outcome,
                "status": "blocked",
                "reason": "owner_decision_invalid",
                "approval_id": None,
                "owner_decision": None,
                "events": [{"node": "owner_approval", "result": "invalid_expiry"}],
            }
        supplied_id = decision.get("approval_id")
        if supplied_id is not None and (
            not isinstance(supplied_id, str) or not supplied_id.strip()
        ):
            outcome = {
                "action": action,
                "status": "blocked",
                "reason": "owner_decision_invalid",
                "target": target,
            }
            return {
                "outcome": outcome,
                "status": "blocked",
                "reason": "owner_decision_invalid",
                "approval_id": None,
                "owner_decision": None,
                "events": [{"node": "owner_approval", "result": "invalid_approval_id"}],
            }
        approval_id = supplied_id or (
            "lgap-"
            + sha256_hex(
                {"workflow_key": workflow_key, "action": action, "payload": business}
            )[:20]
        )
        expires_at = self._now() + timedelta(seconds=float(ttl))
        try:
            self._control_plane.record_approval(
                approval_id,
                action=action,
                target=target,
                payload=business,
                expires_at=expires_at,
                approved_by=self._owner_id,
            )
        except DuplicateApproval:
            # Node re-executed after a crash between recording the approval
            # and writing the graph checkpoint. Replaying is safe: dispatch
            # still validates payload hash, target and expiry.
            pass
        except Exception as exc:
            outcome = {
                "action": action,
                "status": "blocked",
                "reason": "approval_record_failed",
                "error_type": type(exc).__name__,
                "target": target,
            }
            return {
                "outcome": outcome,
                "status": "blocked",
                "reason": "approval_record_failed",
                "approval_id": None,
                "events": [
                    {"node": "owner_approval", "result": "approval_record_failed"}
                ],
            }
        dispatch_inputs = dict(business)
        dispatch_inputs["approval_id"] = approval_id
        return {
            "approval_id": approval_id,
            "dispatch_inputs": dispatch_inputs,
            "owner_decision": {"decision": kind},
            "status": "approved",
            "reason": None,
            "events": [
                {
                    "node": "owner_approval",
                    "result": "approved",
                    "approval_id": approval_id,
                }
            ],
        }

    def _node_finalize(self, state: OperatorGraphState) -> dict[str, Any]:
        status = state.get("status") or "blocked"
        if status in ("approved", "pending"):
            # Should be unreachable: approvals route back to execution.
            status = "blocked"
        return {
            "status": status,
            "events": [{"node": "finalize", "status": status, "reason": state.get("reason")}],
        }

    # ---------------------------------------------------------------- routing

    def _route_after_attempt(self, state: OperatorGraphState) -> str:
        status = state.get("status")
        reason = state.get("reason")
        if status == "completed":
            return "finalize"
        if (
            status == "blocked"
            and reason == "approval_required"
            and not state.get("approval_id")
        ):
            return "owner_approval"
        if status == "failed" or (
            status == "blocked" and reason == "execution_error"
        ):
            max_retries = int(state.get("max_retries", 1))
            if int(state.get("failures", 0)) <= max_retries:
                return "attempt"
        return "finalize"

    def _route_after_approval(self, state: OperatorGraphState) -> str:
        if state.get("approval_id"):
            return "attempt"
        return "finalize"

    # ------------------------------------------------------------------ graph

    def _now(self):
        return self._clock()

    def _build(self):
        graph = StateGraph(OperatorGraphState)
        graph.add_node("attempt", self._node_attempt)
        graph.add_node("owner_approval", self._node_owner_approval)
        graph.add_node("finalize", self._node_finalize)
        graph.add_edge(START, "attempt")
        graph.add_conditional_edges(
            "attempt",
            self._route_after_attempt,
            {
                "finalize": "finalize",
                "owner_approval": "owner_approval",
                "attempt": "attempt",
            },
        )
        graph.add_conditional_edges(
            "owner_approval",
            self._route_after_approval,
            {"attempt": "attempt", "finalize": "finalize"},
        )
        graph.add_edge("finalize", END)
        return graph.compile(checkpointer=self._saver)
