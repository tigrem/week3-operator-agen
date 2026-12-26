"""Sim Hours Relay transport client and worker.

The Relay MCP server (``/api/mcp/relay``) is stateless JSON over Streamable
HTTP.  A relay endpoint long-polls ``endpoint_inbox_next``, acknowledges an
item with ``endpoint_inbox_ack``, handles the item, and answers with
``endpoint_reply``.  This module implements only that verified transport
boundary.  Contract-specific tool behaviour is supplied by an injected
dispatcher, so no operator-contract input or output field names are guessed
here.

The relay key is held only in memory, is never printed or logged, and is read
from the environment only when :meth:`RelayConfig.from_env` is called.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

RELAY_ENV_URL = "SIMHOURS_RELAY_URL"
RELAY_ENV_KEY = "SIMHOURS_RELAY_KEY"
RELAY_MAX_OUTPUT_BYTES = 64 * 1024
RELAY_MAX_WAIT_S = 25
RELAY_DEFAULT_WAIT_S = 20
RELAY_ITEM_KINDS = frozenset({"call", "health", "probe", "webhook"})
RELAY_REPLY_STATUSES = frozenset({"accepted", "duplicate", "expired", "unknown"})
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
_DIAGNOSTIC_TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DIAGNOSTIC_CATEGORY_UNKNOWN = "unknown"


class RelayError(RuntimeError):
    """Base class for Relay transport failures."""


class RelayAuthError(RelayError):
    """Fatal Relay authentication or authorization failure."""


class RelayTransientError(RelayError):
    """Retryable network, timeout, rate-limit or server failure."""


class RelayProtocolError(RelayError):
    """The Relay server returned a response that violates its wire schema."""


class RelayOutputTooLarge(RelayError):
    """A reply's JSON output exceeds the documented 64 KiB limit."""


class RelayConfigError(RelayError):
    """Required Relay configuration is missing or invalid."""


class RelayDispatchError(RelayError):
    """A dispatcher rejected handling an item with a contract error code.

    ``category`` is an optional fixed diagnostic label for the failing
    validation branch. It is used only in worker diagnostics and never in
    the error reply or exception text.
    """

    def __init__(self, code: str, message: str = "", *, category: str | None = None) -> None:
        if not isinstance(code, str) or not _ERROR_CODE_RE.fullmatch(code):
            raise ValueError("error code must match ^[a-z][a-z0-9_.]{0,63}$")
        if category is not None and (
            not isinstance(category, str) or not _ERROR_CODE_RE.fullmatch(category)
        ):
            raise ValueError("diagnostic category must match ^[a-z][a-z0-9_.]{0,63}$")
        self.code = code
        self.message = str(message)[:500]
        self.category = category
        super().__init__(f"{code}: {self.message}" if self.message else code)


def redact(text: Any, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Return text with every supplied secret removed."""

    out = str(text)
    for secret in secrets:
        if secret:
            out = out.replace(str(secret), "[REDACTED]")
    return out


def _canonical_json_bytes(value: Any) -> bytes:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise RelayProtocolError("value is not JSON serializable") from exc
    return text.encode("utf-8")


def _validate_message_id(message_id: Any) -> str:
    if not isinstance(message_id, str) or not _MESSAGE_ID_RE.fullmatch(message_id):
        raise RelayProtocolError("invalid message_id")
    return message_id


def _is_loopback_host(host: str | None) -> bool:
    return (host or "").lower() in {"localhost", "127.0.0.1", "::1"}


def _validate_relay_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RelayConfigError("SIMHOURS_RELAY_URL must be an http(s) URL with a host")
    if parsed.username or parsed.password:
        raise RelayConfigError("SIMHOURS_RELAY_URL must not contain credentials")
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
        raise RelayConfigError("SIMHOURS_RELAY_URL must use https outside local loopback")
    return url


@dataclass(frozen=True)
class RelayConfig:
    """Runtime Relay configuration.

    ``key`` is excluded from repr so a configuration object cannot leak it
    through logs or tracebacks.
    """

    url: str
    key: str = field(repr=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "RelayConfig":
        """Read Relay configuration from the process environment at call time."""

        env = os.environ if environ is None else environ
        url = (env.get(RELAY_ENV_URL) or "").strip()
        key = (env.get(RELAY_ENV_KEY) or "").strip()
        missing = [
            name
            for name, value in ((RELAY_ENV_URL, url), (RELAY_ENV_KEY, key))
            if not value
        ]
        if missing:
            raise RelayConfigError(
                "missing required environment variable(s): " + ", ".join(missing)
            )
        return cls(url=_validate_relay_url(url), key=key)


def _parse_tool_result(result: Any) -> Any:
    if not isinstance(result, Mapping):
        raise RelayProtocolError("tools/call result is not an object")
    if result.get("isError") is True:
        text = ""
        content = result.get("content")
        if isinstance(content, list):
            parts = [
                str(part.get("text"))
                for part in content
                if isinstance(part, Mapping) and isinstance(part.get("text"), str)
            ]
            text = "\n".join(parts)
        raise RelayDispatchError("relay_tool_error", text[:500] or "Relay tool returned an error")
    if "structuredContent" in result:
        return result["structuredContent"]
    content = result.get("content")
    if isinstance(content, list):
        texts = [
            part["text"]
            for part in content
            if isinstance(part, Mapping)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ]
        if texts:
            text = "\n".join(texts)
            try:
                return json.loads(text)
            except (TypeError, ValueError):
                return text
    # Some minimal MCP servers return an object result directly.
    return result


class RelayClient:
    """Minimal client for the Sim Hours Relay MCP server.

    Only the four relay tools documented by Sim Hours are exposed:
    ``endpoint_inbox_next``, ``endpoint_inbox_ack``, ``endpoint_reply`` and
    ``run_webhook_send``.  The client never invokes a model, the operator
    runtime or any other external service.
    """

    def __init__(
        self,
        url: str,
        key: str,
        *,
        timeout: float = 35.0,
        protocol_version: str = "2025-03-26",
        max_attempts: int = 4,
        backoff_s: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        transport: Callable[[str, str, dict[str, str], bytes, float], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        if not isinstance(key, str) or not key.strip():
            raise RelayConfigError("Relay key must be a non-empty string")
        self.url = _validate_relay_url(url)
        self._key = key.strip()
        self.timeout = max(1.0, float(timeout))
        self.protocol_version = protocol_version
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_s = max(0.0, float(backoff_s))
        self._sleep = sleep
        self._transport = transport or self._http_request
        self._lock = threading.RLock()
        self._request_id = 0
        self._session_id: str | None = None
        self._initialized = False
        self._closed = False

    def __repr__(self) -> str:
        return f"RelayClient(url={self.url!r}, key='[REDACTED]')"

    def redact(self, text: Any) -> str:
        """Redact this client's relay key from text."""

        return redact(text, (self._key,))

    def close(self) -> None:
        """Mark the client closed.  In-flight requests time out normally."""

        self._closed = True

    # -- HTTP / MCP plumbing -------------------------------------------------

    @staticmethod
    def _http_request(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlsplit(url)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        if parsed.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                parsed.hostname or "",
                parsed.port or 443,
                timeout=timeout,
                context=ssl.create_default_context(),
            )
        else:
            conn = http.client.HTTPConnection(
                parsed.hostname or "",
                parsed.port or 80,
                timeout=timeout,
            )
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            response_headers = {k.lower(): v for k, v in response.getheaders()}
            return response.status, response_headers, raw
        finally:
            conn.close()

    def _next_id(self) -> int:
        with self._lock:
            self._request_id += 1
            return self._request_id

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self._key}",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._initialized:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def _post_once(self, payload: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, str], bytes]:
        body = _canonical_json_bytes(payload)
        try:
            status, headers, raw = self._transport(
                "POST", self.url, self._headers(), body, timeout
            )
        except (OSError, TimeoutError, http.client.HTTPException) as exc:
            raise RelayTransientError(
                self.redact(f"network error calling Relay: {type(exc).__name__}: {exc}")
            ) from exc
        return int(status), {str(k).lower(): str(v) for k, v in headers.items()}, raw

    def _parse_mcp_response(
        self,
        status: int,
        headers: Mapping[str, str],
        raw: bytes,
        expected_id: int | None,
        *,
        allow_empty: bool = False,
    ) -> Any:
        if status in (401, 403):
            raise RelayAuthError(f"Relay authorization failed (HTTP {status})")
        if status in (429, 500, 502, 503, 504):
            raise RelayTransientError(f"Relay HTTP {status}")
        if status >= 400:
            snippet = raw[:300].decode("utf-8", errors="replace")
            raise RelayError(self.redact(f"Relay HTTP {status}: {snippet}"))
        if status == 202 or not raw:
            if allow_empty or status == 202:
                return None
            raise RelayProtocolError("empty Relay response")
        content_type = headers.get("content-type", "").lower()
        messages: list[Any] = []
        if "text/event-stream" in content_type:
            data_lines: list[str] = []
            for line in raw.decode("utf-8", errors="replace").splitlines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                elif not line.strip() and data_lines:
                    try:
                        messages.append(json.loads("\n".join(data_lines)))
                    except ValueError:
                        pass
                    data_lines = []
            if data_lines:
                try:
                    messages.append(json.loads("\n".join(data_lines)))
                except ValueError:
                    pass
            if not messages:
                raise RelayProtocolError("Relay returned an empty event stream")
        else:
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise RelayProtocolError("Relay returned invalid JSON") from exc
            messages = decoded if isinstance(decoded, list) else [decoded]
        selected: Any = None
        if expected_id is not None:
            for message in messages:
                if isinstance(message, Mapping) and message.get("id") == expected_id:
                    selected = message
                    break
        if selected is None:
            for message in messages:
                if isinstance(message, Mapping) and ("result" in message or "error" in message):
                    selected = message
                    break
        if selected is None:
            raise RelayProtocolError("Relay response did not contain a JSON-RPC result")
        if not isinstance(selected, Mapping):
            raise RelayProtocolError("Relay JSON-RPC response is not an object")
        if "error" in selected:
            err = selected.get("error")
            if isinstance(err, Mapping):
                code = err.get("code")
                message = self.redact(str(err.get("message") or ""))[:300]
                raise RelayError(f"Relay JSON-RPC error {code}: {message}")
            raise RelayError("Relay returned a malformed JSON-RPC error")
        return selected.get("result")

    def _rpc(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        notification: bool = False,
        timeout: float | None = None,
        retry_transient: bool = True,
    ) -> Any:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = dict(params)
        request_id: int | None = None
        if not notification:
            request_id = self._next_id()
            payload["id"] = request_id
        attempts = self.max_attempts if retry_transient else 1
        last_error: RelayTransientError | None = None
        for attempt in range(1, attempts + 1):
            try:
                status, headers, raw = self._post_once(payload, timeout or self.timeout)
                message = self._parse_mcp_response(
                    status,
                    headers,
                    raw,
                    request_id,
                    allow_empty=notification,
                )
                if notification:
                    return None
                if message is None:
                    raise RelayProtocolError("Relay returned an empty result")
                return message
            except RelayTransientError as exc:
                last_error = exc
                if attempt >= attempts:
                    raise
                if self.backoff_s:
                    self._sleep(self.backoff_s * (2 ** (attempt - 1)))
        raise last_error or RelayTransientError("Relay request failed")

    def initialize(self, *, force: bool = False) -> None:
        """Perform the MCP initialize handshake once (or again if forced)."""

        with self._lock:
            if self._initialized and not force:
                return
            if force:
                self._session_id = None
                self._initialized = False
            init_id = self._next_id()
            payload = {
                "jsonrpc": "2.0",
                "id": init_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": self.protocol_version,
                    "capabilities": {},
                    "clientInfo": {"name": "trp2-week3-operator-agent", "version": "0.1.0"},
                },
            }
            last_error: RelayTransientError | None = None
            for attempt in range(1, self.max_attempts + 1):
                try:
                    status, headers, raw = self._post_once(payload, self.timeout)
                    self._parse_mcp_response(status, headers, raw, init_id)
                    session_id = headers.get("mcp-session-id")
                    if session_id:
                        self._session_id = session_id
                    self._initialized = True
                    break
                except RelayTransientError as exc:
                    last_error = exc
                    if attempt >= self.max_attempts:
                        raise
                    if self.backoff_s:
                        self._sleep(self.backoff_s * (2 ** (attempt - 1)))
            else:
                raise last_error or RelayTransientError("Relay initialize failed")
            # The initialized notification has no JSON-RPC response body.
            status, headers, raw = self._post_once(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}, self.timeout
            )
            self._parse_mcp_response(status, headers, raw, None, allow_empty=True)

    def _call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        if self._closed:
            raise RelayError("Relay client is closed")
        with self._lock:
            self.initialize()
            result = self._rpc(
                "tools/call",
                {"name": name, "arguments": dict(arguments)},
                timeout=timeout,
            )
            try:
                return _parse_tool_result(result)
            except RelayDispatchError as exc:
                raise RelayDispatchError(exc.code, self.redact(exc.message)) from None

    # -- Verified relay tools ------------------------------------------------

    def inbox_next(self, wait_s: int = RELAY_DEFAULT_WAIT_S) -> dict[str, Any] | None:
        """Long-poll for one item; return ``None`` when the inbox is empty."""

        try:
            wait = int(wait_s)
        except (TypeError, ValueError) as exc:
            raise ValueError("wait_s must be an integer between 0 and 25") from exc
        wait = max(0, min(RELAY_MAX_WAIT_S, wait))
        payload = self._call_tool(
            "endpoint_inbox_next",
            {"wait_s": wait},
            timeout=max(35.0, float(wait) + 15.0),
        )
        if not isinstance(payload, Mapping) or "item" not in payload:
            raise RelayProtocolError("endpoint_inbox_next response missing 'item'")
        item = payload.get("item")
        if item is None:
            return None
        if not isinstance(item, Mapping):
            raise RelayProtocolError("endpoint_inbox_next item is not an object")
        return dict(item)

    def ack(self, message_id: str) -> Any:
        """Acknowledge an item so Relay does not re-offer it after 30 s."""

        mid = _validate_message_id(message_id)
        return self._call_tool("endpoint_inbox_ack", {"message_id": mid})

    def reply(
        self,
        message_id: str,
        *,
        output: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
    ) -> Any:
        """Answer one inbox item with an output object or an error object."""

        mid = _validate_message_id(message_id)
        if (output is None) == (error is None):
            raise ValueError("endpoint_reply requires exactly one of output or error")
        arguments: dict[str, Any] = {"message_id": mid}
        if error is not None:
            if not isinstance(error, Mapping):
                raise ValueError("error must be an object with a code")
            code = error.get("code")
            if not isinstance(code, str) or not _ERROR_CODE_RE.fullmatch(code):
                raise ValueError("error.code must match ^[a-z][a-z0-9_.]{0,63}$")
            normalized_error: dict[str, Any] = {"code": code}
            if "message" in error and error.get("message") is not None:
                normalized_error["message"] = str(error["message"])[:500]
            arguments["error"] = normalized_error
        else:
            if not isinstance(output, Mapping):
                raise ValueError("output must be a JSON object")
            normalized_output = dict(output)
            encoded = _canonical_json_bytes(normalized_output)
            if len(encoded) > RELAY_MAX_OUTPUT_BYTES:
                raise RelayOutputTooLarge(
                    f"reply output exceeds {RELAY_MAX_OUTPUT_BYTES} bytes"
                )
            arguments["output"] = normalized_output
        result = self._call_tool("endpoint_reply", arguments)
        # Reply status is a string or {"status": "..."}; expose it unchanged
        # but reject an obviously malformed response.
        status = result.get("status") if isinstance(result, Mapping) else result
        if status not in RELAY_REPLY_STATUSES:
            raise RelayProtocolError("endpoint_reply returned an unknown status")
        return result

    def run_webhook_send(
        self,
        run_id: str,
        webhook_id: str,
        type: str,
        *,
        data: Mapping[str, Any] | None = None,
        in_reply_to: str | None = None,
    ) -> Any:
        """Send a run webhook through Relay (idempotent on ``webhook_id``)."""

        arguments: dict[str, Any] = {
            "run_id": run_id,
            "webhook_id": webhook_id,
            "type": type,
        }
        if data is not None:
            if not isinstance(data, Mapping):
                raise ValueError("data must be a JSON object")
            arguments["data"] = dict(data)
        if in_reply_to is not None:
            arguments["in_reply_to"] = str(in_reply_to)[:64]
        return self._call_tool("run_webhook_send", arguments)


class RelayWorker:
    """Sequential long-poll worker for the Sim Hours Relay inbox.

    ``dispatcher`` is called with each verified inbox item and returns a JSON
    object for ``endpoint_reply`` (or raises :class:`RelayDispatchError` with
    a contract error code).  The worker never guesses operator contract tool
    arguments or outputs itself.
    """

    def __init__(
        self,
        client: RelayClient | Any,
        dispatcher: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | Any,
        *,
        wait_s: int = RELAY_DEFAULT_WAIT_S,
        error_backoff_s: float = 1.0,
        idle_delay_s: float = 0.0,
        on_error: Callable[[str, str], None] | None = None,
        on_start: Callable[[], None] | None = None,
    ) -> None:
        if not isinstance(wait_s, int) or isinstance(wait_s, bool) or not 0 <= wait_s <= RELAY_MAX_WAIT_S:
            raise ValueError(f"wait_s must be an integer from 0 to {RELAY_MAX_WAIT_S}")
        if not callable(dispatcher) and not hasattr(dispatcher, "handle_item"):
            raise TypeError("dispatcher must be callable or provide handle_item(item)")
        self.client = client
        self.dispatcher = dispatcher
        self.wait_s = wait_s
        self.error_backoff_s = max(0.0, float(error_backoff_s))
        self.idle_delay_s = max(0.0, float(idle_delay_s))
        self._on_error = on_error
        self._on_start = on_start
        self._stop = threading.Event()
        self._reply_lock = threading.Lock()
        self._replied: set[str] = set()

    def stop(self) -> None:
        """Request a graceful stop; interrupts any error backoff wait."""

        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def _safe(self, text: Any) -> str:
        redact_fn = getattr(self.client, "redact", None)
        if callable(redact_fn):
            return str(redact_fn(text))[:500]
        return str(text)[:500]

    def _record_error(self, operation: str, error: Any) -> None:
        if self._on_error is not None:
            self._on_error(operation, self._safe(error))

    @staticmethod
    def _diagnostic_tool(item: Mapping[str, Any]) -> str:
        """Return a sanitized tool name for diagnostics, or ``unknown``."""

        tool = item.get("tool")
        if isinstance(tool, str) and _DIAGNOSTIC_TOOL_RE.fullmatch(tool):
            return tool
        return _DIAGNOSTIC_CATEGORY_UNKNOWN

    @staticmethod
    def _dispatch_diagnostic(item: Mapping[str, Any], exc: RelayDispatchError) -> str:
        """Build a fixed diagnostic label: code, tool name, branch category.

        Only allowlisted-shaped values are included. Error message text and
        request content are never part of this line.
        """

        tool = RelayWorker._diagnostic_tool(item)
        category = exc.category or _DIAGNOSTIC_CATEGORY_UNKNOWN
        return f"{exc.code} tool={tool} category={category}"

    def _dispatch_item(self, item: Mapping[str, Any]) -> Mapping[str, Any]:
        handler = self.dispatcher
        if callable(handler):
            result = handler(item)
        else:
            result = handler.handle_item(item)
        if result is None:
            return {}
        if not isinstance(result, Mapping):
            raise RelayDispatchError("invalid_output", "dispatcher must return a JSON object")
        return dict(result)

    @staticmethod
    def _error_object(code: str, message: str = "") -> dict[str, Any]:
        if not _ERROR_CODE_RE.fullmatch(code):
            code = "internal_error"
        out: dict[str, Any] = {"code": code}
        if message:
            out["message"] = message[:500]
        return out

    def _reply_once(
        self,
        message_id: str,
        *,
        output: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
    ) -> Any:
        with self._reply_lock:
            if message_id in self._replied:
                return None
            # Mark before the network attempt: a failed reply must not trigger
            # duplicate dispatch when Relay re-offers the same message_id.
            self._replied.add(message_id)
        try:
            return self.client.reply(message_id, output=output, error=error)
        except RelayOutputTooLarge:
            return self.client.reply(
                message_id,
                error=self._error_object("endpoint_response_too_large"),
            )

    def handle_item(self, item: Mapping[str, Any]) -> bool:
        """Acknowledge and handle one item, replying exactly once."""

        if not isinstance(item, Mapping):
            raise RelayProtocolError("inbox item is not an object")
        message_id = item.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            self._record_error("item", "inbox item missing message_id")
            return False
        with self._reply_lock:
            if message_id in self._replied:
                return True
        try:
            self.client.ack(message_id)
        except RelayAuthError:
            raise
        except Exception as exc:
            # Continue to handle: a missing ack only allows a 30 s re-offer,
            # and the first reply still wins on the server.
            self._record_error("ack", exc)
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in RELAY_ITEM_KINDS:
            self._reply_once(
                message_id,
                error=self._error_object("unsupported_item_kind", "unsupported inbox item kind"),
            )
            return True
        if kind == "call" and not isinstance(item.get("tool"), str):
            self._reply_once(
                message_id,
                error=self._error_object("invalid_item", f"{kind} item missing tool"),
            )
            return True
        try:
            output = self._dispatch_item(item)
        except RelayDispatchError as exc:
            # Record only the validated error code, sanitized tool name and
            # fixed branch category; exc.message may echo request content or
            # provider details and must not be logged here.
            self._record_error("dispatch", self._dispatch_diagnostic(item, exc))
            self._reply_once(
                message_id,
                error=self._error_object(exc.code, self._safe(exc.message)),
            )
            return True
        except Exception as exc:
            self._record_error("dispatch", exc)
            message = self._safe(f"{type(exc).__name__}: {exc}")
            self._reply_once(
                message_id,
                error=self._error_object("internal_error", message),
            )
            return True
        try:
            self._reply_once(message_id, output=output)
        except RelayAuthError:
            raise
        except Exception as exc:
            self._record_error("reply", exc)
            return True
        return True

    def run_once(self, wait_s: int | None = None) -> bool:
        """Poll and handle at most one item; return whether an item arrived."""

        wait = self.wait_s if wait_s is None else wait_s
        item = self.client.inbox_next(wait)
        if item is None:
            return False
        return self.handle_item(item)

    def run_forever(self) -> None:
        """Poll until :meth:`stop` or a fatal authentication failure."""

        if self._on_start is not None:
            try:
                self._on_start()
            except Exception:
                pass  # a diagnostic hook must never abort the polling loop
        while not self._stop.is_set():
            try:
                processed = self.run_once(self.wait_s)
            except RelayAuthError:
                raise
            except RelayDispatchError as exc:
                self._record_error("relay", exc)
                if self.error_backoff_s and self._stop.wait(self.error_backoff_s):
                    break
                continue
            except Exception as exc:
                self._record_error("poll", exc)
                if self.error_backoff_s and self._stop.wait(self.error_backoff_s):
                    break
                continue
            if not processed and self.idle_delay_s:
                if self._stop.wait(self.idle_delay_s):
                    break
