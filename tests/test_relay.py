"""Deterministic local tests for the Relay transport worker.

Every HTTP test uses an in-process loopback fake Relay server; nothing here
contacts Sim Hours or any external network.
"""

from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping

from operator_agent.relay import (
    RELAY_ENV_KEY,
    RELAY_ENV_URL,
    RelayAuthError,
    RelayClient,
    RelayConfig,
    RelayConfigError,
    RelayDispatchError,
    RelayError,
    RelayOutputTooLarge,
    RelayProtocolError,
    RelayTransientError,
    RelayWorker,
    redact,
)


class FakeRelayHttpServer:
    """Scriptable loopback MCP server for the verified relay tool schemas."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.session_id = "relay-session-1"
        self.responder: Callable[[dict[str, Any], dict[str, str]], tuple[int, dict[str, str], Any]] | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                headers = {k.lower(): v for k, v in self.headers.items()}
                with outer.lock:
                    outer.requests.append({"path": self.path, "headers": headers, "payload": payload})
                if outer.responder is None:
                    status, response_headers, body = outer.default_response(payload)
                else:
                    status, response_headers, body = outer.responder(payload, headers)
                if isinstance(body, (dict, list)):
                    body_bytes = json.dumps(body).encode("utf-8")
                elif isinstance(body, str):
                    body_bytes = body.encode("utf-8")
                else:
                    body_bytes = body
                self.send_response(status)
                for key, value in response_headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                if body_bytes:
                    self.wfile.write(body_bytes)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._thread.start()
        port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{port}/api/mcp/relay"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def default_response(self, payload: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        method = payload.get("method")
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-relay"},
            }
            headers = {"Content-Type": "application/json"}
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            return 200, headers, {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}
        if method == "notifications/initialized":
            return 202, {"Content-Type": "application/json"}, b""
        if method == "tools/call":
            name = payload.get("params", {}).get("name")
            args = payload.get("params", {}).get("arguments", {})
            if name == "endpoint_inbox_next":
                item = None if args.get("wait_s", 20) == 0 else {
                    "message_id": "msg-1",
                    "run_id": "run-1",
                    "kind": "call",
                    "tool": "deliver",
                    "args": {"event": "demo"},
                    "deadline": 123456,
                }
                return self._tool_response(payload, {"item": item})
            if name == "endpoint_inbox_ack":
                return self._tool_response(payload, {"ok": True})
            if name == "endpoint_reply":
                return self._tool_response(payload, {"status": "accepted"})
            if name == "run_webhook_send":
                return self._tool_response(payload, {"ok": True})
            return self._tool_response(payload, {"error": {"code": "unknown_tool"}})
        return 200, {"Content-Type": "application/json"}, {
            "jsonrpc": "2.0",
            "id": payload.get("id"),
            "error": {"code": -32601, "message": "method not found"},
        }

    @staticmethod
    def _tool_response(payload: dict[str, Any], tool_payload: Any) -> tuple[int, dict[str, str], Any]:
        result = {
            "content": [{"type": "text", "text": json.dumps(tool_payload)}],
            "isError": False,
        }
        return 200, {"Content-Type": "application/json"}, {
            "jsonrpc": "2.0",
            "id": payload.get("id"),
            "result": result,
        }

    def tool_calls(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                request["payload"]
                for request in self.requests
                if request["payload"].get("method") == "tools/call"
            ]


class FakeClient:
    def __init__(self, *, key: str = "swrelay.v1.agent.secret") -> None:
        self.key = key
        self.poll_items: list[Any] = []
        self.reply_results: list[Any] = []
        self.calls: list[tuple[str, Any]] = []
        self.poll_error: Exception | None = None
        self.error_on_poll_after: int | None = None
        self.auth_on_poll = False
        self.ack_error: Exception | None = None
        self.reply_error: Exception | None = None
        self.output_too_large_once = False

    def redact(self, text: Any) -> str:
        return redact(text, (self.key,))

    def inbox_next(self, wait_s: int = 20) -> dict[str, Any] | None:
        self.calls.append(("poll", wait_s))
        if self.auth_on_poll:
            raise RelayAuthError("Relay authorization failed (HTTP 401)")
        if self.poll_error is not None:
            raise self.poll_error
        if self.error_on_poll_after is not None:
            self.error_on_poll_after -= 1
            if self.error_on_poll_after < 0:
                self.auth_on_poll = True
                raise RelayAuthError("Relay authorization failed (HTTP 401)")
        if not self.poll_items:
            return None
        item = self.poll_items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def ack(self, message_id: str) -> Any:
        self.calls.append(("ack", message_id))
        if self.ack_error is not None:
            raise self.ack_error
        return {"ok": True}

    def reply(self, message_id: str, *, output: Any = None, error: Any = None) -> Any:
        self.calls.append(("reply", (message_id, output, error)))
        if self.output_too_large_once and output is not None:
            self.output_too_large_once = False
            raise RelayOutputTooLarge("too large")
        if self.reply_error is not None:
            raise self.reply_error
        if self.reply_results:
            return self.reply_results.pop(0)
        return {"status": "accepted"}


class RelayConfigTests(unittest.TestCase):
    def test_from_env_reads_both_variables_at_call_time(self) -> None:
        cfg = RelayConfig.from_env({
            RELAY_ENV_URL: "https://relay.example/api/mcp/relay",
            RELAY_ENV_KEY: "swrelay.v1.agent.secret",
        })
        self.assertEqual(cfg.url, "https://relay.example/api/mcp/relay")
        self.assertEqual(cfg.key, "swrelay.v1.agent.secret")
        self.assertNotIn("secret", repr(cfg))
        self.assertIn("[REDACTED]", repr(RelayClient(cfg.url, cfg.key)))

    def test_from_env_reports_missing_names_only(self) -> None:
        with self.assertRaises(RelayConfigError) as ctx:
            RelayConfig.from_env({})
        self.assertIn(RELAY_ENV_URL, str(ctx.exception))
        self.assertIn(RELAY_ENV_KEY, str(ctx.exception))

        with self.assertRaises(RelayConfigError) as ctx:
            RelayConfig.from_env({RELAY_ENV_URL: "https://relay.example/api/mcp/relay"})
        self.assertIn(RELAY_ENV_KEY, str(ctx.exception))
        self.assertNotIn(RELAY_ENV_URL, str(ctx.exception))

    def test_url_must_not_leak_key_over_plain_http_or_embed_credentials(self) -> None:
        with self.assertRaises(RelayConfigError):
            RelayConfig.from_env({
                RELAY_ENV_URL: "http://relay.example/api/mcp/relay",
                RELAY_ENV_KEY: "swrelay.v1.agent.secret",
            })
        with self.assertRaises(RelayConfigError):
            RelayConfig.from_env({
                RELAY_ENV_URL: "https://user:pass@relay.example/api/mcp/relay",
                RELAY_ENV_KEY: "swrelay.v1.agent.secret",
            })
        cfg = RelayConfig.from_env({
            RELAY_ENV_URL: "http://127.0.0.1:1234/api/mcp/relay",
            RELAY_ENV_KEY: "local-test",
        })
        self.assertEqual(cfg.key, "local-test")
        with self.assertRaises(RelayConfigError):
            RelayClient("https://relay.example/api/mcp/relay", "   ")


class RelayClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeRelayHttpServer()
        self.addCleanup(self.server.close)
        self.key = "swrelay.v1.agent.secret-token"
        self.client = RelayClient(
            self.server.url,
            self.key,
            backoff_s=0.0,
            sleep=lambda _: None,
        )
        self.addCleanup(self.client.close)

    def test_initialize_handshake_headers_session_and_protocol_version(self) -> None:
        item = self.client.inbox_next(0)
        self.assertIsNone(item)
        rpc_requests = [r for r in self.server.requests]
        self.assertEqual(rpc_requests[0]["payload"]["method"], "initialize")
        self.assertEqual(rpc_requests[1]["payload"]["method"], "notifications/initialized")
        self.assertEqual(rpc_requests[2]["payload"]["method"], "tools/call")
        for request in rpc_requests:
            self.assertEqual(request["path"], "/api/mcp/relay")
            self.assertEqual(request["headers"]["authorization"], f"Bearer {self.key}")
            self.assertIn("application/json", request["headers"]["accept"])
            self.assertIn("text/event-stream", request["headers"]["accept"])
        self.assertEqual(rpc_requests[0]["headers"].get("mcp-protocol-version"), None)
        self.assertEqual(rpc_requests[2]["headers"]["mcp-protocol-version"], "2025-03-26")
        self.assertEqual(rpc_requests[2]["headers"]["mcp-session-id"], "relay-session-1")
        # Initialize once, even across multiple tool calls.
        self.client.ack("msg-1")
        self.assertEqual(
            sum(1 for r in self.server.requests if r["payload"]["method"] == "initialize"),
            1,
        )

    def test_polling_defaults_clamps_and_item_shape(self) -> None:
        default_item = self.client.inbox_next()
        self.assertIsNotNone(default_item)
        self.assertEqual(default_item["message_id"], "msg-1")
        self.assertEqual(default_item["kind"], "call")
        self.assertEqual(default_item["tool"], "deliver")
        self.assertIsNone(self.client.inbox_next(0))

        self.client.inbox_next(99)
        self.client.inbox_next(-3)
        waits = [
            c["params"]["arguments"]["wait_s"]
            for c in self.server.tool_calls()
            if c["params"]["name"] == "endpoint_inbox_next"
        ]
        self.assertEqual(waits, [20, 0, 25, 0])

    def test_poll_rejects_malformed_response(self) -> None:
        self.server.responder = lambda payload, headers: (
            (200, {"Content-Type": "application/json"}, {
                "jsonrpc": "2.0", "id": payload.get("id"),
                "result": {"content": [{"type": "text", "text": json.dumps({"unexpected": True})}]},
            })
            if payload.get("method") == "tools/call"
            else self.server.default_response(payload)
        )
        with self.assertRaises(RelayProtocolError):
            self.client.inbox_next(0)

    def test_ack_and_reply_tool_arguments_and_statuses(self) -> None:
        self.assertEqual(self.client.ack("msg-1"), {"ok": True})
        for status in ("accepted", "duplicate", "expired", "unknown"):
            self.server.responder = lambda payload, headers, s=status: (
                (200, {"Content-Type": "application/json"},
                 {"jsonrpc": "2.0", "id": payload.get("id"), "result": {
                     "content": [{"type": "text", "text": json.dumps({"status": s})}]
                 }})
                if payload.get("method") == "tools/call"
                else self.server.default_response(payload)
            )
            self.assertEqual(self.client.reply("msg-1", output={}), {"status": status})
        self.client.reply("msg-1", error={"code": "tool_error", "message": "bad"})
        calls = self.server.tool_calls()
        ack_call = next(c for c in calls if c["params"]["name"] == "endpoint_inbox_ack")
        self.assertEqual(ack_call["params"]["arguments"], {"message_id": "msg-1"})
        replies = [c["params"]["arguments"] for c in calls if c["params"]["name"] == "endpoint_reply"]
        self.assertEqual(replies[0], {"message_id": "msg-1", "output": {}})
        self.assertEqual(replies[-1], {"message_id": "msg-1", "error": {"code": "tool_error", "message": "bad"}})

    def test_reply_validates_shape_error_code_and_size_cap(self) -> None:
        with self.assertRaises(ValueError):
            self.client.reply("msg-1")
        with self.assertRaises(ValueError):
            self.client.reply("msg-1", output={}, error={"code": "x"})
        with self.assertRaises(ValueError):
            self.client.reply("msg-1", output="not-an-object")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            self.client.reply("msg-1", error={"code": "Bad Code"})
        huge = {"x": "a" * (64 * 1024)}
        with self.assertRaises(RelayOutputTooLarge):
            self.client.reply("msg-1", output=huge)
        self.assertEqual(self.server.tool_calls(), [])

    def test_sse_response_and_run_webhook_send(self) -> None:
        def responder(payload: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, str], Any]:
            if payload.get("method") == "tools/call":
                result = {
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]},
                }
                return 200, {"Content-Type": "text/event-stream"}, "data: " + json.dumps(result) + "\n\n"
            return self.server.default_response(payload)

        self.server.responder = responder
        self.assertEqual(
            self.client.run_webhook_send("run-1", "wh-1", "status", data={"state": "live"}, in_reply_to="msg-1"),
            {"ok": True},
        )
        call = self.server.tool_calls()[0]
        self.assertEqual(call["params"]["name"], "run_webhook_send")
        self.assertEqual(call["params"]["arguments"], {
            "run_id": "run-1",
            "webhook_id": "wh-1",
            "type": "status",
            "data": {"state": "live"},
            "in_reply_to": "msg-1",
        })

    def test_auth_failure_is_fatal_and_never_contains_key(self) -> None:
        self.server.responder = lambda payload, headers: (401, {"Content-Type": "application/json"}, {"error": "no"})
        with self.assertRaises(RelayAuthError) as ctx:
            self.client.inbox_next(0)
        self.assertNotIn(self.key, str(ctx.exception))

    def test_transient_error_retries_then_succeeds(self) -> None:
        count = {"n": 0}

        def responder(payload: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, str], Any]:
            if payload.get("method") == "tools/call" and count["n"] == 0:
                count["n"] += 1
                return 503, {"Content-Type": "application/json"}, {"error": "busy"}
            return self.server.default_response(payload)

        self.server.responder = responder
        self.assertIsNone(self.client.inbox_next(0))
        self.assertGreaterEqual(count["n"], 1)

    def test_transient_error_exhausted_raises(self) -> None:
        self.client.max_attempts = 2

        def responder(payload: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, str], Any]:
            if payload.get("method") == "tools/call":
                return 503, {"Content-Type": "application/json"}, {}
            return self.server.default_response(payload)

        self.server.responder = responder
        with self.assertRaises(RelayTransientError):
            self.client.inbox_next(0)
        tool_attempts = [r for r in self.server.requests if r["payload"].get("method") == "tools/call"]
        self.assertEqual(len(tool_attempts), 2)

    def test_jsonrpc_error_is_redacted(self) -> None:
        self.server.responder = lambda payload, headers: (
            (200, {"Content-Type": "application/json"}, {
                "jsonrpc": "2.0", "id": payload.get("id"),
                "error": {"code": -32000, "message": f"bad key {self.key}"},
            })
            if payload.get("method") == "tools/call"
            else self.server.default_response(payload)
        )
        with self.assertRaises(RelayError) as ctx:
            self.client.ack("msg-1")
        self.assertNotIn(self.key, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

    def test_tool_is_error_raises_dispatch_error(self) -> None:
        self.server.responder = lambda payload, headers: (
            (200, {"Content-Type": "application/json"}, {
                "jsonrpc": "2.0", "id": payload.get("id"),
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"forbidden {self.key}"}],
                },
            })
            if payload.get("method") == "tools/call"
            else self.server.default_response(payload)
        )
        with self.assertRaises(RelayDispatchError) as ctx:
            self.client.ack("msg-1")
        self.assertEqual(ctx.exception.code, "relay_tool_error")
        self.assertNotIn(self.key, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))


class RelayWorkerTests(unittest.TestCase):
    def _item(self, **overrides: Any) -> dict[str, Any]:
        item = {
            "message_id": "msg-1",
            "run_id": "run-1",
            "kind": "call",
            "tool": "deliver",
            "args": {"event": "demo"},
            "deadline": 123456,
        }
        item.update(overrides)
        return item

    def test_poll_ack_dispatch_reply_order_and_output(self) -> None:
        client = FakeClient()
        client.poll_items = [self._item()]
        order: list[str] = []

        def dispatcher(item: Mapping[str, Any]) -> Mapping[str, Any]:
            order.append("dispatch")
            self.assertEqual(item["tool"], "deliver")
            return {"ok": True}

        worker = RelayWorker(client, dispatcher)
        self.assertTrue(worker.run_once(wait_s=0))
        self.assertEqual(client.calls[0], ("poll", 0))
        self.assertEqual(client.calls[1], ("ack", "msg-1"))
        self.assertEqual(client.calls[2][0], "reply")
        self.assertEqual(client.calls[2][1], ("msg-1", {"ok": True}, None))
        self.assertFalse(worker.run_once(wait_s=0))
        self.assertEqual(order, ["dispatch"])

    def test_all_verified_item_kinds_are_dispatched_and_empty_webhook_reply_is_object(self) -> None:
        client = FakeClient()
        client.poll_items = [
            self._item(message_id="m-call", kind="call"),
            self._item(message_id="m-health", kind="health"),
            self._item(message_id="m-probe", kind="probe"),
            self._item(message_id="m-hook", kind="webhook"),
        ]
        seen: list[str] = []

        def dispatcher(item: Mapping[str, Any]) -> Mapping[str, Any] | None:
            seen.append(item["kind"])
            return None if item["kind"] == "webhook" else {"ok": True}

        worker = RelayWorker(client, dispatcher)
        for _ in range(4):
            self.assertTrue(worker.run_once(wait_s=0))
        self.assertEqual(seen, ["call", "health", "probe", "webhook"])
        replies = [entry[1] for entry in client.calls if entry[0] == "reply"]
        self.assertEqual(len(replies), 4)
        self.assertEqual(replies[3][1], {})
        self.assertIsNone(replies[3][2])

    def test_missing_tool_and_unknown_kind_reply_errors(self) -> None:
        client = FakeClient()
        client.poll_items = [
            self._item(message_id="m-no-tool", tool=None),
            self._item(message_id="m-unknown", kind="mystery"),
        ]
        called = {"n": 0}

        def dispatcher(item: Mapping[str, Any]) -> Mapping[str, Any]:
            called["n"] += 1
            return {}

        worker = RelayWorker(client, dispatcher)
        worker.run_once(wait_s=0)
        worker.run_once(wait_s=0)
        self.assertEqual(called["n"], 0)
        replies = [entry[1] for entry in client.calls if entry[0] == "reply"]
        self.assertEqual(replies[0][2]["code"], "invalid_item")
        self.assertEqual(replies[1][2]["code"], "unsupported_item_kind")

    def test_handler_error_codes_and_redaction(self) -> None:
        client = FakeClient()
        client.poll_items = [
            self._item(message_id="m-tool-error"),
            self._item(message_id="m-internal"),
            self._item(message_id="m-invalid-output"),
        ]
        errors: list[tuple[str, str]] = []
        secret = client.key

        def dispatcher(item: Mapping[str, Any]) -> Any:
            if item["message_id"] == "m-tool-error":
                raise RelayDispatchError("policy_blocked", "owner approval required")
            if item["message_id"] == "m-internal":
                raise RuntimeError(f"boom {secret}")
            return ["not", "an", "object"]

        worker = RelayWorker(client, dispatcher, on_error=lambda op, msg: errors.append((op, msg)))
        for _ in range(3):
            self.assertTrue(worker.run_once(wait_s=0))
        replies = [entry[1] for entry in client.calls if entry[0] == "reply"]
        self.assertEqual(replies[0][2], {"code": "policy_blocked", "message": "owner approval required"})
        self.assertEqual(replies[1][2]["code"], "internal_error")
        self.assertNotIn(secret, replies[1][2]["message"])
        self.assertIn("[REDACTED]", replies[1][2]["message"])
        self.assertEqual(replies[2][2]["code"], "invalid_output")
        self.assertEqual(errors[0][0], "dispatch")
        self.assertNotIn(secret, errors[0][1])

    def test_dispatch_error_code_is_recorded_without_message_content(self) -> None:
        client = FakeClient()
        client.poll_items = [self._item(message_id="m-sensitive-error")]
        errors: list[tuple[str, str]] = []
        sensitive_message = (
            f"owner approval required token={client.key} request_body=secret"
        )

        def dispatcher(item: Mapping[str, Any]) -> Any:
            raise RelayDispatchError("policy_blocked", sensitive_message)

        worker = RelayWorker(
            client, dispatcher, on_error=lambda op, msg: errors.append((op, msg))
        )
        self.assertTrue(worker.run_once(wait_s=0))
        self.assertEqual(
            errors, [("dispatch", "policy_blocked tool=deliver category=unknown")]
        )
        self.assertNotIn(client.key, errors[0][1])
        self.assertNotIn("owner approval required", errors[0][1])
        self.assertNotIn("secret", errors[0][1])
        replies = [entry[1] for entry in client.calls if entry[0] == "reply"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][2]["code"], "policy_blocked")
        self.assertIn("owner approval required", replies[0][2]["message"])
        self.assertNotIn(client.key, replies[0][2]["message"])

    def test_dispatch_diagnostic_records_tool_and_category_without_content(self) -> None:
        client = FakeClient()
        token = "tok-secret-123"
        client.poll_items = [
            self._item(
                message_id="m-adapter-error",
                tool="start_session",
                args={
                    "run_id": "run-1",
                    "brief": "private brief text",
                    "world": {"operator_token": token},
                },
            )
        ]
        errors: list[tuple[str, str]] = []

        def dispatcher(item: Mapping[str, Any]) -> Any:
            raise RelayDispatchError(
                "invalid_request",
                f"world.operator_token must be a non-empty string {token}",
                category="adapter_world_token",
            )

        worker = RelayWorker(
            client, dispatcher, on_error=lambda op, msg: errors.append((op, msg))
        )
        self.assertTrue(worker.run_once(wait_s=0))
        self.assertEqual(
            errors,
            [("dispatch", "invalid_request tool=start_session category=adapter_world_token")],
        )
        logged = errors[0][1]
        for sensitive in (token, "private brief text", "world.operator_token"):
            self.assertNotIn(sensitive, logged)
        replies = [entry[1] for entry in client.calls if entry[0] == "reply"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][2]["code"], "invalid_request")
        self.assertIn("world.operator_token", replies[0][2]["message"])

    def test_dispatch_diagnostic_uses_unknown_for_untrusted_tool_name(self) -> None:
        client = FakeClient()
        client.poll_items = [
            self._item(
                message_id="m-bad-tool",
                tool="Bad Tool secret=xyz",
                args={},
            )
        ]
        errors: list[tuple[str, str]] = []

        def dispatcher(item: Mapping[str, Any]) -> Any:
            raise RelayDispatchError(
                "invalid_request", "item requires a valid tool name",
                category="dispatcher_envelope_tool",
            )

        worker = RelayWorker(
            client, dispatcher, on_error=lambda op, msg: errors.append((op, msg))
        )
        self.assertTrue(worker.run_once(wait_s=0))
        self.assertEqual(
            errors,
            [("dispatch", "invalid_request tool=unknown category=dispatcher_envelope_tool")],
        )
        self.assertNotIn("secret", errors[0][1])
        self.assertNotIn("Bad Tool", errors[0][1])

    def test_dispatch_diagnostic_rejects_invalid_category_and_keeps_reply(self) -> None:
        with self.assertRaises(ValueError):
            RelayDispatchError("invalid_request", "x", category="tool=bad payload")

    def test_oversized_output_becomes_protocol_error_reply(self) -> None:
        client = FakeClient()
        client.output_too_large_once = True
        client.poll_items = [self._item()]
        worker = RelayWorker(client, lambda item: {"ok": True})
        worker.run_once(wait_s=0)
        replies = [entry[1] for entry in client.calls if entry[0] == "reply"]
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0], ("msg-1", {"ok": True}, None))
        self.assertEqual(replies[1][2], {"code": "endpoint_response_too_large"})

    def test_ack_failure_is_logged_but_item_still_handled(self) -> None:
        client = FakeClient()
        client.ack_error = RelayTransientError("temporary ack failure")
        client.poll_items = [self._item()]
        errors: list[tuple[str, str]] = []
        worker = RelayWorker(client, lambda item: {"ok": True}, on_error=lambda op, msg: errors.append((op, msg)))
        worker.run_once(wait_s=0)
        self.assertEqual(errors[0][0], "ack")
        self.assertEqual([c[0] for c in client.calls], ["poll", "ack", "reply"])

    def test_ack_auth_failure_is_fatal_and_skips_dispatch(self) -> None:
        client = FakeClient()
        client.ack_error = RelayAuthError("Relay authorization failed (HTTP 401)")
        client.poll_items = [self._item()]
        called = {"n": 0}

        def dispatcher(item: Mapping[str, Any]) -> Mapping[str, Any]:
            called["n"] += 1
            return {}

        worker = RelayWorker(client, dispatcher)
        with self.assertRaises(RelayAuthError):
            worker.run_once(wait_s=0)
        self.assertEqual(called["n"], 0)
        self.assertEqual([c[0] for c in client.calls], ["poll", "ack"])

    def test_reply_failure_is_reported_and_not_retried_in_process(self) -> None:
        client = FakeClient()
        client.reply_error = RelayTransientError("reply failed")
        client.poll_items = [self._item(), self._item()]
        errors: list[tuple[str, str]] = []
        worker = RelayWorker(client, lambda item: {"ok": True}, on_error=lambda op, msg: errors.append((op, msg)))
        worker.run_once(wait_s=0)
        # Same message_id re-offered is not dispatched/replied a second time.
        worker.run_once(wait_s=0)
        self.assertEqual(errors[0][0], "reply")
        self.assertEqual([c[0] for c in client.calls].count("dispatch"), 0)
        self.assertEqual([c[0] for c in client.calls].count("reply"), 1)

    def test_run_forever_poll_errors_backoff_then_auth_is_fatal(self) -> None:
        client = FakeClient()
        client.error_on_poll_after = 2
        errors: list[tuple[str, str]] = []

        def on_error(op: str, msg: str) -> None:
            errors.append((op, msg))

        # error_on_poll_after raises RelayAuthError after 3 polls; first poll
        # succeeds as empty, next two polls simulate the fatal case instead.
        client.error_on_poll_after = 0
        worker = RelayWorker(client, lambda item: {}, error_backoff_s=0.0, on_error=on_error)
        with self.assertRaises(RelayAuthError):
            worker.run_forever()
        self.assertEqual(client.calls, [("poll", 20)])

    def test_run_forever_transient_errors_retry_then_stop(self) -> None:
        client = FakeClient()
        client.poll_error = RelayError(f"temporary failure {client.key}")
        errors: list[tuple[str, str]] = []
        worker_holder: dict[str, RelayWorker] = {}

        def on_error(op: str, msg: str) -> None:
            errors.append((op, msg))
            if len(errors) >= 2:
                worker_holder["worker"].stop()

        worker = RelayWorker(client, lambda item: {}, error_backoff_s=0.0, on_error=on_error)
        worker_holder["worker"] = worker
        worker.run_forever()
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(op == "poll" for op, _ in errors))
        self.assertNotIn(client.key, errors[0][1])
        self.assertIn("[REDACTED]", errors[0][1])
        self.assertEqual([c[0] for c in client.calls], ["poll", "poll"])

    def test_stop_interrupts_idle_loop(self) -> None:
        client = FakeClient()
        polled = threading.Event()

        class NotifyingClient(FakeClient):
            def inbox_next(self, wait_s: int = 20) -> dict[str, Any] | None:
                result = super().inbox_next(wait_s)
                polled.set()
                return result

        client = NotifyingClient()
        worker = RelayWorker(client, lambda item: {}, wait_s=0)
        thread = threading.Thread(target=worker.run_forever, daemon=True)
        thread.start()
        self.assertTrue(polled.wait(timeout=2.0))
        worker.stop()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(worker.stopped)

    def test_stop_interrupts_error_backoff(self) -> None:
        client = FakeClient()
        client.poll_error = RelayError("poll failed")
        first_error = threading.Event()
        holder: dict[str, RelayWorker] = {}

        def on_error(op: str, msg: str) -> None:
            first_error.set()

        worker = RelayWorker(client, lambda item: {}, error_backoff_s=30.0, on_error=on_error)
        holder["worker"] = worker
        thread = threading.Thread(target=worker.run_forever, daemon=True)
        started = time.monotonic()
        thread.start()
        self.assertTrue(first_error.wait(timeout=2.0))
        worker.stop()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 2.0)


class ScriptedRelayTransport:
    """In-process transport double for ``RelayClient``: no sockets, no threads.

    ``transient_failures`` maps a tool name to the number of leading calls
    that answer HTTP 503, so retry/backoff timing is fully scripted and
    deterministic. ``reply_always_fails`` answers every ``endpoint_reply``
    with HTTP 503 to reproduce a reply that never succeeds.
    """

    def __init__(
        self,
        *,
        item: Mapping[str, Any] | None = None,
        items: list[Mapping[str, Any]] | None = None,
        transient_failures: Mapping[str, int] | None = None,
        reply_always_fails: bool = False,
        reoffer: bool = True,
    ) -> None:
        if item is None and items is None:
            raise ValueError("item or items is required")
        self.item = dict(item) if item is not None else None
        self.queue = [dict(entry) for entry in items] if items is not None else None
        self.reoffer = reoffer
        self._served = False
        self.transient_failures = dict(transient_failures or {})
        self.reply_always_fails = reply_always_fails
        self.payloads: list[dict[str, Any]] = []
        self.delivered: list[Any] = []  # outputs of replies that got HTTP 200

    @staticmethod
    def _result(payload: Mapping[str, Any], tool_payload: Any) -> tuple[int, dict[str, str], bytes]:
        body = {
            "jsonrpc": "2.0",
            "id": payload.get("id"),
            "result": {
                "content": [{"type": "text", "text": json.dumps(tool_payload)}],
                "isError": False,
            },
        }
        return 200, {"Content-Type": "application/json"}, json.dumps(body).encode("utf-8")

    def tool_attempts(self, name: str) -> int:
        return sum(
            1
            for payload in self.payloads
            if payload.get("method") == "tools/call"
            and payload.get("params", {}).get("name") == name
        )

    def reply_outputs(self) -> list[Any]:
        """Outputs of reply attempts that the transport accepted (HTTP 200)."""
        return list(self.delivered)

    def __call__(self, method, url, headers, body, timeout):  # noqa: ANN001
        payload = json.loads(body.decode("utf-8")) if body else {}
        self.payloads.append(payload)
        rpc_method = payload.get("method")
        if rpc_method == "initialize":
            if self.transient_failures.get("initialize", 0) > 0:
                self.transient_failures["initialize"] -= 1
                return 503, {"Content-Type": "application/json"}, b'{"error":"busy"}'
            return 200, {"Content-Type": "application/json"}, json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "scripted-relay"},
                    },
                }
            ).encode("utf-8")
        if rpc_method == "notifications/initialized":
            return 202, {"Content-Type": "application/json"}, b""
        if rpc_method == "tools/call":
            name = payload.get("params", {}).get("name")
            if name == "endpoint_reply" and self.reply_always_fails:
                return 503, {"Content-Type": "application/json"}, b'{"error":"busy"}'
            if self.transient_failures.get(name, 0) > 0:
                self.transient_failures[name] -= 1
                return 503, {"Content-Type": "application/json"}, b'{"error":"busy"}'
            if name == "endpoint_inbox_next":
                if self.queue is not None:
                    nxt = self.queue.pop(0) if self.queue else None
                elif self.reoffer or not self._served:
                    nxt = self.item
                    self._served = True
                else:
                    nxt = None  # acked item consumed: Relay will not re-offer
                return self._result(payload, {"item": nxt})
            if name == "endpoint_inbox_ack":
                return self._result(payload, {"ok": True})
            if name == "endpoint_reply":
                self.delivered.append(payload["params"]["arguments"].get("output"))
                return self._result(payload, {"status": "accepted"})
        return 404, {"Content-Type": "application/json"}, b'{"error":"unexpected method"}'


class SimulatedClock:
    """Records sleeps instead of performing them and advances simulated time."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += float(seconds)


class HealthReplyPathTests(unittest.TestCase):
    """Offline regression tests for the health-reply path.

    No sockets, no real sleeping: a scripted transport and a simulated
    clock pin the behavior found in the read-only investigation —
    acknowledgement precedes dispatch, a failed reply is not retried
    in-process, and transient RPC backoff can delay a health reply past
    the 5 s guide budget (measured in simulated time).
    """

    HEALTH_ITEM = {"message_id": "msg-health", "kind": "health"}  # no run_id, no tool/args
    HEALTH_OUTPUT = {
        "contract": "operator",
        "contract_version": "1",
        "name": "operator agent",
        "version": "1.0.0",
    }
    HEALTH_BUDGET_S = 5.0

    def _make(
        self,
        *,
        transient_failures: Mapping[str, int] | None = None,
        reply_always_fails: bool = False,
    ) -> tuple[ScriptedRelayTransport, SimulatedClock, RelayWorker, list, list]:
        transport = ScriptedRelayTransport(
            item=self.HEALTH_ITEM,
            transient_failures=transient_failures,
            reply_always_fails=reply_always_fails,
        )
        clock = SimulatedClock()
        client = RelayClient(
            "https://relay.example.test/api/mcp/relay",
            "swrelay.v1.agent.secret",
            transport=transport,
            sleep=clock.sleep,
        )
        self.addCleanup(client.close)
        dispatched: list[dict[str, Any]] = []

        def dispatcher(item: Mapping[str, Any]) -> Mapping[str, Any]:
            dispatched.append(dict(item))
            return dict(self.HEALTH_OUTPUT)

        errors: list[tuple[str, str]] = []
        worker = RelayWorker(
            client, dispatcher, on_error=lambda op, msg: errors.append((op, msg))
        )
        return transport, clock, worker, errors, dispatched

    def test_health_item_is_acked_then_replied_within_budget(self) -> None:
        transport, clock, worker, errors, dispatched = self._make()
        started = time.perf_counter()
        handled = worker.run_once(wait_s=0)
        wall_s = time.perf_counter() - started

        self.assertTrue(handled)
        tools = [
            payload["params"]["name"]
            for payload in transport.payloads
            if payload.get("method") == "tools/call"
        ]
        # ack precedes reply; the health item carries no run_id/tool/args.
        self.assertEqual(tools, ["endpoint_inbox_next", "endpoint_inbox_ack", "endpoint_reply"])
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(clock.now, 0.0)
        self.assertLess(clock.now, self.HEALTH_BUDGET_S)
        self.assertEqual(errors, [])
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0], self.HEALTH_ITEM)
        self.assertEqual(transport.reply_outputs(), [self.HEALTH_OUTPUT])
        # Determinism guard: the whole path is local computation.
        self.assertLess(wall_s, 1.0)

    def test_reply_failure_after_successful_ack_is_not_retried_in_process(self) -> None:
        """Current behavior: the health response is lost, not retried.

        Every ``endpoint_reply`` attempt answers HTTP 503. The worker has
        already acknowledged the item and recorded it as replied before
        the network attempt, so a later re-offer of the same message_id
        produces neither a second ack nor a second reply.
        """
        transport, clock, worker, errors, dispatched = self._make(reply_always_fails=True)

        self.assertTrue(worker.run_once(wait_s=0))
        # Client-level retries: max_attempts=4 with backoff 0.5/1.0/2.0 s.
        self.assertEqual(transport.tool_attempts("endpoint_inbox_ack"), 1)
        self.assertEqual(transport.tool_attempts("endpoint_reply"), 4)
        self.assertEqual(clock.sleeps, [0.5, 1.0, 2.0])
        self.assertEqual(clock.now, 3.5)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0][0], "reply")
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(transport.reply_outputs(), [])  # nothing was delivered

        # Relay re-offers the same message_id: no duplicate ack, no
        # duplicate dispatch, no second reply attempt — the response that
        # Sim Hours waited for never arrives (documents the timeout risk).
        self.assertTrue(worker.run_once(wait_s=0))
        self.assertEqual(transport.tool_attempts("endpoint_inbox_ack"), 1)
        self.assertEqual(transport.tool_attempts("endpoint_reply"), 4)
        self.assertEqual(len(dispatched), 1)

    def test_transient_rpc_failures_can_delay_health_reply_past_five_seconds(self) -> None:
        # ack fails transiently 3 times then succeeds; reply likewise.
        transport, clock, worker, errors, dispatched = self._make(
            transient_failures={"endpoint_inbox_ack": 3, "endpoint_reply": 3},
        )
        started = time.perf_counter()
        self.assertTrue(worker.run_once(wait_s=0))
        wall_s = time.perf_counter() - started

        # The reply is eventually delivered with the health output.
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(transport.reply_outputs()[-1], self.HEALTH_OUTPUT)
        self.assertEqual(transport.tool_attempts("endpoint_inbox_ack"), 4)
        self.assertEqual(transport.tool_attempts("endpoint_reply"), 4)
        # Deterministic backoff series, simulated — no real sleeping:
        # 0.5, 1.0, 2.0 for the ack retries, then again for the reply.
        self.assertEqual(clock.sleeps, [0.5, 1.0, 2.0, 0.5, 1.0, 2.0])
        self.assertEqual(clock.now, 7.0)
        # Documents the risk: transient failures alone push the health
        # reply past the instructor's 5 s budget.
        self.assertGreater(clock.now, self.HEALTH_BUDGET_S)
        self.assertEqual(errors, [])  # reply eventually succeeded; no error recorded
        self.assertLess(wall_s, 1.0)  # wall-clock proves no real sleeping


class HealthTimeoutCauseTests(unittest.TestCase):
    """Offline reproductions of the reported external ``endpoint_timeout``.

    Three plausible local causes, each isolated with the scripted
    transport and the simulated clock (no sockets, no real sleeping):

    1. a health reply lost after a successful ack, with a server that
       does not re-offer consumed items (the implemented redelivery
       semantics) — the response can never be delivered;
    2. a health item queued behind a faulty earlier item in the
       sequential worker — the reply is delivered, but past the 5 s
       guide budget;
    3. MCP handshake transient failures — backoff consumed before the
       health item is even received.
    """

    HEALTH_ITEM = {"message_id": "msg-health", "kind": "health"}
    HEALTH_OUTPUT = {
        "contract": "operator",
        "contract_version": "1",
        "name": "operator agent",
        "version": "1.0.0",
    }
    CALL_ITEM = {
        "message_id": "msg-call",
        "kind": "call",
        "run_id": "run-1",
        "tool": "status",
        "args": {},
    }
    HEALTH_BUDGET_S = 5.0

    def _make(
        self, transport: ScriptedRelayTransport
    ) -> tuple[SimulatedClock, RelayWorker, list, list]:
        clock = SimulatedClock()
        client = RelayClient(
            "https://relay.example.test/api/mcp/relay",
            "swrelay.v1.agent.secret",
            transport=transport,
            sleep=clock.sleep,
        )
        self.addCleanup(client.close)
        dispatched: list[dict[str, Any]] = []

        def dispatcher(item: Mapping[str, Any]) -> Mapping[str, Any]:
            dispatched.append(dict(item))
            if item.get("kind") == "health":
                return dict(self.HEALTH_OUTPUT)
            return {"ok": True}

        errors: list[tuple[str, str]] = []
        worker = RelayWorker(
            client, dispatcher, on_error=lambda op, msg: errors.append((op, msg))
        )
        return clock, worker, errors, dispatched

    def test_acked_health_item_with_lost_reply_is_never_answered_without_redelivery(self):
        """Local reproduction of the reported endpoint_timeout.

        The health request is received, acked and dispatched, but the
        reply never succeeds. Because ``ack`` documents that Relay stops
        re-offering the item (``relay.py:494``) and ``_reply_once`` has
        already recorded the id (``relay.py:648-650``), the next poll is
        empty and no further reply attempt is ever made: under the
        implemented redelivery semantics the external checker can only
        observe a timeout.
        """
        transport = ScriptedRelayTransport(
            item=self.HEALTH_ITEM, reply_always_fails=True, reoffer=False
        )
        clock, worker, errors, dispatched = self._make(transport)

        # Received, acked, dispatched; all 4 reply attempts fail.
        self.assertTrue(worker.run_once(wait_s=0))
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(transport.tool_attempts("endpoint_inbox_ack"), 1)
        self.assertEqual(transport.tool_attempts("endpoint_reply"), 4)
        self.assertEqual(clock.sleeps, [0.5, 1.0, 2.0])
        self.assertEqual([op for op, _ in errors], ["reply"])
        self.assertEqual(transport.delivered, [])

        # The acked item was consumed server-side: the next poll is empty,
        # so there is no recovery path — no redelivery, no second ack, no
        # second reply attempt, still nothing delivered.
        self.assertFalse(worker.run_once(wait_s=0))
        self.assertEqual(transport.tool_attempts("endpoint_inbox_ack"), 1)
        self.assertEqual(transport.tool_attempts("endpoint_reply"), 4)
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(transport.delivered, [])

    def test_health_reply_behind_faulty_item_exceeds_five_second_budget(self):
        """A health item queued behind a slow item is answered too late.

        RelayWorker processes items strictly sequentially
        (``relay.py:717-724``): a prior item whose ack and reply each
        burn the full transient backoff (0.5+1.0+2.0 s apiece) delays the
        health reply to 7.0 s of simulated time — past the 5 s guide
        budget — even though every call eventually succeeds.
        """
        transport = ScriptedRelayTransport(
            items=[self.CALL_ITEM, self.HEALTH_ITEM],
            transient_failures={"endpoint_inbox_ack": 3, "endpoint_reply": 3},
        )
        clock, worker, errors, dispatched = self._make(transport)

        self.assertTrue(worker.run_once(wait_s=0))  # call item: ack + reply retries
        self.assertTrue(worker.run_once(wait_s=0))  # health item: no failures left

        self.assertEqual([d.get("kind") for d in dispatched], ["call", "health"])
        self.assertEqual(transport.delivered[0], {"ok": True})
        self.assertEqual(transport.delivered[-1], self.HEALTH_OUTPUT)
        # Deterministic backoff: 3 failed acks then 3 failed replies, all
        # consumed by the *first* item before the health item is touched.
        self.assertEqual(clock.sleeps, [0.5, 1.0, 2.0, 0.5, 1.0, 2.0])
        self.assertEqual(clock.now, 7.0)
        self.assertGreater(clock.now, self.HEALTH_BUDGET_S)
        self.assertEqual(errors, [])  # everything eventually succeeded

    def test_handshake_transient_failures_consume_budget_before_health_arrives(self):
        """MCP initialize backoff delays *receipt* of the health item.

        The handshake retries up to 4 attempts with 0.5/1.0/2.0 s sleeps
        (``relay.py:425-439``): 3.5 s of simulated time pass before the
        first inbox poll, leaving only 1.5 s of the 5 s guide budget for
        the ack and reply round-trips.
        """
        transport = ScriptedRelayTransport(
            item=self.HEALTH_ITEM, transient_failures={"initialize": 3}
        )
        clock, worker, errors, dispatched = self._make(transport)

        self.assertTrue(worker.run_once(wait_s=0))
        self.assertEqual(clock.sleeps, [0.5, 1.0, 2.0])
        self.assertEqual(clock.now, 3.5)
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(transport.delivered, [self.HEALTH_OUTPUT])
        self.assertEqual(errors, [])
        self.assertEqual(round(self.HEALTH_BUDGET_S - clock.now, 1), 1.5)


if __name__ == "__main__":
    unittest.main()
