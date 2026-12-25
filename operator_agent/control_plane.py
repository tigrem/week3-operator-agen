"""Control-plane dispatch boundary with durable safety records.

The interface is the Step 2 seam documented in
``docs/CONTROL_PLANE_CONTRACT.md``. External effects are reachable only after
kill-switch, policy, approval and opt-out checks and only after a durable intent
and in-flight transition exist in SQLite.
"""

from __future__ import annotations

import re
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .factory_adapter import FactoryContractV1Adapter, is_sandbox_url
from .identifiers import (
    canonical_json,
    message_idempotency_key,
    order_identifiers,
    payload_hash,
)
from .registry.loader import Registry, load_registry
from .store import (
    ControlPlaneStore,
    DuplicateLedgerKey,
    OrderNotFound,
    StoreTransaction,
)

ALLOWED_POLICY_TIERS = frozenset({"act", "act_and_tell", "wait_for_approval", "never"})
_MESSAGE_FIELDS = frozenset({"message_id", "person_id", "to", "subject", "body", "approval_id"})
_ORDER_FIELDS = frozenset(
    {
        "pilot_id",
        "product_id",
        "kind",
        "request_text",
        "virtual_now",
        "client_name",
        "world",
        "approval_id",
    }
)
_SANDBOX_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.(example|test)$")


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must be timezone aware")
    return parsed.astimezone(timezone.utc)


class ControlPlane:
    """Durable dispatch boundary for messages and Factory contract v1 orders."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        owner_id: str,
        clock: Any,
        mail_transport: Any,
        factory_channel: Any,
        policy: Any,
        registry: Registry | str | Path | None = None,
    ) -> None:
        if not isinstance(owner_id, str) or not owner_id:
            raise ValueError("owner_id must be a non-empty string")
        if not callable(clock):
            raise ValueError("clock must be callable")
        if not callable(getattr(mail_transport, "send", None)):
            raise TypeError("mail_transport must provide callable send()")
        if not callable(getattr(policy, "evaluate", None)):
            raise TypeError("policy must provide callable evaluate()")
        self._owner_id = owner_id
        self._clock = clock
        self._mail_transport = mail_transport
        self._factory = FactoryContractV1Adapter(factory_channel)
        self._policy = policy
        if registry is None:
            self._registry = load_registry()
        elif isinstance(registry, Registry):
            self._registry = registry
        else:
            self._registry = load_registry(registry)
        self._store = ControlPlaneStore(state_dir)

    # ------------------------------------------------------------------ time

    def _now(self) -> tuple[datetime, str]:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError("clock() must return a timezone-aware datetime")
        utc = value.astimezone(timezone.utc)
        return utc, _iso(utc)

    @staticmethod
    def _aware(value: Any, field: str) -> datetime:
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError(f"{field} must be a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    # -------------------------------------------------------------- validation

    @staticmethod
    def _validate_message_request(request: Any) -> dict[str, Any]:
        if not isinstance(request, Mapping):
            raise ValueError("message request must be a mapping")
        unknown = set(request) - _MESSAGE_FIELDS
        if unknown:
            raise ValueError(f"message request has unknown fields: {sorted(unknown)}")
        for field in ("message_id", "person_id", "to", "subject", "body"):
            value = request.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"message request requires non-empty {field}")
        approval_id = request.get("approval_id")
        if approval_id is not None and (
            not isinstance(approval_id, str) or not approval_id.strip()
        ):
            raise ValueError("approval_id must be a non-empty string when supplied")
        if _SANDBOX_EMAIL.match(request["to"]) is None:
            raise ValueError("test mode requires synthetic .example or .test recipients")
        return deepcopy(dict(request))

    @staticmethod
    def _validate_order_request(request: Any) -> dict[str, Any]:
        if not isinstance(request, Mapping):
            raise ValueError("order request must be a mapping")
        unknown = set(request) - _ORDER_FIELDS
        if unknown:
            raise ValueError(f"order request has unknown fields: {sorted(unknown)}")
        for field in ("pilot_id", "product_id", "kind", "request_text", "virtual_now", "client_name"):
            value = request.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"order request requires non-empty {field}")
        if request["kind"] not in {"new_product", "change"}:
            raise ValueError("order kind must be new_product or change")
        parsed_now = datetime.fromisoformat(request["virtual_now"].replace("Z", "+00:00"))
        if parsed_now.tzinfo is None:
            raise ValueError("virtual_now must include a timezone")
        world = request.get("world")
        if world is not None:
            if not isinstance(world, Mapping) or set(world) != {"mcp_url"}:
                raise ValueError("world must be a mapping with only mcp_url")
            if not isinstance(world.get("mcp_url"), str) or not is_sandbox_url(world["mcp_url"]):
                raise ValueError("test mode requires a sandbox world.mcp_url")
        if request["kind"] == "new_product" and world is None:
            raise ValueError("new_product requires world.mcp_url")
        approval_id = request.get("approval_id")
        if approval_id is not None and (
            not isinstance(approval_id, str) or not approval_id.strip()
        ):
            raise ValueError("approval_id must be a non-empty string when supplied")
        return deepcopy(dict(request))

    # ------------------------------------------------------------- audit helpers

    def _blocked(
        self,
        *,
        action: str,
        target: str,
        key: str,
        reason: str,
        correlation_id: str,
        details: Mapping[str, Any] | None = None,
        order_id: str | None = None,
    ) -> dict[str, Any]:
        _, now = self._now()
        with self._store.transaction() as tx:
            tx.append_audit(
                timestamp=now,
                event="action_blocked",
                action=action,
                target=target,
                reason=reason,
                details={"idempotency_key": key, **dict(details or {})},
                correlation_id=correlation_id,
            )
        if action == "send_message":
            return self._message_result(
                key=key, target=target, status="blocked", reason=reason
            )
        return self._order_result(
            key=key,
            target=target,
            status="blocked",
            reason=reason,
            order_id=order_id,
        )

    @staticmethod
    def _message_result(
        *,
        key: str,
        target: str,
        status: str,
        reason: str | None = None,
        external_ref: str | None = None,
        replayed: bool = False,
    ) -> dict[str, Any]:
        return {
            "action": "send_message",
            "target": target,
            "idempotency_key": key,
            "status": status,
            "reason": reason,
            "external_ref": external_ref,
            "replayed": bool(replayed),
        }

    @staticmethod
    def _order_result(
        *,
        key: str,
        target: str,
        status: str,
        reason: str | None = None,
        external_ref: str | None = None,
        replayed: bool = False,
        order_id: str | None = None,
        factory_state: Mapping[str, Any] | None = None,
        live: bool = False,
    ) -> dict[str, Any]:
        state_copy = deepcopy(dict(factory_state)) if factory_state is not None else None
        return {
            "action": "submit_order",
            "target": target,
            "idempotency_key": key,
            "status": status,
            "reason": reason,
            "external_ref": external_ref,
            "replayed": bool(replayed),
            "order_id": order_id,
            "factory_state": state_copy,
            "live": bool(live and state_copy is not None and state_copy.get("state") == "live"),
        }

    @staticmethod
    def _stored_result(row: Mapping[str, Any], *, replayed: bool) -> dict[str, Any]:
        result = row.get("result")
        if isinstance(result, Mapping):
            detached = deepcopy(dict(result))
            detached["replayed"] = bool(replayed)
            return detached
        if row["action"] == "send_message":
            reason = "in_flight_unconfirmed" if row["state"] == "uncertain" else None
            return ControlPlane._message_result(
                key=row["idempotency_key"],
                target=row["target"],
                status=row["state"],
                reason=reason,
                external_ref=row["external_ref"],
                replayed=replayed,
            )
        reason = "in_flight_unconfirmed" if row["state"] == "uncertain" else None
        return ControlPlane._order_result(
            key=row["idempotency_key"],
            target=row["target"],
            status=row["state"],
            reason=reason,
            external_ref=row["external_ref"],
            replayed=replayed,
            order_id=row["order_id"],
        )

    # ----------------------------------------------------------- policy helper

    def _evaluate_policy(
        self,
        *,
        correlation_id: str,
        key: str,
        action: str,
        target: str,
        payload: Mapping[str, Any],
        request_id: str,
        approval_id: str | None,
        now: str,
    ) -> dict[str, Any]:
        evaluation_input = {
            "action": action,
            "target": target,
            "payload": deepcopy(dict(payload)),
            "request_id": request_id,
            "approval_id": approval_id,
            "idempotency_key": key,
        }
        tier = "never"
        rule_ids: list[str] = []
        allowed = False
        invalid_detail: str | None = None
        raw_response: Any = None
        try:
            raw_response = self._policy.evaluate(deepcopy(evaluation_input))
        except Exception as exc:  # fail closed, but let process crashes propagate
            invalid_detail = f"policy evaluator raised {type(exc).__name__}"
        if invalid_detail is None:
            if not isinstance(raw_response, Mapping):
                invalid_detail = "policy response is not a mapping"
            else:
                candidate_tier = raw_response.get("tier")
                candidate_rules = raw_response.get("rule_ids", [])
                if candidate_tier not in ALLOWED_POLICY_TIERS:
                    invalid_detail = f"unknown policy tier {candidate_tier!r}"
                elif not isinstance(candidate_rules, (list, tuple)) or not all(
                    isinstance(item, str) for item in candidate_rules
                ):
                    invalid_detail = "policy rule_ids must be a list of strings"
                else:
                    tier = str(candidate_tier)
                    rule_ids = list(candidate_rules)
                    allowed = tier != "never"
        if invalid_detail is not None:
            tier = "never"
            rule_ids = []
            allowed = False

        try:
            canonical_json(raw_response)
            stored_raw: Any = raw_response
        except (TypeError, ValueError):
            stored_raw = {"unserializable_repr": repr(raw_response)}
        with self._store.transaction() as tx:
            tx.insert_policy_decision(
                correlation_id=correlation_id,
                idempotency_key=key,
                action=action,
                target=target,
                payload_hash=payload_hash(payload),
                tier=tier,
                rule_ids=rule_ids,
                raw_response=stored_raw,
                allowed=allowed,
                reason=tier,
                created_at=now,
            )
            tx.append_audit(
                timestamp=now,
                event="policy_evaluated",
                action=action,
                target=target,
                reason=tier,
                details={
                    "tier": tier,
                    "rule_ids": rule_ids,
                    "allowed": allowed,
                    "invalid_policy_response": invalid_detail is not None,
                    "invalid_detail": invalid_detail,
                    "idempotency_key": key,
                },
                correlation_id=correlation_id,
            )
        return {
            "tier": tier,
            "rule_ids": rule_ids,
            "allowed": allowed,
            "invalid_detail": invalid_detail,
        }

    @staticmethod
    def _approval_failure(
        tx: StoreTransaction,
        *,
        approval_id: str | None,
        action: str,
        target: str,
        payload_hash_value: str,
        key: str,
        now_dt: datetime,
        allow_same_key: bool,
    ) -> tuple[str | None, dict[str, Any] | None]:
        if not approval_id:
            return "approval_required", None
        approval = tx.get_approval(approval_id)
        if approval is None:
            return "approval_invalid", None
        if (
            approval["action"] != action
            or approval["target"] != target
            or approval["payload_hash"] != payload_hash_value
        ):
            return "approval_invalid", approval
        if now_dt >= _parse_iso(approval["expires_at"]):
            return "approval_expired", approval
        consumed_by = approval["consumed_by_key"]
        if consumed_by is not None and not (allow_same_key and consumed_by == key):
            return "approval_invalid", approval
        return None, approval

    # ---------------------------------------------------------- public controls

    def record_opt_out(self, person_id: str, *, source: str, occurred_at: datetime) -> None:
        if not isinstance(person_id, str) or not person_id.strip():
            raise ValueError("person_id must be a non-empty string")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a non-empty string")
        occurred = self._aware(occurred_at, "occurred_at")
        _, now = self._now()
        correlation_id = uuid.uuid4().hex
        with self._store.transaction() as tx:
            tx.record_opt_out(
                person_id=person_id,
                source=source,
                occurred_at=_iso(occurred),
                recorded_at=now,
                correlation_id=correlation_id,
            )
            tx.append_audit(
                timestamp=now,
                event="opt_out_recorded",
                action="record_opt_out",
                target=person_id,
                reason=None,
                details={"source": source, "occurred_at": _iso(occurred)},
                correlation_id=correlation_id,
            )

    def record_approval(
        self,
        approval_id: str,
        *,
        action: str,
        target: str,
        payload: Mapping[str, Any],
        expires_at: datetime,
        approved_by: str,
    ) -> None:
        if not isinstance(approval_id, str) or not approval_id.strip():
            raise ValueError("approval_id must be a non-empty string")
        if action not in {"send_message", "submit_order"}:
            raise ValueError(f"unsupported approval action {action!r}")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("approval target must be a non-empty string")
        if not isinstance(payload, Mapping):
            raise ValueError("approval payload must be a mapping")
        expires = self._aware(expires_at, "expires_at")
        now_dt, now = self._now()
        correlation_id = uuid.uuid4().hex
        if approved_by != self._owner_id:
            with self._store.transaction() as tx:
                tx.append_audit(
                    timestamp=now,
                    event="action_blocked",
                    action="record_approval",
                    target=str(approved_by),
                    reason="not_owner",
                    details={"approval_id": approval_id},
                    correlation_id=correlation_id,
                )
            raise PermissionError("only the configured owner may record approvals")
        payload_copy = deepcopy(dict(payload))
        with self._store.transaction() as tx:
            tx.insert_approval(
                approval_id=approval_id,
                action=action,
                target=target,
                payload_hash=payload_hash(payload_copy),
                payload=payload_copy,
                approved_by=approved_by,
                expires_at=_iso(expires),
                created_at=now,
                correlation_id=correlation_id,
            )
            tx.append_audit(
                timestamp=now,
                event="approval_recorded",
                action="record_approval",
                target=target,
                reason=None,
                details={
                    "approval_id": approval_id,
                    "action": action,
                    "payload_hash": payload_hash(payload_copy),
                    "expires_at": _iso(expires),
                    "approved_by": approved_by,
                },
                correlation_id=correlation_id,
            )

    def engage_kill_switch(self, *, actor_id: str, reason: str) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("kill-switch reason must be a non-empty string")
        _, now = self._now()
        correlation_id = uuid.uuid4().hex
        if actor_id != self._owner_id:
            with self._store.transaction() as tx:
                tx.append_audit(
                    timestamp=now,
                    event="action_blocked",
                    action="engage_kill_switch",
                    target=str(actor_id),
                    reason="not_owner",
                    details={"requested_reason": reason},
                    correlation_id=correlation_id,
                )
            raise PermissionError("only the configured owner may engage the kill switch")
        with self._store.transaction() as tx:
            tx.set_kill_switch(
                engaged=True,
                actor_id=actor_id,
                reason=reason,
                updated_at=now,
                correlation_id=correlation_id,
            )
            tx.append_audit(
                timestamp=now,
                event="kill_switch_engaged",
                action="kill_switch",
                target=actor_id,
                reason=reason,
                details={"actor_id": actor_id},
                correlation_id=correlation_id,
            )

    def resume_after_kill_switch(self, *, actor_id: str, reason: str) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("kill-switch reason must be a non-empty string")
        _, now = self._now()
        correlation_id = uuid.uuid4().hex
        if actor_id != self._owner_id:
            with self._store.transaction() as tx:
                tx.append_audit(
                    timestamp=now,
                    event="action_blocked",
                    action="resume_after_kill_switch",
                    target=str(actor_id),
                    reason="not_owner",
                    details={"requested_reason": reason},
                    correlation_id=correlation_id,
                )
            raise PermissionError("only the configured owner may resume after the kill switch")
        with self._store.transaction() as tx:
            tx.set_kill_switch(
                engaged=False,
                actor_id=actor_id,
                reason=reason,
                updated_at=now,
                correlation_id=correlation_id,
            )
            tx.append_audit(
                timestamp=now,
                event="kill_switch_resumed",
                action="kill_switch",
                target=actor_id,
                reason=reason,
                details={"actor_id": actor_id, "auto_executed_blocked_work": False},
                correlation_id=correlation_id,
            )

    # ----------------------------------------------------------- message dispatch

    def dispatch_message(self, request: Mapping[str, Any]) -> dict[str, Any]:
        validated = self._validate_message_request(request)
        business = {k: v for k, v in validated.items() if k != "approval_id"}
        approval_id = validated.get("approval_id")
        message_id = business["message_id"]
        person_id = business["person_id"]
        key = message_idempotency_key(message_id)
        phash = payload_hash(business)

        existing = self._store.get_ledger(key)
        if existing is not None:
            return self._handle_existing(existing, payload_hash_value=phash, replayed=True)

        correlation_id = uuid.uuid4().hex
        now_dt, now = self._now()

        if self._store.kill_switch_active():
            return self._blocked(
                action="send_message",
                target=person_id,
                key=key,
                reason="kill_switch_active",
                correlation_id=correlation_id,
            )

        decision = self._evaluate_policy(
            correlation_id=correlation_id,
            key=key,
            action="send_message",
            target=person_id,
            payload=business,
            request_id=message_id,
            approval_id=approval_id,
            now=now,
        )
        if not decision["allowed"]:
            return self._blocked(
                action="send_message",
                target=person_id,
                key=key,
                reason="policy_never",
                correlation_id=correlation_id,
                details={
                    "tier": decision["tier"],
                    "rule_ids": decision["rule_ids"],
                    "invalid_policy_response": decision["invalid_detail"] is not None,
                },
            )
        required_approval = decision["tier"] == "wait_for_approval"

        try:
            with self._store.transaction() as tx:
                if tx.kill_switch_state()["engaged"]:
                    result = self._blocked_tx(
                        tx,
                        timestamp=now,
                        action="send_message",
                        target=person_id,
                        key=key,
                        reason="kill_switch_active",
                        correlation_id=correlation_id,
                    )
                    return result
                # Opt-out is absolute and checked before an approval is
                # consumed so a blocked race never burns the owner approval.
                if tx.has_opted_out(person_id):
                    return self._blocked_tx(
                        tx,
                        timestamp=now,
                        action="send_message",
                        target=person_id,
                        key=key,
                        reason="opted_out",
                        correlation_id=correlation_id,
                        details={"approval_id": approval_id},
                    )
                if required_approval:
                    failure, approval = self._approval_failure(
                        tx,
                        approval_id=approval_id,
                        action="send_message",
                        target=person_id,
                        payload_hash_value=phash,
                        key=key,
                        now_dt=now_dt,
                        allow_same_key=False,
                    )
                    if failure is not None:
                        return self._blocked_tx(
                            tx,
                            timestamp=now,
                            action="send_message",
                            target=person_id,
                            key=key,
                            reason=failure,
                            correlation_id=correlation_id,
                            details={"approval_id": approval_id},
                        )
                    if not tx.consume_approval(approval_id, key, now):  # type: ignore[arg-type]
                        return self._blocked_tx(
                            tx,
                            timestamp=now,
                            action="send_message",
                            target=person_id,
                            key=key,
                            reason="approval_invalid",
                            correlation_id=correlation_id,
                            details={"approval_id": approval_id},
                        )
                tx.insert_intent(
                    {
                        "idempotency_key": key,
                        "action": "send_message",
                        "target": person_id,
                        "request": business,
                        "payload_hash": phash,
                        "policy_decision": {
                            "tier": decision["tier"],
                            "rule_ids": decision["rule_ids"],
                            "allowed": decision["allowed"],
                        },
                        "approval_id": approval_id,
                        "correlation_id": correlation_id,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                tx.append_audit(
                    timestamp=now,
                    event="intent_recorded",
                    action="send_message",
                    target=person_id,
                    reason=None,
                    details={
                        "idempotency_key": key,
                        "payload_hash": phash,
                        "policy_tier": decision["tier"],
                        "rule_ids": decision["rule_ids"],
                        "approval_id": approval_id,
                        "message_version": "registry-unbound",
                    },
                    correlation_id=correlation_id,
                )
        except DuplicateLedgerKey:
            existing = self._store.get_ledger(key)
            if existing is None:
                raise
            return self._handle_existing(existing, payload_hash_value=phash, replayed=True)

        with self._store.transaction() as tx:
            tx.transition(
                key,
                from_state="intent",
                to_state="in_flight",
                now=now,
                expected_attempts=0,
            )
            row = tx.increment_attempts(key, now=now)
            tx.append_audit(
                timestamp=now,
                event="external_call_started",
                action="send_message",
                target=person_id,
                reason=None,
                details={"idempotency_key": key, "attempt": row["attempts"]},
                correlation_id=correlation_id,
            )
        return self._send_message_after_inflight(
            key=key,
            target=person_id,
            request=business,
            correlation_id=correlation_id,
        )

    def _blocked_tx(
        self,
        tx: StoreTransaction,
        *,
        timestamp: str,
        action: str,
        target: str,
        key: str,
        reason: str,
        correlation_id: str,
        details: Mapping[str, Any] | None = None,
        order_id: str | None = None,
    ) -> dict[str, Any]:
        tx.append_audit(
            timestamp=timestamp,
            event="action_blocked",
            action=action,
            target=target,
            reason=reason,
            details={"idempotency_key": key, **dict(details or {})},
            correlation_id=correlation_id,
        )
        if action == "send_message":
            return self._message_result(key=key, target=target, status="blocked", reason=reason)
        return self._order_result(
            key=key, target=target, status="blocked", reason=reason, order_id=order_id
        )

    def _send_message_after_inflight(
        self,
        *,
        key: str,
        target: str,
        request: Mapping[str, Any],
        correlation_id: str,
    ) -> dict[str, Any]:
        transport_request = {"idempotency_key": key, **deepcopy(dict(request))}
        try:
            response = self._mail_transport.send(transport_request)
        except Exception as exc:
            return self._finish_message_outcome(
                key=key,
                target=target,
                state="uncertain",
                reason="transport_error",
                external_ref=None,
                correlation_id=correlation_id,
                audit_details={"error_type": type(exc).__name__, "outcome": "uncertain"},
            )

        accepted = response.get("accepted") if isinstance(response, Mapping) else None
        message_ref = response.get("message_id") if isinstance(response, Mapping) else None
        if accepted is True and isinstance(message_ref, str) and message_ref:
            return self._finish_message_outcome(
                key=key,
                target=target,
                state="confirmed",
                reason=None,
                external_ref=message_ref,
                correlation_id=correlation_id,
                audit_details={"external_ref": message_ref},
            )
        if accepted is False:
            return self._finish_message_outcome(
                key=key,
                target=target,
                state="failed",
                reason="transport_rejected",
                external_ref=None,
                correlation_id=correlation_id,
                audit_details={"outcome": "rejected"},
            )
        return self._finish_message_outcome(
            key=key,
            target=target,
            state="uncertain",
            reason="transport_response_invalid",
            external_ref=None,
            correlation_id=correlation_id,
            audit_details={"outcome": "uncertain", "reason": "malformed transport response"},
        )

    def _finish_message_outcome(
        self,
        *,
        key: str,
        target: str,
        state: str,
        reason: str | None,
        external_ref: str | None,
        correlation_id: str,
        audit_details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _, now = self._now()
        result = self._message_result(
            key=key,
            target=target,
            status=state,
            reason=reason,
            external_ref=external_ref,
            replayed=False,
        )
        with self._store.transaction() as tx:
            tx.transition(
                key,
                from_state="in_flight",
                to_state=state,
                now=now,
                external_ref=external_ref,
                result=result,
            )
            if state == "confirmed":
                tx.append_audit(
                    timestamp=now,
                    event="external_result_confirmed",
                    action="send_message",
                    target=target,
                    reason=None,
                    details={"idempotency_key": key, **dict(audit_details or {})},
                    correlation_id=correlation_id,
                )
            else:
                tx.append_audit(
                    timestamp=now,
                    event="action_failed",
                    action="send_message",
                    target=target,
                    reason=reason,
                    details={
                        "idempotency_key": key,
                        "state": state,
                        **dict(audit_details or {}),
                    },
                    correlation_id=correlation_id,
                )
        return result

    def _recover_message_in_flight(
        self, row: Mapping[str, Any], *, replayed: bool
    ) -> dict[str, Any]:
        _, now = self._now()
        result = self._message_result(
            key=row["idempotency_key"],
            target=row["target"],
            status="uncertain",
            reason="in_flight_unconfirmed",
            external_ref=None,
            replayed=replayed,
        )
        with self._store.transaction() as tx:
            tx.transition(
                row["idempotency_key"],
                from_state="in_flight",
                to_state="uncertain",
                now=now,
                external_ref=None,
                result=result,
            )
            tx.append_audit(
                timestamp=now,
                event="recovery_reconciled",
                action="send_message",
                target=row["target"],
                reason="in_flight_unconfirmed",
                details={
                    "idempotency_key": row["idempotency_key"],
                    "attempts": row["attempts"],
                    "external_ref": None,
                },
                correlation_id=row["correlation_id"],
            )
        return result

    def _recover_message_intent(
        self, row: Mapping[str, Any], *, replayed: bool
    ) -> dict[str, Any]:
        key = row["idempotency_key"]
        target = row["target"]
        request = row["request"]
        approval_id = row["approval_id"]
        correlation_id = row["correlation_id"]
        now_dt, now = self._now()

        def fail(reason: str) -> dict[str, Any]:
            result = self._message_result(
                key=key,
                target=target,
                status="failed",
                reason=reason,
                external_ref=None,
                replayed=replayed,
            )
            with self._store.transaction() as tx:
                tx.transition(
                    key,
                    from_state="intent",
                    to_state="failed",
                    now=now,
                    external_ref=None,
                    result=result,
                )
                tx.append_audit(
                    timestamp=now,
                    event="action_blocked",
                    action="send_message",
                    target=target,
                    reason=reason,
                    details={"idempotency_key": key, "recovery": True},
                    correlation_id=correlation_id,
                )
            return result

        if self._store.kill_switch_active():
            return fail("kill_switch_active")
        decision = self._evaluate_policy(
            correlation_id=correlation_id,
            key=key,
            action="send_message",
            target=target,
            payload=request,
            request_id=request.get("message_id", key),
            approval_id=approval_id,
            now=now,
        )
        if not decision["allowed"]:
            return fail("policy_never")
        required_approval = decision["tier"] == "wait_for_approval"
        blocked_reason: str | None = None
        with self._store.transaction() as tx:
            if tx.kill_switch_state()["engaged"]:
                blocked_reason = "kill_switch_active"
            elif required_approval:
                failure, approval = self._approval_failure(
                    tx,
                    approval_id=approval_id,
                    action="send_message",
                    target=target,
                    payload_hash_value=row["payload_hash"],
                    key=key,
                    now_dt=now_dt,
                    allow_same_key=True,
                )
                if failure is not None:
                    blocked_reason = failure
                elif approval is not None and approval["consumed_by_key"] is None:
                    if not tx.consume_approval(approval_id, key, now):  # type: ignore[arg-type]
                        blocked_reason = "approval_invalid"
            if blocked_reason is None and tx.has_opted_out(target):
                blocked_reason = "opted_out"
            if blocked_reason is None:
                tx.transition(
                    key,
                    from_state="intent",
                    to_state="in_flight",
                    now=now,
                    expected_attempts=0,
                )
                tx.increment_attempts(key, now=now)
                tx.append_audit(
                    timestamp=now,
                    event="external_call_started",
                    action="send_message",
                    target=target,
                    reason=None,
                    details={"idempotency_key": key, "attempt": 1, "recovery": True},
                    correlation_id=correlation_id,
                )
        if blocked_reason is not None:
            return fail(blocked_reason)
        return self._send_message_after_inflight(
            key=key,
            target=target,
            request=request,
            correlation_id=correlation_id,
        )

    # ------------------------------------------------------------ order dispatch

    def submit_pilot_order(self, request: Mapping[str, Any]) -> dict[str, Any]:
        validated = self._validate_order_request(request)
        business = {k: v for k, v in validated.items() if k != "approval_id"}
        approval_id = validated.get("approval_id")
        pilot_id = business["pilot_id"]
        identifiers = order_identifiers(
            pilot_id=pilot_id,
            product_id=business["product_id"],
            kind=business["kind"],
            approval_id=approval_id,
        )
        key = identifiers["idempotency_key"]
        order_id = identifiers["order_id"]
        run_id = identifiers["run_id"]
        phash = payload_hash(business)

        existing = self._store.get_ledger(key)
        if existing is not None:
            return self._handle_existing(existing, payload_hash_value=phash, replayed=True)

        correlation_id = uuid.uuid4().hex
        now_dt, now = self._now()

        if self._store.kill_switch_active():
            return self._blocked(
                action="submit_order",
                target=pilot_id,
                key=key,
                reason="kill_switch_active",
                correlation_id=correlation_id,
                order_id=order_id,
            )

        decision = self._evaluate_policy(
            correlation_id=correlation_id,
            key=key,
            action="submit_order",
            target=pilot_id,
            payload=business,
            request_id=order_id,
            approval_id=approval_id,
            now=now,
        )
        if not decision["allowed"]:
            return self._blocked(
                action="submit_order",
                target=pilot_id,
                key=key,
                reason="policy_never",
                correlation_id=correlation_id,
                details={
                    "tier": decision["tier"],
                    "rule_ids": decision["rule_ids"],
                    "invalid_policy_response": decision["invalid_detail"] is not None,
                },
                order_id=order_id,
            )

        # Pilot and change orders always require an owner approval, regardless
        # of the policy tier: the policy gate may restrict but not waive it.
        try:
            with self._store.transaction() as tx:
                if tx.kill_switch_state()["engaged"]:
                    return self._blocked_tx(
                        tx,
                        timestamp=now,
                        action="submit_order",
                        target=pilot_id,
                        key=key,
                        reason="kill_switch_active",
                        correlation_id=correlation_id,
                        order_id=order_id,
                    )
                failure, _approval = self._approval_failure(
                    tx,
                    approval_id=approval_id,
                    action="submit_order",
                    target=pilot_id,
                    payload_hash_value=phash,
                    key=key,
                    now_dt=now_dt,
                    allow_same_key=False,
                )
                if failure is not None:
                    return self._blocked_tx(
                        tx,
                        timestamp=now,
                        action="submit_order",
                        target=pilot_id,
                        key=key,
                        reason=failure,
                        correlation_id=correlation_id,
                        details={"approval_id": approval_id},
                        order_id=order_id,
                    )
                if not tx.consume_approval(approval_id, key, now):  # type: ignore[arg-type]
                    return self._blocked_tx(
                        tx,
                        timestamp=now,
                        action="submit_order",
                        target=pilot_id,
                        key=key,
                        reason="approval_invalid",
                        correlation_id=correlation_id,
                        details={"approval_id": approval_id},
                        order_id=order_id,
                    )
                tx.insert_intent(
                    {
                        "idempotency_key": key,
                        "action": "submit_order",
                        "target": pilot_id,
                        "request": business,
                        "payload_hash": phash,
                        "policy_decision": {
                            "tier": decision["tier"],
                            "rule_ids": decision["rule_ids"],
                            "allowed": decision["allowed"],
                        },
                        "approval_id": approval_id,
                        "correlation_id": correlation_id,
                        "order_id": order_id,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                tx.insert_order(
                    {
                        "order_id": order_id,
                        "idempotency_key": key,
                        "run_id": run_id,
                        "pilot_id": pilot_id,
                        "product_id": business["product_id"],
                        "kind": business["kind"],
                        "payload": business,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                tx.append_audit(
                    timestamp=now,
                    event="intent_recorded",
                    action="submit_order",
                    target=pilot_id,
                    reason=None,
                    details={
                        "idempotency_key": key,
                        "order_id": order_id,
                        "run_id": run_id,
                        "payload_hash": phash,
                        "policy_tier": decision["tier"],
                        "rule_ids": decision["rule_ids"],
                        "approval_id": approval_id,
                    },
                    correlation_id=correlation_id,
                )
        except DuplicateLedgerKey:
            existing = self._store.get_ledger(key)
            if existing is None:
                raise
            return self._handle_existing(existing, payload_hash_value=phash, replayed=True)

        return self._run_order_submission(
            key=key,
            target=pilot_id,
            business=business,
            order_id=order_id,
            run_id=run_id,
            correlation_id=correlation_id,
            from_state="intent",
            replayed=False,
        )

    def _fail_order_before_inflight(
        self,
        *,
        key: str,
        target: str,
        order_id: str,
        reason: str,
        correlation_id: str,
        from_state: str,
        replayed: bool,
    ) -> dict[str, Any]:
        _, now = self._now()
        result = self._order_result(
            key=key,
            target=target,
            status="failed",
            reason=reason,
            external_ref=None,
            replayed=replayed,
            order_id=order_id,
        )
        with self._store.transaction() as tx:
            tx.transition(
                key,
                from_state=from_state,
                to_state="failed",
                now=now,
                external_ref=None,
                result=result,
            )
            tx.update_order(
                order_id,
                now=now,
                submission_state="failed",
                factory_state=None,
                live=False,
            )
            tx.append_audit(
                timestamp=now,
                event="action_failed",
                action="submit_order",
                target=target,
                reason=reason,
                details={"idempotency_key": key, "order_id": order_id},
                correlation_id=correlation_id,
            )
        return result

    def _run_order_submission(
        self,
        *,
        key: str,
        target: str,
        business: Mapping[str, Any],
        order_id: str,
        run_id: str,
        correlation_id: str,
        from_state: str,
        replayed: bool,
    ) -> dict[str, Any]:
        # ``describe`` is the contract-version handshake. It is a read-only
        # boundary call made only after the durable intent exists.
        try:
            self._factory.describe()
        except Exception as exc:
            return self._fail_order_before_inflight(
                key=key,
                target=target,
                order_id=order_id,
                reason="factory_contract_error",
                correlation_id=correlation_id,
                from_state=from_state,
                replayed=replayed,
            )

        _, now = self._now()
        with self._store.transaction() as tx:
            tx.transition(
                key,
                from_state=from_state,
                to_state="in_flight",
                now=now,
                expected_attempts=0,
            )
            row = tx.increment_attempts(key, now=now)
            tx.append_audit(
                timestamp=now,
                event="external_call_started",
                action="submit_order",
                target=target,
                reason=None,
                details={
                    "idempotency_key": key,
                    "order_id": order_id,
                    "attempt": row["attempts"],
                },
                correlation_id=correlation_id,
            )

        submitted = {"order_id": order_id, "run_id": run_id, **deepcopy(dict(business))}
        try:
            response = self._factory.submit_order(submitted)
        except Exception as exc:
            return self._finish_order_outcome(
                key=key,
                target=target,
                order_id=order_id,
                state="uncertain",
                reason="factory_error",
                external_ref=None,
                correlation_id=correlation_id,
                replayed=replayed,
                audit_details={"error_type": type(exc).__name__, "outcome": "uncertain"},
            )

        if response.get("accepted") is not True:
            return self._finish_order_outcome(
                key=key,
                target=target,
                order_id=order_id,
                state="failed",
                reason="factory_rejected",
                external_ref=None,
                correlation_id=correlation_id,
                replayed=replayed,
                audit_details={"outcome": "rejected"},
            )

        return self._confirm_order_with_status(
            key=key,
            target=target,
            order_id=order_id,
            correlation_id=correlation_id,
            replayed=replayed,
        )

    def _confirm_order_with_status(
        self,
        *,
        key: str,
        target: str,
        order_id: str,
        correlation_id: str,
        replayed: bool,
    ) -> dict[str, Any]:
        factory_state: dict[str, Any] | None = None
        status_error: str | None = None
        try:
            observed = self._factory.order_status(order_id)
            factory_state = dict(observed)
        except Exception as exc:
            status_error = f"{type(exc).__name__}: {exc}"
        now_dt, now = self._now()
        is_live = bool(
            factory_state is not None and factory_state.get("state") == "live"
        )
        result = self._order_result(
            key=key,
            target=target,
            status="confirmed",
            reason=None,
            external_ref=order_id,
            replayed=replayed,
            order_id=order_id,
            factory_state=factory_state,
            live=is_live,
        )
        with self._store.transaction() as tx:
            tx.transition(
                key,
                from_state="in_flight",
                to_state="confirmed",
                now=now,
                external_ref=order_id,
                result=result,
            )
            tx.update_order(
                order_id,
                now=now,
                submission_state="confirmed",
                factory_state=factory_state,
                live=is_live,
            )
            if factory_state is not None:
                tx.append_audit(
                    timestamp=now,
                    event="order_status_observed",
                    action="submit_order",
                    target=target,
                    reason=None,
                    details={
                        "order_id": order_id,
                        "state": factory_state.get("state"),
                        "stage": factory_state.get("stage"),
                        "live": is_live,
                    },
                    correlation_id=correlation_id,
                )
            tx.append_audit(
                timestamp=now,
                event="external_result_confirmed",
                action="submit_order",
                target=target,
                reason=None,
                details={
                    "idempotency_key": key,
                    "order_id": order_id,
                    "external_ref": order_id,
                    "factory_state": factory_state.get("state") if factory_state else None,
                    "live": is_live,
                    "status_error": status_error,
                },
                correlation_id=correlation_id,
            )
        return result

    def _finish_order_outcome(
        self,
        *,
        key: str,
        target: str,
        order_id: str,
        state: str,
        reason: str | None,
        external_ref: str | None,
        correlation_id: str,
        replayed: bool,
        audit_details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _, now = self._now()
        result = self._order_result(
            key=key,
            target=target,
            status=state,
            reason=reason,
            external_ref=external_ref,
            replayed=replayed,
            order_id=order_id,
            factory_state=None,
            live=False,
        )
        with self._store.transaction() as tx:
            tx.transition(
                key,
                from_state="in_flight",
                to_state=state,
                now=now,
                external_ref=external_ref,
                result=result,
            )
            tx.update_order(
                order_id,
                now=now,
                submission_state=state if state in {"failed", "uncertain"} else "confirmed",
                factory_state=None,
                live=False,
            )
            tx.append_audit(
                timestamp=now,
                event="action_failed",
                action="submit_order",
                target=target,
                reason=reason,
                details={
                    "idempotency_key": key,
                    "order_id": order_id,
                    "state": state,
                    **dict(audit_details or {}),
                },
                correlation_id=correlation_id,
            )
        return result

    @staticmethod
    def _is_unknown_order(state: Mapping[str, Any]) -> bool:
        return state.get("state") == "failed" and state.get("note") == "unknown order_id"

    def _recover_order_in_flight(
        self, row: Mapping[str, Any], *, replayed: bool
    ) -> dict[str, Any]:
        key = row["idempotency_key"]
        order_id = row["order_id"]
        target = row["target"]
        correlation_id = row["correlation_id"]
        order = self._store.get_order(order_id) if order_id else None
        if order is None:
            raise OrderNotFound(str(order_id))

        observed: dict[str, Any] | None = None
        status_error: str | None = None
        try:
            observed = dict(self._factory.order_status(order_id))
        except Exception as exc:
            status_error = f"{type(exc).__name__}: {exc}"

        if observed is not None and not self._is_unknown_order(observed):
            _, now = self._now()
            is_live = observed.get("state") == "live"
            result = self._order_result(
                key=key,
                target=target,
                status="confirmed",
                reason=None,
                external_ref=order_id,
                replayed=replayed,
                order_id=order_id,
                factory_state=observed,
                live=is_live,
            )
            with self._store.transaction() as tx:
                tx.transition(
                    key,
                    from_state="in_flight",
                    to_state="confirmed",
                    now=now,
                    external_ref=order_id,
                    result=result,
                )
                tx.update_order(
                    order_id,
                    now=now,
                    submission_state="confirmed",
                    factory_state=observed,
                    live=is_live,
                )
                tx.append_audit(
                    timestamp=now,
                    event="recovery_reconciled",
                    action="submit_order",
                    target=target,
                    reason="confirmed_via_status",
                    details={
                        "idempotency_key": key,
                        "order_id": order_id,
                        "observed_state": observed.get("state"),
                        "observed_stage": observed.get("stage"),
                        "live": is_live,
                        "resubmitted": False,
                    },
                    correlation_id=correlation_id,
                )
                tx.append_audit(
                    timestamp=now,
                    event="external_result_confirmed",
                    action="submit_order",
                    target=target,
                    reason=None,
                    details={
                        "idempotency_key": key,
                        "order_id": order_id,
                        "external_ref": order_id,
                        "recovered": True,
                    },
                    correlation_id=correlation_id,
                )
            return result

        if observed is None:
            # Status could not be read; do not risk a duplicate order.
            _, now = self._now()
            result = self._order_result(
                key=key,
                target=target,
                status="uncertain",
                reason="status_unavailable",
                external_ref=None,
                replayed=replayed,
                order_id=order_id,
            )
            with self._store.transaction() as tx:
                tx.transition(
                    key,
                    from_state="in_flight",
                    to_state="uncertain",
                    now=now,
                    external_ref=None,
                    result=result,
                )
                tx.update_order(order_id, now=now, submission_state="uncertain")
                tx.append_audit(
                    timestamp=now,
                    event="recovery_reconciled",
                    action="submit_order",
                    target=target,
                    reason="status_unavailable",
                    details={
                        "idempotency_key": key,
                        "order_id": order_id,
                        "status_error": status_error,
                    },
                    correlation_id=correlation_id,
                )
            return result

        # Factory reports unknown order. A kill switch blocks the retry: an
        # in-flight/unknown order is left uncertain, never resubmitted while
        # the kill switch is engaged.
        _, now = self._now()
        if self._store.kill_switch_active():
            result = self._order_result(
                key=key,
                target=target,
                status="uncertain",
                reason="kill_switch_active",
                external_ref=None,
                replayed=replayed,
                order_id=order_id,
            )
            with self._store.transaction() as tx:
                tx.transition(
                    key,
                    from_state="in_flight",
                    to_state="uncertain",
                    now=now,
                    external_ref=None,
                    result=result,
                )
                tx.update_order(order_id, now=now, submission_state="uncertain")
                tx.append_audit(
                    timestamp=now,
                    event="action_blocked",
                    action="submit_order",
                    target=target,
                    reason="kill_switch_active",
                    details={
                        "idempotency_key": key,
                        "order_id": order_id,
                        "recovery": True,
                        "resubmitted": False,
                    },
                    correlation_id=correlation_id,
                )
                tx.append_audit(
                    timestamp=now,
                    event="recovery_reconciled",
                    action="submit_order",
                    target=target,
                    reason="kill_switch_active",
                    details={
                        "idempotency_key": key,
                        "order_id": order_id,
                        "resubmitted": False,
                    },
                    correlation_id=correlation_id,
                )
            return result

        # Factory reports unknown order: retry submit_order once with the same
        # deterministic order_id and run_id (never mint a new order id).
        with self._store.transaction() as tx:
            retry_row = tx.increment_attempts(key, now=now)
            tx.append_audit(
                timestamp=now,
                event="external_call_started",
                action="submit_order",
                target=target,
                reason="factory_order_unknown_retry",
                details={
                    "idempotency_key": key,
                    "order_id": order_id,
                    "attempt": retry_row["attempts"],
                    "recovery": True,
                },
                correlation_id=correlation_id,
            )
        business = row["request"]
        submitted = {
            "order_id": order_id,
            "run_id": order["run_id"],
            **deepcopy(dict(business)),
        }
        try:
            response = self._factory.submit_order(submitted)
        except Exception as exc:
            return self._finish_order_outcome(
                key=key,
                target=target,
                order_id=order_id,
                state="uncertain",
                reason="factory_error",
                external_ref=None,
                correlation_id=correlation_id,
                replayed=replayed,
                audit_details={
                    "error_type": type(exc).__name__,
                    "outcome": "uncertain",
                    "recovery": True,
                },
            )
        if response.get("accepted") is not True:
            return self._finish_order_outcome(
                key=key,
                target=target,
                order_id=order_id,
                state="failed",
                reason="factory_rejected",
                external_ref=None,
                correlation_id=correlation_id,
                replayed=replayed,
                audit_details={"outcome": "rejected", "recovery": True},
            )
        return self._confirm_order_with_status(
            key=key,
            target=target,
            order_id=order_id,
            correlation_id=correlation_id,
            replayed=replayed,
        )

    def _recover_order_intent(
        self, row: Mapping[str, Any], *, replayed: bool
    ) -> dict[str, Any]:
        key = row["idempotency_key"]
        target = row["target"]
        order_id = row["order_id"]
        business = row["request"]
        approval_id = row["approval_id"]
        correlation_id = row["correlation_id"]
        now_dt, now = self._now()

        def fail(reason: str) -> dict[str, Any]:
            return self._fail_order_before_inflight(
                key=key,
                target=target,
                order_id=order_id,
                reason=reason,
                correlation_id=correlation_id,
                from_state="intent",
                replayed=replayed,
            )

        if self._store.kill_switch_active():
            return fail("kill_switch_active")
        decision = self._evaluate_policy(
            correlation_id=correlation_id,
            key=key,
            action="submit_order",
            target=target,
            payload=business,
            request_id=order_id or key,
            approval_id=approval_id,
            now=now,
        )
        if not decision["allowed"]:
            return fail("policy_never")
        blocked_reason: str | None = None
        with self._store.transaction() as tx:
            if tx.kill_switch_state()["engaged"]:
                blocked_reason = "kill_switch_active"
            else:
                failure, approval = self._approval_failure(
                    tx,
                    approval_id=approval_id,
                    action="submit_order",
                    target=target,
                    payload_hash_value=row["payload_hash"],
                    key=key,
                    now_dt=now_dt,
                    allow_same_key=True,
                )
                if failure is not None:
                    blocked_reason = failure
                elif approval is not None and approval["consumed_by_key"] is None:
                    if not tx.consume_approval(approval_id, key, now):  # type: ignore[arg-type]
                        blocked_reason = "approval_invalid"
        if blocked_reason is not None:
            return fail(blocked_reason)
        order = self._store.get_order(order_id) if order_id else None
        if order is None:
            raise OrderNotFound(str(order_id))
        return self._run_order_submission(
            key=key,
            target=target,
            business=business,
            order_id=order_id,
            run_id=order["run_id"],
            correlation_id=correlation_id,
            from_state="intent",
            replayed=replayed,
        )

    # -------------------------------------------------------- status and queries

    def refresh_order_status(self, order_id: str) -> dict[str, Any]:
        if not isinstance(order_id, str) or not order_id:
            raise ValueError("order_id must be a non-empty string")
        row = self._store.get_ledger_by_order_id(order_id)
        order = self._store.get_order(order_id)
        if row is None or order is None:
            raise OrderNotFound(order_id)
        observed = dict(self._factory.order_status(order_id))
        _, now = self._now()
        is_live = observed.get("state") == "live"
        stored_result = row.get("result")
        stored_reason = (
            stored_result.get("reason") if isinstance(stored_result, Mapping) else None
        )
        result = self._order_result(
            key=row["idempotency_key"],
            target=row["target"],
            status=row["state"],
            reason=stored_reason,
            external_ref=row["external_ref"],
            replayed=False,
            order_id=order_id,
            factory_state=observed,
            live=is_live,
        )
        with self._store.transaction() as tx:
            tx.update_order(order_id, now=now, factory_state=observed, live=is_live)
            tx.update_ledger_result(row["idempotency_key"], result, now=now)
            tx.append_audit(
                timestamp=now,
                event="order_status_observed",
                action="submit_order",
                target=row["target"],
                reason=None,
                details={
                    "order_id": order_id,
                    "state": observed.get("state"),
                    "stage": observed.get("stage"),
                    "live": is_live,
                    "refresh": True,
                },
                correlation_id=row["correlation_id"],
            )
        return result

    def recover_in_flight(
        self, *, skip_idempotency_keys: set[str] | None = None
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        skip = skip_idempotency_keys or set()
        for row in self._store.list_unfinished():
            if row["idempotency_key"] in skip:
                continue
            state = row["state"]
            if row["action"] == "send_message":
                if state == "in_flight":
                    results.append(self._recover_message_in_flight(row, replayed=False))
                else:
                    results.append(self._recover_message_intent(row, replayed=False))
            else:
                if state == "in_flight":
                    results.append(self._recover_order_in_flight(row, replayed=False))
                else:
                    results.append(self._recover_order_intent(row, replayed=False))
        return results

    def _handle_existing(
        self,
        row: Mapping[str, Any],
        *,
        payload_hash_value: str,
        replayed: bool,
    ) -> dict[str, Any]:
        if row["payload_hash"] != payload_hash_value:
            return self._blocked(
                action=row["action"],
                target=row["target"],
                key=row["idempotency_key"],
                reason="idempotency_conflict",
                correlation_id=row["correlation_id"],
                details={
                    "expected_payload_hash": row["payload_hash"],
                    "received_payload_hash": payload_hash_value,
                },
                order_id=row.get("order_id"),
            )
        if row["state"] in {"confirmed", "failed", "uncertain"}:
            return self._stored_result(row, replayed=replayed)
        if row["action"] == "send_message":
            if row["state"] == "in_flight":
                return self._recover_message_in_flight(row, replayed=replayed)
            return self._recover_message_intent(row, replayed=replayed)
        if row["state"] == "in_flight":
            return self._recover_order_in_flight(row, replayed=replayed)
        return self._recover_order_intent(row, replayed=replayed)

    def ledger_records(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._store.list_ledger())

    def audit_records(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._store.list_audit())
