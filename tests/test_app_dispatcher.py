"""Focused tests for the operator dispatcher and application startup.

All external boundaries are fakes or the repo registries; nothing contacts
Sim Hours or Relay.
"""

from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from operator_agent.app import (
    AppConfig,
    AppConfigError,
    OperatorApplication,
    StartupError,
    WorkerDiagnostics,
    build_application,
    run_cli,
)
from operator_agent.dispatcher import InboundEventStore, OperatorDispatcher
from operator_agent.operator_contract import OPERATOR_CONTRACT_TOOLS
from operator_agent.relay import RelayAuthError, RelayDispatchError, RelayError
from operator_agent.runtime import RuntimeRunner
from operator_agent.runtime.providers import FakeModelProvider
from operator_agent.sales_week.fakes import FakeFactoryChannel, FakeMailTransport

RELAY_URL = "https://relay.example.test/api/mcp/relay"
RELAY_KEY = "swrelay.v1.test.secret"
SECRET = "sk-testsecretvalue123"
OPERATOR_ENV = {
    "SIMHOURS_RELAY_URL": RELAY_URL,
    "SIMHOURS_RELAY_KEY": RELAY_KEY,
}


def base_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(OPERATOR_ENV)
    if extra:
        env.update(dict(extra))
    return env


class FakeRelayClient:
    """Minimal injected relay client."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class RecordingAdapter:
    """Schema-verified operator contract adapter double."""

    verified_tools: frozenset[str] = frozenset(OPERATOR_CONTRACT_TOOLS)
    verified_health_tools: frozenset[str] = frozenset(OPERATOR_CONTRACT_TOOLS)

    def __init__(self, fail_with: str | None = None, result: Any = None) -> None:
        self.fail_with = fail_with
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def invoke(
        self,
        *,
        kind: str,
        tool: str,
        args: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        self.calls.append(
            {"kind": kind, "tool": tool, "args": dict(args), "item": dict(item)}
        )
        if self.fail_with is not None:
            raise RuntimeError(f"adapter failure {self.fail_with}")
        return self.result if self.result is not None else {"ok": True}


class RestrictedAdapter:
    """Adapter that only verifies a subset of the operator contract tools."""

    verified_tools: frozenset[str] = frozenset({"describe"})
    verified_health_tools: frozenset[str] = frozenset()

    def invoke(
        self,
        *,
        kind: str,
        tool: str,
        args: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        return {"ok": True}


def item(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "message_id": "msg-1",
        "run_id": "run-1",
        "kind": "call",
        "tool": "describe",
        "args": {},
    }
    base.update(overrides)
    return base


class AppConfigTests(unittest.TestCase):
    def test_missing_state_dir_raises(self) -> None:
        with self.assertRaises(AppConfigError):
            AppConfig.from_env({})

    def test_missing_relay_env_raises(self) -> None:
        with self.assertRaises(AppConfigError):
            AppConfig.from_env({}, state_dir=tempfile.mkdtemp())

    def test_non_loopback_http_relay_url_is_rejected(self) -> None:
        env = base_env({"SIMHOURS_RELAY_URL": "http://relay.example.test/api/mcp/relay"})
        with self.assertRaises(AppConfigError):
            AppConfig.from_env(env, state_dir=tempfile.mkdtemp())

    def test_invalid_wait_s_raises(self) -> None:
        with self.assertRaises(AppConfigError):
            AppConfig.from_env(base_env({"OPERATOR_WAIT_S": "abc"}), state_dir=".")

    def test_wait_s_bounds_are_enforced(self) -> None:
        with self.assertRaises(AppConfigError):
            AppConfig.from_env(base_env({"OPERATOR_WAIT_S": "26"}), state_dir=".")
        with self.assertRaises(AppConfigError):
            AppConfig.from_env(base_env({"OPERATOR_WAIT_S": "-1"}), state_dir=".")
        with self.assertRaises(AppConfigError):
            AppConfig.from_env(base_env({"OPERATOR_WAIT_S": "25.5"}), state_dir=".")

    def test_bool_parsing(self) -> None:
        cfg = AppConfig.from_env(
            base_env({"OPERATOR_RECOVER_ON_START": "yes"}), state_dir="."
        )
        self.assertTrue(cfg.recover_on_start)
        cfg = AppConfig.from_env(
            base_env({"OPERATOR_RECOVER_ON_START": "off"}), state_dir="."
        )
        self.assertFalse(cfg.recover_on_start)
        with self.assertRaises(AppConfigError):
            AppConfig.from_env(
                base_env({"OPERATOR_RECOVER_ON_START": "maybe"}), state_dir="."
            )

    def test_relay_key_never_in_config_repr(self) -> None:
        cfg = AppConfig.from_env(base_env(), state_dir=".")
        text = repr(cfg)
        self.assertNotIn(RELAY_KEY, text)
        self.assertNotIn(SECRET, text)

    def test_env_based_config(self) -> None:
        import tempfile

        tmp = tempfile.mkdtemp()
        env = base_env(
            {
                "OPERATOR_STATE_DIR": tmp,
                "OPERATOR_WAIT_S": "5",
                "OPERATOR_WORKER_ID": "worker-1",
                "OPERATOR_OWNER_ID": "owner-avery",
            }
        )
        cfg = AppConfig.from_env(env)
        self.assertEqual(cfg.state_dir, Path(tmp))
        self.assertEqual(cfg.wait_s, 5)
        self.assertEqual(cfg.worker_id, "worker-1")
        self.assertEqual(cfg.owner_id, "owner-avery")


class StartupBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="trp2-app-")
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name)
        self.env = base_env()

    def make_config(self, **overrides: Any) -> AppConfig:
        kwargs: dict[str, Any] = dict(overrides)
        state_dir = kwargs.pop("state_dir", None) or self.state_dir
        return AppConfig.from_env(self.env, state_dir=state_dir, **kwargs)

    def test_build_application_wires_runtime_boundaries(self) -> None:
        config = self.make_config()
        app = build_application(
            config,
            mail_transport=FakeMailTransport(),
            factory_channel=FakeFactoryChannel(),
            model_provider=FakeModelProvider(),
        )
        self.addCleanup(app.close)
        self.assertIsInstance(app, OperatorApplication)
        self.assertIs(app.dispatcher.event_store, app.event_store)
        self.assertIs(app.dispatcher.runtime_runner, app.runtime_runner)
        self.assertIs(app.dispatcher.control_plane, app.control_plane)
        self.assertIsNone(app.dispatcher.contract_adapter)
        self.assertIsInstance(app.worker.dispatcher, OperatorDispatcher)
        self.assertIs(app.worker.dispatcher, app.dispatcher)
        self.assertEqual(app.owner_id, "owner-avery")

    def test_state_dir_created_on_build(self) -> None:
        config = self.make_config()
        build_application(config)
        self.assertTrue(self.state_dir.exists())

    def test_build_application_invalid_owner_raises(self) -> None:
        config = self.make_config(owner_id="missing-owner")
        with self.assertRaises(StartupError):
            build_application(config)

    def test_build_application_injected_boundaries_are_used(self) -> None:
        config = self.make_config()
        mail = FakeMailTransport()
        factory = FakeFactoryChannel()
        app = build_application(
            config, mail_transport=mail, factory_channel=factory, model_provider=FakeModelProvider()
        )
        self.addCleanup(app.close)
        self.assertIs(app.transport, mail)
        self.assertIs(app.factory, factory)

    def test_build_application_default_recovery_runs(self) -> None:
        config = self.make_config()
        app = build_application(config)
        self.addCleanup(app.close)
        self.assertIsInstance(app.recovery, dict)

    def test_build_application_recover_on_start_false(self) -> None:
        config = AppConfig.from_env(
            base_env({"OPERATOR_RECOVER_ON_START": "off"}), state_dir=self.state_dir
        )
        app = build_application(config)
        self.addCleanup(app.close)
        self.assertIsNone(app.recovery)


class DispatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="trp2-dispatch-")
        self.addCleanup(self.tmp.cleanup)
        config = AppConfig.from_env(
            base_env(), state_dir=self.tmp.name
        )
        self.app = build_application(config)
        self.addCleanup(self.app.close)
        self.dispatcher = self.app.dispatcher
        self.event_store = self.app.event_store

    def check(self, item: Mapping[str, Any], code: str) -> RelayDispatchError:
        with self.assertRaises(RelayDispatchError) as ctx:
            self.dispatcher.handle_item(dict(item))
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception

    def test_call_item_fails_closed_without_contract_adapter(self) -> None:
        err = self.check(item(), "contract_schema_unavailable")
        self.assertNotIn("describe", str(err))

    def test_unsupported_tool_fails_closed(self) -> None:
        self.check(
            item(tool="send_mail", args={}), "unsupported_tool"
        )

    def test_health_item_fails_closed_without_adapter(self) -> None:
        err = self.check(
            item(kind="health", tool="describe", args={}), "health_schema_unavailable"
        )
        self.assertNotIn("describe", str(err))

    def test_probe_item_fails_closed(self) -> None:
        probe = item(
            kind="probe",
            request={"probe": "http", "transport": "http", "method": "GET", "path": "/x"},
        )
        err = self.check(probe, "probe_unavailable")
        self.assertNotIn("path", str(err))

    def test_probe_item_without_request_is_invalid_request(self) -> None:
        self.check(item(kind="probe"), "invalid_request")

    def test_missing_message_id_is_invalid_item(self) -> None:
        bad = item()
        bad.pop("message_id")
        self.check(bad, "invalid_item")

    def test_call_without_top_level_run_id_reaches_contract_routing(self) -> None:
        bad = item()
        bad.pop("run_id")
        err = self.check(bad, "contract_schema_unavailable")
        self.assertEqual(err.category, "dispatcher_schema_unavailable")

    def test_webhook_and_probe_still_require_top_level_run_id(self) -> None:
        hook = {
            "message_id": "msg-hook-no-run",
            "kind": "webhook",
            "type": "status",
            "webhook_id": "wh-no-run",
            "body": {},
        }
        err = self.check(hook, "invalid_request")
        self.assertEqual(err.category, "dispatcher_envelope_run_id")
        probe = item(kind="probe")
        probe.pop("run_id")
        err = self.check(probe, "invalid_request")
        self.assertEqual(err.category, "dispatcher_envelope_run_id")

    def test_missing_args_is_invalid_request(self) -> None:
        bad = item()
        bad.pop("args")
        err = self.check(bad, "invalid_request")
        self.assertEqual(err.category, "dispatcher_envelope_args_type")

    def test_args_not_mapping_is_invalid_request(self) -> None:
        self.check(item(args=["x"]), "invalid_request")

    def test_unknown_kind_is_unsupported_item_kind(self) -> None:
        self.check(item(kind="mystery"), "unsupported_item_kind")

    def test_webhook_is_recorded_and_deduped(self) -> None:
        hook = {
            "message_id": "msg-hook-1",
            "run_id": "run-1",
            "kind": "webhook",
            "type": "status",
            "webhook_id": "wh-1",
            "body": {"state": "live"},
        }
        self.assertEqual(self.dispatcher.handle_item(dict(hook)), {})
        self.assertEqual(self.event_store.count(), 1)
        event = self.event_store.get_event("msg-hook-1")
        self.assertEqual(event["body"], {"state": "live"})
        # Identical redelivery is a duplicate.
        self.assertEqual(self.dispatcher.handle_item(dict(hook)), {})
        self.assertEqual(self.event_store.count(), 1)
        # Same message_id with a different body is a conflict.
        bad = dict(hook)
        bad["body"] = {"state": "failed"}
        self.check(bad, "event_conflict")

    def test_webhook_without_body_is_invalid_request(self) -> None:
        hook = {
            "message_id": "msg-hook-2",
            "run_id": "run-1",
            "kind": "webhook",
            "type": "status",
            "webhook_id": "wh-2",
        }
        self.check(hook, "invalid_request")

    def test_webhook_with_unserializable_body_is_invalid_request(self) -> None:
        hook = {
            "message_id": "msg-hook-3",
            "run_id": "run-1",
            "kind": "webhook",
            "type": "status",
            "webhook_id": "wh-3",
            "body": {1, 2},
        }
        self.check(hook, "invalid_request")

    def test_dispatcher_closed_after_app_close(self) -> None:
        self.app.close()
        self.assertTrue(self.dispatcher.closed)
        self.assertTrue(self.event_store.closed)
        self.assertTrue(self.app.worker.stopped)
        err = self.check(item(), "dispatcher_closed")


class VerifiedAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="trp2-adapter-")
        self.addCleanup(self.tmp.cleanup)
        self.adapter: RecordingAdapter | None = None

    def build(self, adapter: Any) -> OperatorDispatcher:
        config = AppConfig.from_env(base_env(), state_dir=self.tmp.name)
        app = build_application(config, contract_adapter=adapter)
        self.addCleanup(app.close)
        return app.dispatcher

    def check(self, item: Mapping[str, Any], code: str) -> RelayDispatchError:
        with self.assertRaises(RelayDispatchError) as ctx:
            self.dispatcher.handle_item(dict(item))
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception

    def test_verified_call_is_invoked_with_item_and_args(self) -> None:
        adapter = RecordingAdapter()
        dispatcher = self.build(adapter)
        result = dispatcher.handle_item(
            item(message_id="m1", tool="describe", args={"x": 1})
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(adapter.calls), 1)
        call = adapter.calls[0]
        self.assertEqual(call["kind"], "call")
        self.assertEqual(call["tool"], "describe")
        self.assertEqual(call["args"], {"x": 1})
        self.assertEqual(call["item"]["message_id"], "m1")

    def test_operator_calls_without_top_level_run_id_reach_adapter(self) -> None:
        adapter = RecordingAdapter()
        dispatcher = self.build(adapter)
        cases = [
            ("start_session", {"run_id": "run-in-args"}),
            ("deliver", {"event_id": "ev-1"}),
            ("status", {}),
            ("stop", {"stop_id": "stop-1"}),
        ]
        for index, (tool, args) in enumerate(cases):
            payload = item(message_id=f"m-norun-{index}", tool=tool, args=args)
            payload.pop("run_id")
            result = dispatcher.handle_item(payload)
            self.assertEqual(result, {"ok": True})
        self.assertEqual(
            [(call["tool"], call["args"]) for call in adapter.calls],
            [("start_session", {"run_id": "run-in-args"}),
             ("deliver", {"event_id": "ev-1"}),
             ("status", {}),
             ("stop", {"stop_id": "stop-1"})],
        )

    def test_verified_health_tool_is_invoked(self) -> None:
        adapter = RecordingAdapter()
        dispatcher = self.build(adapter)
        result = dispatcher.handle_item(item(kind="health", tool="describe", args={}))
        self.assertEqual(result, {"ok": True})
        self.assertEqual(adapter.calls[0]["kind"], "health")

    def test_tool_outside_verified_set_fails_closed(self) -> None:
        dispatcher = self.build(RestrictedAdapter())
        self.dispatcher = dispatcher
        self.check(
            item(message_id="m2", tool="deliver", args={}), "contract_schema_unavailable"
        )

    def test_adapter_returning_non_mapping_fails_closed(self) -> None:
        dispatcher = self.build(RecordingAdapter(result=object()))
        self.dispatcher = dispatcher
        self.check(item(), "invalid_output")

    def test_adapter_returning_unserializable_value_fails_closed(self) -> None:
        dispatcher = self.build(RecordingAdapter(result={"x": {1, 2}}))
        self.dispatcher = dispatcher
        self.check(item(), "invalid_output")

    def test_adapter_exception_is_redacted(self) -> None:
        dispatcher = self.build(RecordingAdapter(fail_with=SECRET))
        self.dispatcher = dispatcher
        err = self.check(item(), "adapter_error")
        self.assertNotIn(SECRET, str(err))
        self.assertNotIn(SECRET, err.message)

    def test_unavailable_operator_contract_adapter_defaults_to_fail_closed(self) -> None:
        dispatcher = self.build(None)
        self.dispatcher = dispatcher
        self.check(item(), "contract_schema_unavailable")


class OperatorContractModuleTests(unittest.TestCase):
    def test_contract_constants(self) -> None:
        self.assertEqual(OPERATOR_CONTRACT_TOOLS, frozenset(
            {"describe", "start_session", "deliver", "status", "stop"}
        ))


class CliTests(unittest.TestCase):
    def test_missing_config_returns_2(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        code = run_cli([], environ={}, stdout=out, stderr=err)
        self.assertEqual(code, 2)
        self.assertIn("configuration error", err.getvalue())

    def test_invalid_wait_via_cli_returns_2(self) -> None:
        env = base_env({"OPERATOR_WAIT_S": "abc"})
        out = io.StringIO()
        err = io.StringIO()
        code = run_cli([], environ=env, stdout=out, stderr=err)
        self.assertEqual(code, 2)
        self.assertIn("configuration error", err.getvalue())

    def test_cli_starts_fake_application_and_closes_it(self) -> None:
        class FakeApp:
            def run_forever(self) -> None:
                return None

            def close(self) -> None:
                return None

        tmp = tempfile.mkdtemp(prefix="trp2-cli-")
        env = base_env()
        code = run_cli(
            ["--state-dir", tmp],
            environ=env,
            application_factory=lambda config: FakeApp(),
        )
        self.assertEqual(code, 0)


class DurableWebhookTests(unittest.TestCase):
    """Webhook dedupe must survive closing and reopening the store."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="trp2-durable-")
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name)
        self.config = AppConfig.from_env(base_env(), state_dir=self.state_dir)

    @staticmethod
    def webhook(message_id: str = "msg-hook-1", body: Any = None) -> dict[str, Any]:
        return {
            "message_id": message_id,
            "run_id": "run-1",
            "kind": "webhook",
            "type": "status",
            "webhook_id": "wh-1",
            "body": {"state": "live"} if body is None else body,
        }

    def test_webhook_dedup_survives_restart_and_conflict_fails_safe(self) -> None:
        hook = self.webhook()
        app1 = build_application(self.config)
        self.addCleanup(app1.close)
        self.assertEqual(app1.dispatcher.handle_item(dict(hook)), {})
        app1.close()

        # A second store on the same state directory sees the event.
        app2 = build_application(self.config)
        self.addCleanup(app2.close)
        self.assertEqual(app2.dispatcher.handle_item(dict(hook)), {})
        self.assertEqual(app2.event_store.count(), 1)
        event = app2.event_store.get_event("msg-hook-1")
        self.assertEqual(event["body"], {"state": "live"})
        # Same message_id with a different payload is a conflict.
        bad = self.webhook(body={"state": "failed"})
        with self.assertRaises(RelayDispatchError) as ctx:
            app2.dispatcher.handle_item(dict(bad))
        self.assertEqual(ctx.exception.code, "event_conflict")

    def test_webhook_id_dedup_across_instances(self) -> None:
        hook = self.webhook()
        app1 = build_application(self.config)
        self.addCleanup(app1.close)
        self.assertEqual(app1.dispatcher.handle_item(dict(hook)), {})
        app1.close()

        # Same webhook_id under a different message_id is still a duplicate.
        second = self.webhook(message_id="msg-hook-9")
        app2 = build_application(self.config)
        self.addCleanup(app2.close)
        self.assertEqual(app2.dispatcher.handle_item(dict(second)), {})
        self.assertEqual(app2.event_store.count(), 1)


class PartialStartupCleanupTests(unittest.TestCase):
    """Failures during wiring must close exactly the owned resources."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="trp2-partial-")
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name)
        self.config = AppConfig.from_env(base_env(), state_dir=self.state_dir)

    def test_failure_during_relay_worker_construction_closes_owned_resources(self) -> None:
        fake_client = FakeRelayClient()
        closed: list[InboundEventStore] = []
        original_close = InboundEventStore.close

        def tracking_close(self: InboundEventStore) -> None:
            closed.append(self)
            return original_close(self)

        class BrokenWorker:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise RuntimeError("worker boom")

        with mock.patch.object(InboundEventStore, "close", tracking_close):
            with mock.patch("operator_agent.app.RelayWorker", BrokenWorker):
                with self.assertRaises(RuntimeError):
                    build_application(self.config, relay_client=fake_client)
        # The injected relay client was closed by the failure cleanup.
        self.assertTrue(fake_client.closed)
        # The dispatcher (and therefore the event store) was closed once.
        self.assertEqual(len(closed), 1)
        for store in closed:
            self.assertTrue(store.closed)

    def test_failure_before_dispatcher_construction_creates_no_event_store(self) -> None:
        # mail_transport without a send() fails ControlPlane construction,
        # which happens before the inbound event store exists.
        with self.assertRaises(TypeError):
            build_application(self.config, mail_transport=object())
        self.assertFalse((self.state_dir / "inbound_events.sqlite3").exists())


class SignalHandlerLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="trp2-signals-")
        self.addCleanup(self.tmp.cleanup)
        self.config = AppConfig.from_env(base_env(), state_dir=self.tmp.name)
        self.app = build_application(self.config)
        self.addCleanup(self.app.close)

    def test_install_and_restore_signal_handlers(self) -> None:
        originals: dict[int, Any] = {}
        for name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            originals[sig] = signal.getsignal(sig)
        try:
            self.app.install_signal_handlers()
            for sig in originals:
                self.assertNotEqual(signal.getsignal(sig), originals[sig])
            self.app.close()
            for sig, previous in originals.items():
                self.assertEqual(signal.getsignal(sig), previous)
        finally:
            for sig, previous in originals.items():
                try:
                    signal.signal(sig, previous)
                except (ValueError, OSError):
                    pass


class CredentialRedactionCliTests(unittest.TestCase):
    def test_run_cli_redacts_relay_key_in_relay_error_output(self) -> None:
        tmp = tempfile.mkdtemp(prefix="trp2-redact-")
        secret = RELAY_KEY

        class FailingApp:
            def run_forever(self) -> None:
                raise RelayError(f"relay failed for key {secret}")

            def close(self) -> None:
                return None

        out = io.StringIO()
        err = io.StringIO()
        code = run_cli(
            ["--state-dir", tmp],
            environ=base_env(),
            application_factory=lambda config: FailingApp(),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 1)
        self.assertNotIn(secret, err.getvalue())
        self.assertIn("[REDACTED]", err.getvalue())
        self.assertIn("relay failure", err.getvalue())


class UnexpectedErrorCliTests(unittest.TestCase):
    def test_run_cli_reports_safe_category_without_exception_text(self) -> None:
        tmp = tempfile.mkdtemp(prefix="trp2-unexpected-")

        class ExplodingApp:
            def run_forever(self) -> None:
                raise KeyError("some secret value")

            def close(self) -> None:
                return None

        out = io.StringIO()
        err = io.StringIO()
        code = run_cli(
            ["--state-dir", tmp],
            environ=base_env(),
            application_factory=lambda config: ExplodingApp(),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 1)
        text = err.getvalue()
        self.assertIn("missing required value: KeyError", text)
        self.assertNotIn("some secret value", text)


class RecoveryWiringTests(unittest.TestCase):
    def test_recovery_uses_configured_worker_id(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="trp2-recovery-")
        self.addCleanup(tmp.cleanup)
        config = AppConfig.from_env(base_env(), state_dir=Path(tmp.name))
        with mock.patch.object(RuntimeRunner, "recover", return_value={}) as rec:
            app = build_application(config)
            self.addCleanup(app.close)
        self.assertTrue(rec.called)
        self.assertIn("worker_id", rec.call_args.kwargs)
        self.assertEqual(rec.call_args.kwargs["worker_id"], "operator-worker")


class CliModuleEntryTests(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        for name in (
            "OPERATOR_STATE_DIR",
            "SIMHOURS_RELAY_URL",
            "SIMHOURS_RELAY_KEY",
        ):
            env.pop(name, None)
        return env

    def test_python_dash_m_operator_agent_without_config_fails_fast(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "operator_agent"],
            env=self._env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("configuration error", result.stderr)

    def test_python_dash_m_operator_agent_help(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "operator_agent", "--help"],
            env=self._env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--state-dir", result.stdout)


class WorkerDiagnosticsTests(unittest.TestCase):
    """Startup banner, transient-error surfacing and clean shutdown.

    Everything here runs against fake relay clients and captured streams:
    no sockets, no real sleeping, no Relay or Sim Hours contact.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="trp2-diag-")
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name)

    def make_config(self, **overrides: Any) -> AppConfig:
        env = base_env(
            {"OPERATOR_ERROR_BACKOFF_S": "0", "OPERATOR_IDLE_DELAY_S": "0"}
        )
        return AppConfig.from_env(env, state_dir=self.state_dir, **overrides)

    def test_run_cli_prints_startup_banner_and_keeps_auth_exit_code(self) -> None:
        """The real builder path emits one banner and still exits 3."""

        class AuthFailingClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.key = str(args[1]) if len(args) > 1 else ""

            def redact(self, text: Any) -> str:
                if not self.key:
                    return str(text)
                return str(text).replace(self.key, "[REDACTED]")

            def inbox_next(self, wait_s: int = 20) -> Any:
                raise RelayAuthError("relay authentication failed")

            def close(self) -> None:
                return None

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("operator_agent.app.RelayClient", AuthFailingClient):
            code = run_cli(
                ["--state-dir", str(self.state_dir)],
                environ=base_env(),
                stdout=out,
                stderr=err,
            )
        self.assertEqual(code, 3)  # authentication exit code is unchanged
        text = err.getvalue()
        self.assertIn("relay authentication failed", text)  # message unchanged
        self.assertIn("worker initialized", text)
        self.assertIn("entering Relay polling loop", text)
        self.assertIn("worker_id=operator-worker", text)
        self.assertNotIn(RELAY_KEY, text)
        self.assertNotIn(RELAY_URL, text)

    def test_startup_banner_is_absent_when_configuration_fails(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        code = run_cli([], environ={}, stdout=out, stderr=err)
        self.assertEqual(code, 2)
        self.assertNotIn("worker initialized", err.getvalue())

    def test_transient_poll_error_is_surfaced_then_auth_fails(self) -> None:
        """A transient poll failure reaches the diagnostic channel once."""

        class FlakyClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.key = str(args[1]) if len(args) > 1 else RELAY_KEY
                self.polls = 0

            def redact(self, text: Any) -> str:
                return str(text).replace(self.key, "[REDACTED]")

            def inbox_next(self, wait_s: int = 20) -> Any:
                self.polls += 1
                if self.polls == 1:
                    raise RelayError(f"transient failure {self.key}")
                raise RelayAuthError("relay authentication failed")

            def close(self) -> None:
                return None

        err = io.StringIO()
        diagnostics = WorkerDiagnostics(err)
        client = FlakyClient()
        app = build_application(
            self.make_config(), relay_client=client, diagnostics=diagnostics
        )
        self.addCleanup(app.close)
        with self.assertRaises(RelayAuthError):
            app.run_forever()
        text = err.getvalue()
        self.assertIn("worker initialized", text)
        self.assertIn("relay poll error (x1)", text)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn(RELAY_KEY, text)
        self.assertEqual(client.polls, 2)

    def test_repeated_identical_errors_are_rate_limited(self) -> None:
        err = io.StringIO()
        diagnostics = WorkerDiagnostics(err)
        for _ in range(100):
            diagnostics.error("poll", "transient failure")
        lines = [line for line in err.getvalue().splitlines() if line]
        # first occurrence, then 4, 8, 16, 32, 64 repeats: 6 lines, not 100.
        self.assertEqual(len(lines), 6)
        self.assertIn("(x1)", lines[0])
        self.assertIn("(x64)", lines[-1])
        self.assertTrue(all(line.startswith("relay poll error") for line in lines))

    def test_distinct_errors_are_reported_and_credentials_scrubbed(self) -> None:
        err = io.StringIO()
        diagnostics = WorkerDiagnostics(err)
        diagnostics.error("poll", f"boom {RELAY_KEY} at {RELAY_URL}?token={RELAY_KEY}")
        diagnostics.error("relay", "other failure")
        text = err.getvalue()
        lines = [line for line in text.splitlines() if line]
        self.assertEqual(len(lines), 2)
        self.assertNotIn(RELAY_KEY, text)
        self.assertNotIn(RELAY_URL, text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("[URL]", text)

    def test_sensitive_url_forms_and_relay_tokens_are_scrubbed(self) -> None:
        """Targeted redaction check: tokens, query strings, userinfo, size.

        Every value here is synthetic; no real credential material is used.
        """
        err = io.StringIO()
        diagnostics = WorkerDiagnostics(err)
        token = "swrelay.v1.fake-token_9f3a"  # synthetic stand-in for a key
        diagnostics.error("poll", f"handshake rejected for {token}")
        diagnostics.error(
            "poll", f"GET https://relay.invalid/api/mcp/relay?access_token={token}"
        )
        diagnostics.error("poll", "GET https://alice:letmein@relay.invalid/api/mcp/relay")
        diagnostics.error("poll", "x" * 500)  # oversize payload
        diagnostics.start(f"banner {token}")  # startup line is scrubbed too
        text = err.getvalue()

        self.assertNotIn(token, text)
        self.assertNotIn("relay.invalid", text)
        self.assertNotIn("alice:letmein", text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("[URL]", text)
        self.assertIn("banner [REDACTED]", text)
        # The message is bounded to 200 chars before the fixed line prefix.
        prefix = "relay poll error (x1): "
        for line in text.splitlines():
            self.assertLessEqual(len(line), len(prefix) + 200)

    def test_stop_after_polling_exits_quietly_with_only_the_banner(self) -> None:
        holder: dict[str, Any] = {}
        polls: list[int] = []

        class IdleClient:
            def inbox_next(self, wait_s: int = 20) -> Any:
                polls.append(1)
                if len(polls) >= 2:
                    holder["worker"].stop()
                return None

            def redact(self, text: Any) -> str:
                return str(text)

            def close(self) -> None:
                return None

        err = io.StringIO()
        diagnostics = WorkerDiagnostics(err)
        app = build_application(
            self.make_config(), relay_client=IdleClient(), diagnostics=diagnostics
        )
        self.addCleanup(app.close)
        holder["worker"] = app.worker
        app.run_forever()  # returns normally: stop() ends the loop
        lines = [line for line in err.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1)  # banner only, no failure lines
        self.assertIn("worker initialized", lines[0])
        self.assertNotIn("error", lines[0])
        self.assertEqual(len(polls), 2)


if __name__ == "__main__":
    unittest.main()
