"""Contract-safe dispatcher for verified Relay inbox items.

The dispatcher validates the Relay inbox envelope itself and handles only
transport-level work whose shape is documented:

* ``webhook`` items are persisted to SQLite before the documented ``{}``
  acknowledgement is returned, with duplicate/conflict detection on
  ``message_id`` and ``webhook_id``.
* ``call`` and ``health`` items are routed only to a schema-verified
  :class:`~operator_agent.operator_contract.OperatorContractAdapter`.
  The default is fail-closed because the authoritative ``operator@1.0.0``
  schemas are not present in this repository.
* ``probe`` items fail closed because the probe request semantics are not
  implemented here.

No request body, tool arguments, or message content is logged or put into
an exception message.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from .identifiers import sha256_hex
from .operator_contract import OPERATOR_CONTRACT_TOOLS, OperatorContractAdapter
from .relay import RelayDispatchError

_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
_TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_INBOX_KINDS = frozenset({"call", "health", "probe", "webhook"})
_WEBHOOK_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbound_events (
    message_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    event_type TEXT NOT NULL,
    webhook_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_inbound_webhook
    ON inbound_events(kind, webhook_id);
"""


class InboundEventConflict(RuntimeError):
    """A duplicate envelope key was reused with a different event."""


def _json_text(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


class InboundEventStore:
    """Durable inbound webhook capture with dedupe and conflict checks."""

    def __init__(self, state_dir: str | Path, *, clock: Any = None) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "inbound_events.sqlite3"
        self._clock = clock
        self._closed = False
        with self._connect() as connection:
            connection.executescript(_WEBHOOK_SCHEMA)

    @property
    def closed(self) -> bool:
        return self._closed

    def _now(self) -> str:
        value = (
            self._clock()
            if self._clock is not None
            else datetime.now(timezone.utc)
        )
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError("clock() must return a timezone-aware datetime")
        return (
            value.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._closed:
            raise RuntimeError("inbound event store is closed")
        connection = sqlite3.connect(str(self.db_path), timeout=10.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA busy_timeout = 10000")
            yield connection
            connection.commit()
        except Exception:
            try:
                connection.rollback()
            except Exception:
                pass
            raise
        finally:
            connection.close()

    def record_webhook(
        self,
        *,
        message_id: str,
        run_id: str,
        event_type: str,
        webhook_id: str,
        body: Any,
    ) -> str:
        """Persist one webhook; return ``recorded`` or ``duplicate``."""

        payload_json = _json_text(body)
        envelope_json = _json_text(
            {
                "run_id": run_id,
                "event_type": event_type,
                "webhook_id": webhook_id,
                "body": body,
            }
        )
        payload_hash = sha256_hex(envelope_json)
        received_at = self._now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "INSERT OR IGNORE INTO inbound_events "
                "(message_id, run_id, kind, event_type, webhook_id, "
                " payload_hash, payload_json, received_at) "
                "VALUES (?, ?, 'webhook', ?, ?, ?, ?, ?)",
                (
                    message_id,
                    run_id,
                    event_type,
                    webhook_id,
                    payload_hash,
                    payload_json,
                    received_at,
                ),
            )
            if cursor.rowcount == 1:
                return "recorded"
            existing = connection.execute(
                "SELECT * FROM inbound_events "
                "WHERE message_id = ? OR (kind = 'webhook' AND webhook_id = ?)",
                (message_id, webhook_id),
            ).fetchone()
        if existing is None:
            raise RuntimeError("inbound event insert was ignored without a match")
        if existing["payload_hash"] != payload_hash:
            raise InboundEventConflict("message_id or webhook_id reused with different event")
        return "duplicate"

    def get_event(self, message_id: str) -> dict[str, Any] | None:
        """Return one stored event, including its JSON-decoded body."""

        if self._closed:
            raise RuntimeError("inbound event store is closed")
        connection = sqlite3.connect(str(self.db_path), timeout=10.0)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT * FROM inbound_events WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        result = dict(row)
        result["body"] = json.loads(result.pop("payload_json"))
        return result

    def count(self) -> int:
        if self._closed:
            raise RuntimeError("inbound event store is closed")
        connection = sqlite3.connect(str(self.db_path), timeout=10.0)
        try:
            row = connection.execute(
                "SELECT COUNT(*) FROM inbound_events"
            ).fetchone()
            return int(row[0]) if row is not None else 0
        finally:
            connection.close()

    def close(self) -> None:
        """Mark the store closed; connections are per operation."""

        self._closed = True


class OperatorDispatcher:
    """Dispatcher passed to :class:`operator_agent.relay.RelayWorker`.

    ``runtime_runner`` and ``control_plane`` are the live internal
    execution boundaries wired at startup.  They are intentionally not
    reachable from unverified operator tools: a future contract adapter
    must translate only schema-verified requests into those internal calls.
    """

    def __init__(
        self,
        *,
        runtime_runner: Any,
        control_plane: Any,
        event_store: InboundEventStore,
        contract_adapter: OperatorContractAdapter | None = None,
    ) -> None:
        if not callable(getattr(runtime_runner, "run", None)):
            raise TypeError("runtime_runner must provide callable run()")
        if not callable(getattr(control_plane, "dispatch_message", None)) or not callable(
            getattr(control_plane, "submit_pilot_order", None)
        ):
            raise TypeError(
                "control_plane must provide dispatch_message() and submit_pilot_order()"
            )
        if not isinstance(event_store, InboundEventStore):
            raise TypeError("event_store must be an InboundEventStore")
        if contract_adapter is not None and not callable(
            getattr(contract_adapter, "invoke", None)
        ):
            raise TypeError("contract_adapter must provide callable invoke()")
        self._runtime_runner = runtime_runner
        self._control_plane = control_plane
        self._event_store = event_store
        self._contract_adapter = contract_adapter
        self._closed = False

    @property
    def runtime_runner(self) -> Any:
        return self._runtime_runner

    @property
    def control_plane(self) -> Any:
        return self._control_plane

    @property
    def event_store(self) -> InboundEventStore:
        return self._event_store

    @property
    def contract_adapter(self) -> OperatorContractAdapter | None:
        return self._contract_adapter

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Idempotently close the dispatcher and its event store."""

        if self._closed:
            return
        self._closed = True
        try:
            self._event_store.close()
        except Exception:
            pass

    def __call__(self, item: Mapping[str, Any]) -> Mapping[str, Any]:
        return self.handle_item(item)

    @staticmethod
    def _require_message_id(item: Mapping[str, Any]) -> str:
        message_id = item.get("message_id")
        if not isinstance(message_id, str) or not _MESSAGE_ID_RE.fullmatch(message_id):
            raise RelayDispatchError(
                "invalid_item", "invalid or missing message_id",
                category="dispatcher_envelope_message_id",
            )
        return message_id

    @staticmethod
    def _require_run_id(item: Mapping[str, Any]) -> str:
        run_id = item.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            raise RelayDispatchError(
                "invalid_request", "item requires non-empty run_id",
                category="dispatcher_envelope_run_id",
            )
        return run_id

    @staticmethod
    def _require_tool_and_args(item: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        tool = item.get("tool")
        if not isinstance(tool, str) or not _TOOL_RE.fullmatch(tool):
            raise RelayDispatchError(
                "invalid_request", "item requires a valid tool name",
                category="dispatcher_envelope_tool",
            )
        args = item.get("args")
        if not isinstance(args, Mapping):
            raise RelayDispatchError(
                "invalid_request", "item requires an args object",
                category="dispatcher_envelope_args_type",
            )
        if not all(isinstance(key, str) for key in args):
            raise RelayDispatchError(
                "invalid_request", "args keys must be strings",
                category="dispatcher_envelope_args_keys",
            )
        return tool, deepcopy(dict(args))

    def _invoke_contract(
        self,
        *,
        kind: str,
        tool: str,
        args: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        if tool not in OPERATOR_CONTRACT_TOOLS:
            raise RelayDispatchError(
                "unsupported_tool", "tool is not in operator@1.0.0",
                category="dispatcher_unsupported_tool",
            )
        adapter = self._contract_adapter
        if adapter is None:
            code = (
                "health_schema_unavailable"
                if kind == "health"
                else "contract_schema_unavailable"
            )
            raise RelayDispatchError(
                code, "operator@1.0.0 input/output schemas are not verified",
                category="dispatcher_schema_unavailable",
            )
        verified = (
            getattr(adapter, "verified_health_tools", frozenset())
            if kind == "health"
            else getattr(adapter, "verified_tools", frozenset())
        )
        if not isinstance(verified, (set, frozenset, tuple, list)) or tool not in verified:
            code = (
                "health_schema_unavailable"
                if kind == "health"
                else "contract_schema_unavailable"
            )
            raise RelayDispatchError(
                code, "operator@1.0.0 input/output schemas are not verified",
                category="dispatcher_schema_unavailable",
            )
        try:
            result = adapter.invoke(
                kind=kind,
                tool=tool,
                args=deepcopy(dict(args)),
                item=deepcopy(dict(item)),
            )
        except RelayDispatchError:
            raise
        except Exception as exc:
            # Never echo adapter exception text: it could contain request
            # content, tokens, or provider details.
            raise RelayDispatchError(
                "adapter_error", type(exc).__name__,
                category="dispatcher_adapter_error",
            ) from None
        if not isinstance(result, Mapping):
            raise RelayDispatchError(
                "invalid_output", "contract adapter must return a JSON object",
                category="dispatcher_output_type",
            )
        detached = deepcopy(dict(result))
        try:
            _json_text(detached)
        except (TypeError, ValueError):
            raise RelayDispatchError(
                "invalid_output", "contract adapter output is not valid JSON",
                category="dispatcher_output_json",
            ) from None
        return detached

    def _handle_webhook(self, item: Mapping[str, Any]) -> Mapping[str, Any]:
        message_id = self._require_message_id(item)
        run_id = self._require_run_id(item)
        event_type = item.get("type")
        webhook_id = item.get("webhook_id")
        if not isinstance(event_type, str) or not event_type.strip():
            raise RelayDispatchError(
                "invalid_request", "webhook item requires non-empty type",
                category="dispatcher_webhook_type",
            )
        if not isinstance(webhook_id, str) or not webhook_id.strip():
            raise RelayDispatchError(
                "invalid_request", "webhook item requires non-empty webhook_id",
                category="dispatcher_webhook_id",
            )
        if "body" not in item:
            raise RelayDispatchError(
                "invalid_request", "webhook item requires body",
                category="dispatcher_webhook_body",
            )
        body = item.get("body")
        try:
            _json_text(body)
        except (TypeError, ValueError):
            raise RelayDispatchError(
                "invalid_request", "webhook body must be JSON serializable",
                category="dispatcher_webhook_body_json",
            ) from None
        try:
            self._event_store.record_webhook(
                message_id=message_id,
                run_id=run_id,
                event_type=event_type,
                webhook_id=webhook_id,
                body=body,
            )
        except InboundEventConflict:
            raise RelayDispatchError(
                "event_conflict", "message_id or webhook_id conflict",
                category="dispatcher_webhook_conflict",
            ) from None
        except Exception as exc:
            raise RelayDispatchError(
                "storage_error", "failed to persist inbound event",
                category="dispatcher_webhook_storage",
            ) from None
        return {}

    def handle_item(self, item: Mapping[str, Any]) -> Mapping[str, Any]:
        """Validate and handle one Relay inbox item."""

        if self._closed:
            raise RelayDispatchError(
                "dispatcher_closed", "dispatcher is closed",
                category="dispatcher_closed",
            )
        if not isinstance(item, Mapping):
            raise RelayDispatchError(
                "invalid_item", "inbox item must be an object",
                category="dispatcher_envelope_item_type",
            )
        message_id = self._require_message_id(item)
        kind = item.get("kind")
        if not isinstance(kind, str) or not kind:
            raise RelayDispatchError(
                "invalid_item", "inbox item missing kind",
                category="dispatcher_envelope_kind",
            )
        if kind not in _INBOX_KINDS:
            raise RelayDispatchError(
                "unsupported_item_kind", "unsupported inbox item kind",
                category="dispatcher_envelope_kind",
            )

        if kind == "call":
            # Operator Contract calls carry their tool-specific identifiers
            # (run_id, event_id, stop_id) inside args. The Relay call envelope
            # has no documented top-level run_id requirement, so do not apply
            # the webhook/probe envelope check here.
            tool, args = self._require_tool_and_args(item)
            return self._invoke_contract(
                kind="call", tool=tool, args=args, item=item
            )
        if kind == "health":
            # Health items are not guaranteed to carry run_id; the transport
            # only requires message_id and kind. Default to the describe
            # tool with empty args when the envelope omits them.
            tool = item.get("tool")
            if not isinstance(tool, str) or not tool:
                tool = "describe"
            args = item.get("args")
            if not isinstance(args, Mapping):
                args = {}
            return self._invoke_contract(
                kind="health", tool=tool, args=dict(args), item=item
            )
        if kind == "webhook":
            return self._handle_webhook(item)
        # probe
        self._require_run_id(item)
        if "request" not in item:
            raise RelayDispatchError(
                "invalid_request", "probe item requires request",
                category="dispatcher_probe_request",
            )
        raise RelayDispatchError(
            "probe_unavailable", "probe handling is not implemented",
            category="dispatcher_probe_unavailable",
        )
