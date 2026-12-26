"""Application startup, wiring and graceful shutdown for the operator agent.

Startup is explicit and fail-closed:

* configuration is read from the process environment (or explicit CLI
  overrides) when the application is built -- credentials are never kept
  in module globals, logs, reprs or exception messages;
* the validated registries, control plane, policy gate, runtime runner,
  workflow/claims/memory stores and inbound event store are wired
  together before the Relay client or worker is created;
* interrupted local work is recovered before polling begins;
* unknown ``operator@1.0.0`` tool schemas remain isolated in
  :mod:`operator_agent.operator_contract` and fail closed.

This entry point runs the local test-mode boundaries (fake mail and fake
Factory channel) and contacts only the Relay URL configured through the
``SIMHOURS_RELAY_URL`` / ``SIMHOURS_RELAY_KEY`` environment variables.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import signal
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .claims import ClaimStore
from .control_plane import ControlPlane
from .dispatcher import InboundEventStore, OperatorDispatcher
from .memory import MemoryStore
from .operator_contract import OperatorContractAdapter
from .policy import RegistryRulePolicy
from .registry import RegistryError, load_registry
from .relay import (
    RELAY_DEFAULT_WAIT_S,
    RELAY_MAX_WAIT_S,
    RelayAuthError,
    RelayClient,
    RelayConfig,
    RelayConfigError,
    RelayError,
    RelayWorker,
    redact,
)
from .runtime import RuntimeRunner, RuntimeStore
from .runtime.providers import FakeModelProvider
from .sales_week.fakes import FakeFactoryChannel, FakeMailTransport
from .workflows import WorkflowStore

DEFAULT_REGISTRY_ROOT = Path(__file__).resolve().parents[1] / "registries"
ENV_STATE_DIR = "OPERATOR_STATE_DIR"
ENV_REGISTRY_ROOT = "OPERATOR_REGISTRY_ROOT"
ENV_OWNER_ID = "OPERATOR_OWNER_ID"
ENV_WORKER_ID = "OPERATOR_WORKER_ID"
ENV_WAIT_S = "OPERATOR_WAIT_S"
ENV_ERROR_BACKOFF_S = "OPERATOR_ERROR_BACKOFF_S"
ENV_IDLE_DELAY_S = "OPERATOR_IDLE_DELAY_S"
ENV_RECOVER_ON_START = "OPERATOR_RECOVER_ON_START"
ENV_CONTRACT_ADAPTER = "OPERATOR_CONTRACT_ADAPTER"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


class AppConfigError(RuntimeError):
    """Startup configuration is missing or invalid (never contains secrets)."""


class StartupError(RuntimeError):
    """Application wiring or recovery failed before Relay polling began."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _env_text(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    return value.strip() if isinstance(value, str) else ""


def _parse_wait_s(raw: str) -> int:
    try:
        wait = int(raw)
    except (TypeError, ValueError):
        raise AppConfigError(
            f"{ENV_WAIT_S} must be an integer from 0 to {RELAY_MAX_WAIT_S}"
        ) from None
    if isinstance(wait, bool) or not 0 <= wait <= RELAY_MAX_WAIT_S:
        raise AppConfigError(
            f"{ENV_WAIT_S} must be an integer from 0 to {RELAY_MAX_WAIT_S}"
        )
    return wait


def _parse_nonnegative_float(name: str, raw: str, default: float) -> float:
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise AppConfigError(f"{name} must be a finite number >= 0") from None
    if not math.isfinite(value) or value < 0:
        raise AppConfigError(f"{name} must be a finite number >= 0")
    return value


def _parse_bool(name: str, raw: str, default: bool) -> bool:
    if not raw:
        return default
    lowered = raw.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise AppConfigError(f"{name} must be true or false")


_SAFE_ERROR_CATEGORIES: dict[str, str] = {
    "AttributeError": "invalid boundary shape",
    "KeyError": "missing required value",
    "RuntimeError": "runtime boundary failure",
    "TypeError": "invalid argument or configuration type",
    "ValueError": "invalid value",
    "RunError": "runtime execution failure",
    "RegistryError": "registry validation failed",
}


def _safe_error_category(exc: BaseException) -> str:
    """Return a static, secret-free category for an unexpected exception.

    Exception text is never included: it could contain request content,
    tokens or provider details.
    """

    return _SAFE_ERROR_CATEGORIES.get(type(exc).__name__, "unexpected")


_DIAGNOSTIC_URL_RE = re.compile(r"https?://\S+")
_DIAGNOSTIC_TOKEN_RE = re.compile(r"swrelay\.[A-Za-z0-9._-]+")
_DIAGNOSTIC_MAX_MESSAGE = 200
_DIAGNOSTIC_MAX_KEYS = 64


def _sanitize_diagnostic(message: Any) -> str:
    """Bound a worker diagnostic and scrub anything credential-shaped.

    ``RelayWorker`` already redacts the Relay key before a message reaches
    this layer; this is a second pass that also drops URLs (which may carry
    tokens) so a diagnostic line can never print a Relay location or secret.
    """

    text = _DIAGNOSTIC_TOKEN_RE.sub("[REDACTED]", str(message))
    text = _DIAGNOSTIC_URL_RE.sub("[URL]", text)
    return text[:_DIAGNOSTIC_MAX_MESSAGE]


class WorkerDiagnostics:
    """Rate-limited, sanitized worker output written to a text stream.

    A healthy worker writes one startup line. A worker stuck in transient
    failures writes the first line for each distinct operation/message
    pair and only then at 4, 8, 16 ... repeats, so a fault retrying once
    per second costs a handful of lines instead of thousands.

    Every write is best-effort: diagnostics must never raise into the
    polling loop or change an exit code.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._counts: dict[tuple[str, str], int] = {}

    def start(self, message: Any) -> None:
        """Write the single startup line (same scrubbing as ``error``)."""

        self._write(_sanitize_diagnostic(message))

    def error(self, operation: Any, message: Any) -> None:
        """Write a sanitized, de-duplicated failure line."""

        op = str(operation)[:32]
        text = _sanitize_diagnostic(message)
        key = (op, text)
        if key not in self._counts and len(self._counts) >= _DIAGNOSTIC_MAX_KEYS:
            key = (op, "<other>")
            text = "<additional distinct diagnostics suppressed>"
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        if count > 1 and not (count >= 4 and (count & (count - 1)) == 0):
            return
        self._write(f"relay {op} error (x{count}): {text}")

    def _write(self, line: str) -> None:
        try:
            print(line, file=self._stream, flush=True)
        except Exception:
            pass


@dataclass(frozen=True)
class AppConfig:
    """Validated startup configuration.

    ``relay`` holds the in-memory Relay key and is excluded from ``repr``.
    """

    state_dir: Path
    registry_root: Path
    relay: RelayConfig = field(repr=False)
    owner_id: str | None = None
    wait_s: int = RELAY_DEFAULT_WAIT_S
    error_backoff_s: float = 1.0
    idle_delay_s: float = 0.0
    recover_on_start: bool = True
    enable_contract_adapter: bool = False
    worker_id: str = "operator-worker"

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        state_dir: str | Path | None = None,
        registry_root: str | Path | None = None,
        owner_id: str | None = None,
        worker_id: str | None = None,
    ) -> "AppConfig":
        """Read configuration at call time from the process environment."""

        env = os.environ if environ is None else environ
        state_raw = (
            str(state_dir).strip()
            if state_dir is not None
            else _env_text(env, ENV_STATE_DIR)
        )
        if not state_raw:
            raise AppConfigError(
                f"{ENV_STATE_DIR} is required (or pass --state-dir)"
            )
        registry_raw = (
            str(registry_root).strip()
            if registry_root is not None
            else _env_text(env, ENV_REGISTRY_ROOT)
        )
        resolved_registry = (
            Path(registry_raw).expanduser()
            if registry_raw
            else DEFAULT_REGISTRY_ROOT
        )
        try:
            relay = RelayConfig.from_env(env)
        except RelayConfigError as exc:
            raise AppConfigError(str(exc)) from None
        wait_raw = _env_text(env, ENV_WAIT_S)
        wait_s = (
            _parse_wait_s(wait_raw)
            if wait_raw
            else RELAY_DEFAULT_WAIT_S
        )
        error_backoff_s = _parse_nonnegative_float(
            ENV_ERROR_BACKOFF_S, _env_text(env, ENV_ERROR_BACKOFF_S), 1.0
        )
        idle_delay_s = _parse_nonnegative_float(
            ENV_IDLE_DELAY_S, _env_text(env, ENV_IDLE_DELAY_S), 0.0
        )
        recover_on_start = _parse_bool(
            ENV_RECOVER_ON_START, _env_text(env, ENV_RECOVER_ON_START), True
        )
        enable_contract_adapter = _parse_bool(
            ENV_CONTRACT_ADAPTER, _env_text(env, ENV_CONTRACT_ADAPTER), False
        )
        owner_raw = (
            str(owner_id).strip()
            if owner_id is not None
            else _env_text(env, ENV_OWNER_ID)
        )
        worker_raw = (
            str(worker_id).strip()
            if worker_id is not None
            else _env_text(env, ENV_WORKER_ID)
        )
        if not worker_raw:
            worker_raw = "operator-worker"
        return cls(
            state_dir=Path(state_raw).expanduser(),
            registry_root=resolved_registry,
            relay=relay,
            owner_id=owner_raw or None,
            wait_s=wait_s,
            error_backoff_s=error_backoff_s,
            idle_delay_s=idle_delay_s,
            recover_on_start=recover_on_start,
            enable_contract_adapter=enable_contract_adapter,
            worker_id=worker_raw,
        )


def _select_owner(registry: Any, configured_owner_id: str | None) -> str:
    owners = registry.owners
    if configured_owner_id is not None:
        if configured_owner_id not in owners:
            raise StartupError(f"{ENV_OWNER_ID} is not present in the registry")
        record = owners[configured_owner_id].to_dict()
        if record.get("status") != "active":
            raise StartupError(f"{ENV_OWNER_ID} is not an active owner")
        return configured_owner_id
    active = [
        owner_id
        for owner_id, record in owners.items()
        if record.to_dict().get("status") == "active"
    ]
    if len(active) != 1:
        raise StartupError(
            "registry must contain exactly one active owner when "
            f"{ENV_OWNER_ID} is not set"
        )
    return active[0]


class OperatorApplication:
    """Wired operator runtime, dispatcher and Relay worker."""

    def __init__(
        self,
        *,
        config: AppConfig,
        registry: Any,
        owner_id: str,
        clock: Callable[[], datetime],
        transport: Any,
        factory: Any,
        policy: Any,
        control_plane: ControlPlane,
        claims: ClaimStore,
        memory_store: MemoryStore,
        workflow_store: WorkflowStore,
        runtime_store: RuntimeStore,
        runtime_runner: RuntimeRunner,
        event_store: InboundEventStore,
        dispatcher: OperatorDispatcher,
        relay_client: Any,
        worker: RelayWorker,
        recovery: dict[str, Any] | None,
        errors: list[tuple[str, str]],
    ) -> None:
        self.config = config
        self.registry = registry
        self.owner_id = owner_id
        self.clock = clock
        self.transport = transport
        self.factory = factory
        self.policy = policy
        self.control_plane = control_plane
        self.claims = claims
        self.memory_store = memory_store
        self.workflow_store = workflow_store
        self.runtime_store = runtime_store
        self.runtime_runner = runtime_runner
        self.event_store = event_store
        self.dispatcher = dispatcher
        self.relay_client = relay_client
        self.worker = worker
        self.recovery = recovery
        self.errors = errors
        self._closed = False
        self._close_lock = threading.Lock()
        self._previous_signal_handlers: dict[int, Any] = {}

    @property
    def closed(self) -> bool:
        return self._closed

    def install_signal_handlers(self) -> None:
        """Install graceful SIGINT/SIGTERM handlers when supported."""

        def _handle(signum: int, frame: Any) -> None:  # noqa: ARG001
            self.stop()

        for name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                if sig in self._previous_signal_handlers:
                    continue
                previous = signal.getsignal(sig)
                signal.signal(sig, _handle)
                self._previous_signal_handlers[sig] = previous
            except (ValueError, OSError):
                continue

    def _restore_signal_handlers(self) -> None:
        for sig, previous in list(self._previous_signal_handlers.items()):
            try:
                signal.signal(sig, previous)
            except (ValueError, OSError):
                pass
        self._previous_signal_handlers.clear()

    def stop(self) -> None:
        """Request graceful shutdown of the Relay polling loop."""

        self.worker.stop()

    def run_forever(self) -> None:
        """Run the Relay worker until stopped or a fatal error occurs."""

        if self._closed:
            raise RuntimeError("application is closed")
        self.worker.run_forever()

    def close(self) -> None:
        """Stop the worker and close every resettable resource (idempotent)."""

        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._restore_signal_handlers()
        try:
            self.worker.stop()
        except Exception:
            pass
        try:
            adapter = getattr(self.dispatcher, "contract_adapter", None)
            close_adapter = getattr(adapter, "close", None)
            if callable(close_adapter):
                close_adapter()
        except Exception:
            pass
        try:
            self.dispatcher.close()
        except Exception:
            pass
        try:
            self.event_store.close()
        except Exception:
            pass
        close_client = getattr(self.relay_client, "close", None)
        if callable(close_client):
            try:
                close_client()
            except Exception:
                pass

    def __enter__(self) -> "OperatorApplication":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def build_application(
    config: AppConfig,
    *,
    clock: Callable[[], datetime] | None = None,
    mail_transport: Any = None,
    factory_channel: Any = None,
    model_provider: Any = None,
    tool_provider: Any = None,
    contract_adapter: OperatorContractAdapter | None = None,
    relay_client: Any = None,
    diagnostics: WorkerDiagnostics | None = None,
) -> OperatorApplication:
    """Build and recover the wired application without polling Relay yet."""

    if not isinstance(config, AppConfig):
        raise TypeError("config must be an AppConfig")
    selected_clock = clock or _utc_now
    if not callable(selected_clock):
        raise TypeError("clock must be callable")
    try:
        registry = load_registry(config.registry_root)
    except RegistryError as exc:
        raise StartupError(
            f"registry validation failed: {type(exc).__name__}: {str(exc)[:300]}"
        ) from None
    owner_id = _select_owner(registry, config.owner_id)
    try:
        config.state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StartupError(
            f"cannot create state directory: {type(exc).__name__}"
        ) from None

    transport = mail_transport if mail_transport is not None else FakeMailTransport()
    factory = factory_channel if factory_channel is not None else FakeFactoryChannel()
    provider = model_provider if model_provider is not None else FakeModelProvider()

    event_store: InboundEventStore | None = None
    dispatcher: OperatorDispatcher | None = None
    client: Any = None
    try:
        policy = RegistryRulePolicy(registry)
        control_plane = ControlPlane(
            config.state_dir,
            owner_id=owner_id,
            clock=selected_clock,
            mail_transport=transport,
            factory_channel=factory,
            policy=policy,
            registry=registry,
        )
        claims = ClaimStore(
            config.state_dir, registry=registry, clock=selected_clock
        )
        memory_store = MemoryStore(
            config.state_dir, registry=registry, clock=selected_clock
        )
        workflow_store = WorkflowStore(config.state_dir, clock=selected_clock)
        runtime_store = RuntimeStore(config.state_dir, clock=selected_clock)
        runtime_runner = RuntimeRunner(
            registry=registry,
            clock=selected_clock,
            control_plane=control_plane,
            runtime_store=runtime_store,
            workflow_store=workflow_store,
            claim_store=claims,
            memory_store=memory_store,
            model_provider=provider,
            tool_provider=tool_provider,
        )

        if contract_adapter is None and config.enable_contract_adapter:
            from .operator_contract_adapter import (
                CONTRACT_NAME,
                CONTRACT_VERSION,
                OperatorContractAdapter,
            )
            from .sales_week import SalesWeekRunner

            contract_adapter = OperatorContractAdapter(
                name=CONTRACT_NAME,
                version=CONTRACT_VERSION,
                state_dir=config.state_dir,
                owner_id=owner_id,
                runtime_runner=runtime_runner,
                # The sales week runs on the market's deterministic virtual
                # clock (FixedClock starting at the cycle start), not the
                # application wall clock.
                sales_week_runner=SalesWeekRunner(
                    state_dir=config.state_dir,
                    transport=transport,
                    factory=factory,
                    registries_root=config.registry_root,
                ),
                control_plane=control_plane,
                registry=registry,
                clock=selected_clock,
            )

        recovery: dict[str, Any] | None = None
        if config.recover_on_start:
            mark_restarting = getattr(contract_adapter, "mark_restarting", None)
            mark_ready = getattr(contract_adapter, "mark_ready", None)
            if callable(mark_restarting):
                mark_restarting()
            try:
                recovery = runtime_runner.recover(worker_id=config.worker_id)
            except Exception as exc:
                # Do not start polling against unrecovered durable state,
                # and do not echo exception text that might contain data.
                raise StartupError(
                    "startup recovery failed: " + type(exc).__name__
                ) from None
            finally:
                if callable(mark_ready):
                    mark_ready()

        event_store = InboundEventStore(config.state_dir, clock=selected_clock)
        dispatcher = OperatorDispatcher(
            runtime_runner=runtime_runner,
            control_plane=control_plane,
            event_store=event_store,
            contract_adapter=contract_adapter,
        )

        client = (
            relay_client
            if relay_client is not None
            else RelayClient(config.relay.url, config.relay.key)
        )
        errors: list[tuple[str, str]] = []

        def _on_error(operation: str, message: str) -> None:
            errors.append((str(operation), str(message)))
            if diagnostics is not None:
                try:
                    diagnostics.error(operation, message)
                except Exception:
                    pass  # surfacing a diagnostic must not change control flow

        def _on_start() -> None:
            if diagnostics is not None:
                diagnostics.start(
                    "operator-agent: worker initialized; entering Relay polling "
                    f"loop (worker_id={config.worker_id}, wait_s={config.wait_s})"
                )

        worker = RelayWorker(
            client,
            dispatcher,
            wait_s=config.wait_s,
            error_backoff_s=config.error_backoff_s,
            idle_delay_s=config.idle_delay_s,
            on_error=_on_error,
            on_start=_on_start,
        )
        return OperatorApplication(
            config=config,
            registry=registry,
            owner_id=owner_id,
            clock=selected_clock,
            transport=transport,
            factory=factory,
            policy=policy,
            control_plane=control_plane,
            claims=claims,
            memory_store=memory_store,
            workflow_store=workflow_store,
            runtime_store=runtime_store,
            runtime_runner=runtime_runner,
            event_store=event_store,
            dispatcher=dispatcher,
            relay_client=client,
            worker=worker,
            recovery=recovery,
            errors=errors,
        )
    except Exception:
        if dispatcher is not None:
            try:
                dispatcher.close()
            except Exception:
                pass
        elif event_store is not None:
            try:
                event_store.close()
            except Exception:
                pass
        close_client = getattr(client, "close", None)
        if callable(close_client):
            try:
                close_client()
            except Exception:
                pass
        raise


def run_cli(
    argv: list[str] | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    application_factory: Callable[[AppConfig], Any] = build_application,
    stdout: Any = None,
    stderr: Any = None,
) -> int:
    """Parse CLI options, start the application and return an exit code."""

    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    parser = argparse.ArgumentParser(
        prog="python -m operator_agent",
        description="Run the Sim Hours Relay operator agent worker.",
    )
    parser.add_argument("--state-dir", help=f"durable state directory ({ENV_STATE_DIR})")
    parser.add_argument(
        "--registry-root",
        help=f"validated registry root ({ENV_REGISTRY_ROOT})",
    )
    parser.add_argument("--owner-id", help=f"active owner id ({ENV_OWNER_ID})")
    parser.add_argument("--worker-id", help=f"recovery worker id ({ENV_WORKER_ID})")
    args = parser.parse_args(argv)

    try:
        config = AppConfig.from_env(
            environ,
            state_dir=args.state_dir,
            registry_root=args.registry_root,
            owner_id=args.owner_id,
            worker_id=args.worker_id,
        )
    except AppConfigError as exc:
        print(f"configuration error: {exc}", file=err)
        return 2

    app: Any = None
    try:
        builder = application_factory
        if builder is build_application:
            diagnostics = WorkerDiagnostics(err)

            def _build(cfg: AppConfig) -> Any:
                return build_application(cfg, diagnostics=diagnostics)

            builder = _build
        app = builder(config)
        installer = getattr(app, "install_signal_handlers", None)
        if callable(installer):
            installer()
        app.run_forever()
        return 0
    except KeyboardInterrupt:
        stopper = getattr(app, "stop", None)
        if callable(stopper):
            try:
                stopper()
            except Exception:
                pass
        return 0
    except RelayAuthError:
        print("relay authentication failed", file=err)
        return 3
    except RelayError as exc:
        message = redact(str(exc), (config.relay.key,))[:300]
        print(f"relay failure: {type(exc).__name__}: {message}", file=err)
        return 1
    except StartupError as exc:
        print(f"startup failed: {exc}", file=err)
        return 2
    except Exception as exc:
        category = _safe_error_category(exc)
        print(
            f"operator worker failed: {category}: {type(exc).__name__}",
            file=err,
        )
        return 1
    finally:
        if app is not None:
            closer = getattr(app, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv, os.environ)


__all__ = [
    "AppConfig",
    "AppConfigError",
    "ENV_CONTRACT_ADAPTER",
    "ENV_ERROR_BACKOFF_S",
    "ENV_IDLE_DELAY_S",
    "ENV_OWNER_ID",
    "ENV_RECOVER_ON_START",
    "ENV_REGISTRY_ROOT",
    "ENV_STATE_DIR",
    "ENV_WAIT_S",
    "ENV_WORKER_ID",
    "OperatorApplication",
    "StartupError",
    "WorkerDiagnostics",
    "build_application",
    "main",
    "run_cli",
]
