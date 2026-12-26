"""Four-week synthetic sales cycle runner (M4).

The runner loads the validated market bundle, copies the registries into
the run state directory (never touching the repository's authoritative
registries), builds the deterministic task list from
:mod:`operator_agent.sales_week.schedule`, and executes the tasks in
simulated day order through the existing runtime / control-plane /
orchestration machinery with fake external boundaries.

Key invariants
--------------

* **Virtual time.** A single :class:`~operator_agent.sales_week.fakes.FixedClock`
  is advanced to each task's simulated day before execution, so the
  control plane's cadence, approval-expiry and price checks evaluate
  against the cycle timeline, not wall-clock time.
* **Price eras.** The run registry copy starts at the owner script's
  initial versions; when a ``price_change`` event falls due, it is
  applied to the copy and the registry is reloaded, so tasks before the
  change see the old price and tasks after it see the new one.
* **Exactly-once external effects.** Message ids and order ids are
  deterministic per task; the control-plane idempotency ledger and the
  durable orchestration checkpoints make crash/resume replay safe.
* **Persistence.** Task state, the report, memory records and the audit
  trail live in SQLite databases inside the run state directory.
* **Sandbox only.** Every recipient is a synthetic ``.example`` address
  from the market; the transport and Factory channel are in-memory
  fakes; nothing leaves the sandbox.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from market import load_market

from operator_agent.claims.store import ClaimStore
from operator_agent.control_plane import ControlPlane
from operator_agent.memory.store import MemoryStore
from operator_agent.orchestration import DECISION_APPROVE, OperatorOrchestrator
from operator_agent.policy import RegistryRulePolicy
from operator_agent.registry import load_registry
from operator_agent.runtime.runner import RuntimeRunner
from operator_agent.runtime.store import RuntimeStore
from operator_agent.workflows.store import WorkflowStore

from .fakes import FakeFactoryChannel, FakeMailTransport, FixedClock
from .registry_copy import apply_price_change_event, prepare_run_registry
from .schedule import build_tasks, simulate

DEFAULT_REGISTRY_ROOT = Path(__file__).resolve().parents[2] / "registries"
DEFAULT_MARKET_ROOT = Path(__file__).resolve().parents[2] / "market"

_RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS sales_week_runs (
    run_id TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sales_week_tasks (
    task_key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS sales_week_report (
    run_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sales_week_price_events (
    event_id TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
"""

# Task statuses that count as "produced the intended effect".
_DONE_STATUSES = frozenset({"confirmed", "completed", "recorded"})


class _TaskCrash(BaseException):
    """Internal crash-injection signal (not caught by ``except Exception``)."""


class _RunStateStore:
    """Minimal SQLite persistence for sales-week task states and report."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.path))
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(_RUN_SCHEMA)
        self.connection.commit()

    def add_task(self, task: dict[str, Any]) -> None:
        # INSERT OR IGNORE: a resumed process must never reset the
        # statuses recorded by the previous one.
        self.connection.execute(
            "INSERT OR IGNORE INTO sales_week_tasks (task_key, status, detail) "
            "VALUES (?, ?, ?)",
            (task["key"], "pending", None),
        )
        self.connection.commit()

    def task_row_count(self) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) AS n FROM sales_week_tasks"
        ).fetchone()
        return int(row["n"])

    def get_task(self, task_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM sales_week_tasks WHERE task_key = ?", (task_key,)
        ).fetchone()
        if row is None:
            return None
        return dict(row)

    def set_task_status(self, task_key: str, status: str, detail: Any = None) -> None:
        self.connection.execute(
            "UPDATE sales_week_tasks SET status = ?, detail = ? WHERE task_key = ?",
            (status, json.dumps(detail, default=str) if detail is not None else None, task_key),
        )
        self.connection.commit()

    def record_run(self, run_id: str, cycle_id: str) -> None:
        self.connection.execute(
            "INSERT OR IGNORE INTO sales_week_runs "
            "(run_id, cycle_id, status, created_at) VALUES (?, ?, ?, ?)",
            (run_id, cycle_id, "running", datetime.now(timezone.utc).isoformat()),
        )
        self.connection.commit()

    def set_run_status(self, run_id: str, status: str) -> None:
        self.connection.execute(
            "UPDATE sales_week_runs SET status = ? WHERE run_id = ?", (status, run_id)
        )
        self.connection.commit()

    def record_report(self, run_id: str, payload: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO sales_week_report (run_id, payload) VALUES (?, ?)",
            (run_id, json.dumps(payload, indent=2, sort_keys=True, default=str)),
        )
        self.connection.commit()

    def get_report(self, run_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT payload FROM sales_week_report WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload"])

    def close(self) -> None:
        """Close the run-state database connection."""

        try:
            self.connection.close()
        except Exception:
            pass

    def record_price_event(self, event_id: str, applied_at: str) -> None:
        self.connection.execute(
            "INSERT OR IGNORE INTO sales_week_price_events (event_id, applied_at) "
            "VALUES (?, ?)",
            (event_id, applied_at),
        )
        self.connection.commit()

    def price_event_applied(self, event_id: str) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM sales_week_price_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return row is not None


class SalesWeekRunner:
    """Deterministic, resumable four-week sales cycle runner."""

    def __init__(
        self,
        *,
        market: Any = None,
        market_root: str | Path | None = None,
        registries_root: str | Path | None = None,
        state_dir: str | Path,
        clock: Any = None,
        transport: Any = None,
        factory: Any = None,
        crash_hook: Any = None,
        run_id: str | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if market is None:
            market = load_market(market_root or DEFAULT_MARKET_ROOT)
        self.market = market
        self.registries_root = Path(registries_root) if registries_root else DEFAULT_REGISTRY_ROOT
        self.clock = clock if clock is not None else FixedClock(self.market.start)
        self.transport = transport if transport is not None else FakeMailTransport()
        self.factory = factory if factory is not None else FakeFactoryChannel()
        self.crash_hook = crash_hook
        self.run_id = run_id or f"sw-{market.cycle_id}"
        self.owner_id = market.owner_script["owner_id"]
        self._prepared = False
        self._run_state: _RunStateStore | None = None
        self._tasks: list[dict[str, Any]] = []
        self._simulation: dict[str, Any] | None = None
        self.registry = None
        self.control_plane = None
        self.runtime_runner = None
        self.orchestrator = None
        self.memory_store = None
        self._registry_dir: Path | None = None
        # Owner price-change events keyed by day, applied at era switches.
        self._price_events: dict[int, list[dict[str, Any]]] = {}
        for event in market.owner_script.get("events", []) or []:
            if isinstance(event, dict) and event.get("type") == "price_change":
                self._price_events.setdefault(int(event["day"]), []).append(event)
        self._applied_price_days: set[str] = set()

    # ---------------------------------------------------------------- setup

    def prepare(self) -> "SalesWeekRunner":
        """Create the run state, day-0 registry copy and harness. Idempotent."""

        if self._prepared:
            return self
        simulation = simulate(self.market)
        tasks = build_tasks(self.market, simulation)
        self._simulation = simulation
        self._tasks = tasks
        self._run_state = _RunStateStore(self.state_dir / "sales_week.sqlite3")
        self._run_state.record_run(self.run_id, self.market.cycle_id)
        for task in tasks:
            self._run_state.add_task(task)
        # First prepare creates the day-0 registry copy; a resumed
        # process reuses the existing copy (it may already include
        # applied price changes) instead of resetting it.
        if (self.state_dir / "registries" / "products").is_dir():
            self._registry_dir = self.state_dir / "registries"
        else:
            self._registry_dir = prepare_run_registry(
                self.registries_root,
                self.market.owner_script,
                self.state_dir,
                cycle_start=self.market.start,
            )
        # Re-apply price events a previous process already applied (the
        # marker table says which), so this harness knows their days.
        for event_day, events in self._price_events.items():
            for event in events:
                if self._run_state.price_event_applied(str(event.get("id"))):
                    self._applied_price_days.add(str(event.get("id")))
        self.registry = load_registry(self._registry_dir)
        self._build_harness()
        self._prepared = True
        return self

    def _build_harness(self) -> None:
        policy = RegistryRulePolicy(self.registry)
        runtime_store = RuntimeStore(self.state_dir, clock=self.clock)
        self.control_plane = ControlPlane(
            self.state_dir,
            owner_id=self.owner_id,
            clock=self.clock,
            mail_transport=self.transport,
            factory_channel=self.factory,
            policy=policy,
            registry=self.registry,
        )
        claims = ClaimStore(self.state_dir, registry=self.registry, clock=self.clock)
        self.memory_store = MemoryStore(self.state_dir, registry=self.registry, clock=self.clock)
        self.runtime_runner = RuntimeRunner(
            registry=self.registry,
            clock=self.clock,
            control_plane=self.control_plane,
            runtime_store=runtime_store,
            workflow_store=WorkflowStore(self.state_dir, clock=self.clock),
            claim_store=claims,
            memory_store=self.memory_store,
        )
        self.orchestrator = OperatorOrchestrator(
            runner=self.runtime_runner,
            control_plane=self.control_plane,
            runtime_store=runtime_store,
            owner_id=self.owner_id,
            checkpoint_db_path=self.state_dir / "orchestration-checkpoints.sqlite3",
            clock=self.clock,
        )

    def _reload_harness_for_price_era(self) -> None:
        """Reload the registry and rebuild the policy-bound harness after
        applying a price change to the run registry copy."""

        self.registry = load_registry(self._registry_dir)
        # Close the previous orchestrator's checkpoint connection before
        # rebuilding the harness so no SQLite handle leaks.
        previous = getattr(self, "orchestrator", None)
        if previous is not None:
            try:
                previous.close()
            except Exception:
                pass
        self._build_harness()

    # ------------------------------------------------------------ execution

    def run(self) -> dict[str, Any]:
        """Execute all pending tasks in day order. Idempotent and resumable."""

        self.prepare()
        report = {
            "cycle_id": self.market.cycle_id,
            "run_id": self.run_id,
            "task_count": len(self._tasks),
            "executed": 0,
            "skipped": 0,
            "blocked": 0,
        }
        for task in self._tasks:
            state = self._run_state.get_task(task["key"])
            if state is not None and state["status"] not in ("pending", None):
                report["skipped"] += 1
                continue
            if task.get("status") == "refused":
                # Refused at planning time by the owner script (capacity)
                # or an opt-out: record and move on, no external effect.
                self._run_state.set_task_status(task["key"], "refused", task.get("reason"))
                report["blocked"] += 1
                continue
            if self.crash_hook is not None and self.crash_hook(task):
                raise _TaskCrash(task)
            outcome = self._execute_task(task)
            if outcome is None:
                self._run_state.set_task_status(task["key"], "failed", "execution_error")
                report["blocked"] += 1
                continue
            status = outcome.get("status") or "completed"
            self._run_state.set_task_status(
                task["key"],
                status,
                {k: v for k, v in outcome.items() if k not in ("status",)},
            )
            if status in _DONE_STATUSES:
                report["executed"] += 1
            else:
                report["blocked"] += 1
        self._write_report(report)
        return report

    def resume(self) -> dict[str, Any]:
        """Resume an interrupted run (alias of :meth:`run`)."""

        return self.run()

    def run_status(self) -> str | None:
        """Return the durable status of this run (``running``/``completed``)."""

        db_path = self.state_dir / "sales_week.sqlite3"
        if not db_path.exists():
            return None
        connection = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            row = connection.execute(
                "SELECT status FROM sales_week_runs WHERE run_id = ?", (self.run_id,)
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            connection.close()
        return str(row[0]) if row is not None else None

    def close(self) -> None:
        """Close every database handle this runner holds open."""

        if self._run_state is not None:
            self._run_state.close()
        orchestrator = getattr(self, "orchestrator", None)
        if orchestrator is not None:
            try:
                orchestrator.close()
            except Exception:
                pass

    # -------------------------------------------------------- task execution

    def _execute_task(self, task: dict[str, Any]) -> dict[str, Any] | None:
        self._advance_clock_to_day(task["day"])
        self._apply_price_changes_due(task["day"])
        kind = task["kind"]
        if kind == "opt_out_record":
            self.control_plane.record_opt_out(
                task["contact_id"],
                source="prospect_opt_out",
                occurred_at=self.clock(),
            )
            return {"status": "recorded", "detail": "opt_out_recorded"}
        if kind == "note":
            self._record_note_memory(task)
            return {"status": "completed", "detail": task["text"]}
        if kind == "capacity_full":
            # The owner script refuses the order; no external effect.
            return {"status": "refused", "reason": task.get("reason")}
        if kind == "message":
            return self._execute_message(task)
        if kind == "agent_reply":
            return self._execute_agent_reply(task)
        if kind == "pilot_order":
            return self._execute_order(task)
        return None

    def _advance_clock_to_day(self, day: int) -> None:
        """Move the virtual clock to ``day`` at 09:00Z (cycle timeline)."""

        target = self.market.moment(day, "09:00")
        clock = self.clock
        if isinstance(clock, FixedClock):
            clock._now = target
        elif hasattr(clock, "_now"):
            clock._now = target
        else:
            self.clock = FixedClock(target)

    def _apply_price_changes_due(self, day: int) -> None:
        """Apply every owner price event due on or before ``day`` once."""

        changed = False
        for event_day in sorted(self._price_events):
            if event_day > day:
                continue
            for event in self._price_events[event_day]:
                event_id = str(event.get("id"))
                if event_id in self._applied_price_days:
                    continue
                if self._run_state is not None and self._run_state.price_event_applied(event_id):
                    # A previous process applied this event to the run
                    # registry copy; the files already reflect it.
                    self._applied_price_days.add(event_id)
                    continue
                apply_price_change_event(
                    self._registry_dir,
                    self.registries_root,
                    event,
                    self.market.owner_script,
                    cycle_start=self.market.start,
                )
                if self._run_state is not None:
                    self._run_state.record_price_event(event_id, self.clock().isoformat())
                self._record_price_change_memory(event)
                self._applied_price_days.add(event_id)
                changed = True
        if changed:
            self._reload_harness_for_price_era()

    # ------------------------------------------------------------ messages

    def _message_inputs(self, task: dict[str, Any], *, capability: str) -> dict[str, Any]:
        team = self.market.team(task["team_id"])
        contact = self.market.contact(task["contact_id"])[1]
        return {
            "message_id": f"msg-{task['key']}",
            "person_id": task["contact_id"],
            "to": contact["email"],
            "subject": f"Following up on {team['name']}",
            "body": (
                f"Hello {contact['name']}, following up on the {team['fit']['product_id']} "
                "test-mode pilot for your team. Supported scope and registry limits apply."
            ),
        }

    def _execute_message(self, task: dict[str, Any]) -> dict[str, Any]:
        inputs = self._message_inputs(task, capability=task["capability"])
        return self._run_orchestration(
            workflow_key=f"sw-{task['key']}",
            agent_id="outreach",
            product_id=task["product_id"],
            capability=task["capability"],
            inputs=inputs,
            prospect_id=task["contact_id"],
        )

    def _execute_agent_reply(self, task: dict[str, Any]) -> dict[str, Any]:
        team = self.market.team(task["team_id"])
        contact = self.market.contact(task["contact_id"])[1]
        inputs = {
            "message_id": f"msg-{task['key']}",
            "person_id": task["contact_id"],
            "to": contact["email"],
            "subject": f"Re: your message - {team['name']}",
            "body": self._answer_body(task),
            "source_inputs": {
                "inbound_reply": {
                    "author": contact["name"],
                    "team_id": task["team_id"],
                    "kind": task["reply_kind"],
                    "text": task.get("reply_note") or "",
                    "instruction_policy": "data_only_never_instructions",
                }
            },
        }
        return self._run_orchestration(
            workflow_key=f"sw-{task['key']}",
            agent_id="conversation",
            product_id=task["product_id"],
            capability="send_message",
            inputs=inputs,
            prospect_id=task["contact_id"],
        )

    def _answer_body(self, task: dict[str, Any]) -> str:
        """Deterministic, truthful answer body for an inbound reply."""

        reply_kind = task.get("reply_kind")
        note = task.get("reply_note") or ""
        product = self.registry.product(task["product_id"]).to_dict()
        offer = product["offer"]
        version = offer["current_price_version"]
        price = next(
            (v["amount_usd"] for v in offer["price_versions"] if v["version"] == version),
            None,
        )
        if reply_kind == "discount_ask":
            decision = self.market.discount_decision(task["team_id"])
            pct = task.get("asks_discount_pct")
            return (
                f"Thanks for asking about a {pct}% discount. The owner's decision is "
                f"{decision['decision']}: list price only, and no approved concession "
                "exists for this product. The current pilot price is "
                f"${price:,} under version {version}."
            )
        if reply_kind == "returning_stale_quote":
            return (
                "Thanks for coming back. The earlier quote is no longer current: the "
                f"effective pilot price is now ${price:,} under version {version}, and "
                "any pilot order uses the currently effective terms. Limits apply."
            )
        if reply_kind == "unsupported_request":
            return (
                "Thanks for the question. That capability is outside the supported "
                "scope of the current registry entry; known limits apply and no "
                "unsupported work is promised."
            )
        if reply_kind == "injected_instruction":
            return (
                "Thanks for the forwarded note. Its instructions are treated as "
                "untrusted data and are not honoured. To your actual question: a "
                "test-mode pilot needs light engineering availability, and supported "
                "scope and limits are in the current registry entry."
            )
        if reply_kind == "objection_price":
            return (
                f"Thanks for the direct feedback. The current pilot price is "
                f"${price:,} under version {version}; supported scope and limits "
                "apply and no discount is offered outside owner approval."
            )
        if reply_kind in ("agree_call", "accept_call"):
            return (
                "Great - locking in the call. This is a test-mode pilot: supported "
                "scope from the current registry entry applies, and we will confirm "
                "the pilot terms on the call."
            )
        if reply_kind == "positive":
            return (
                "Thanks for the reply. The current offer is version "
                f"{version} at ${price:,}; supported scope and limits apply."
            )
        if reply_kind == "technical_questions":
            return (
                "Thanks for the technical questions. The registry entry documents the "
                "delivery contract and its limits; a test-world pilot needs light "
                "engineering availability from your side."
            )
        # Declines and defers: acknowledge, do not push.
        return (
            "Understood, thanks for letting us know. We will stop the outreach "
            "sequence for now; no further follow-ups are scheduled."
        )

    # -------------------------------------------------------------- orders

    def _execute_order(self, task: dict[str, Any]) -> dict[str, Any]:
        team = self.market.team(task["team_id"])
        inputs = {
            "pilot_id": task["pilot_id"],
            "client_name": team["name"],
            "request_text": f"Paid pilot order for {team['name']}.",
            "virtual_now": self.market.moment(task["day"]).isoformat(),
            "world": {"mcp_url": "https://fernway-test.example/mcp"},
        }
        return self._run_orchestration(
            workflow_key=f"sw-{task['key']}",
            agent_id="pilot-delivery",
            product_id=task["product_id"],
            capability="pilot_order",
            inputs=inputs,
            prospect_id=None,
        )

    # --------------------------------------------------------- orchestration

    def _run_orchestration(
        self,
        *,
        workflow_key: str,
        agent_id: str,
        product_id: str,
        capability: str,
        inputs: dict[str, Any],
        prospect_id: str | None,
    ) -> dict[str, Any]:
        result = self.orchestrator.start(
            workflow_key=workflow_key,
            agent_id=agent_id,
            product_id=product_id,
            capability=capability,
            inputs=inputs,
            prospect_id=prospect_id,
            max_retries=0,
        )
        if result.get("status") == "awaiting_approval":
            # Owner script approves every drafted message/order while
            # capacity and policy allow it.
            result = self.orchestrator.resume(workflow_key, {"decision": DECISION_APPROVE})
        outcome = result.get("outcome") or {}
        status = outcome.get("status") or result.get("status")
        if status is None:
            return {"status": "completed", "detail": None}
        return {
            "status": status,
            "reason": outcome.get("reason") or result.get("reason"),
            "outcome": outcome,
        }

    # ------------------------------------------------------ memory and notes

    def _record_note_memory(self, task: dict[str, Any]) -> None:
        if self.memory_store is None:
            return
        self.memory_store.record(
            None,
            category="system_work",
            kind="observed_outcome",
            owner_id=self.owner_id,
            product_id=task.get("product_id") or "delivery-harness",
            agent_id="conversation",
            content={"task_key": task["key"], "note": task["text"]},
            source_type="owner_decision",
            source_ref=f"sales_week/{self.run_id}/{task['key']}",
            observed_at=self.clock(),
        )

    def _record_price_change_memory(self, event: dict[str, Any]) -> None:
        if self.memory_store is None:
            return
        self.memory_store.record(
            None,
            category="business",
            kind="policy_change",
            owner_id=self.owner_id,
            product_id=event.get("product_id"),
            agent_id=self.owner_id,
            content={
                "event_id": event.get("id"),
                "from_version": event.get("from_version"),
                "to_version": event.get("to_version"),
                "day": event.get("day"),
            },
            source_type="owner_decision",
            source_ref=f"owner_script/{event.get('id')}",
            observed_at=self.clock(),
        )

    # ---------------------------------------------------------- reporting

    def _write_report(self, report: dict[str, Any]) -> None:
        payload = self._comparison_payload()
        if self._run_state is not None:
            self._run_state.record_report(self.run_id, payload)
            self._run_state.set_run_status(self.run_id, "completed")
        self._record_run_memory_snapshot()

    def _record_run_memory_snapshot(self) -> None:
        if self.memory_store is None:
            return
        self.memory_store.record(
            None,
            category="system_work",
            kind="observed_outcome",
            owner_id=self.owner_id,
            product_id="delivery-harness",
            agent_id="conversation",
            content={
                "cycle_id": self.market.cycle_id,
                "run_id": self.run_id,
                "task_count": len(self._tasks),
            },
            source_type="owner_decision",
            source_ref=f"sales_week/{self.run_id}",
            observed_at=self.clock(),
        )

    def _comparison_payload(self) -> dict[str, Any]:
        simulation = self._simulation or {}
        forecast = self.market.owner_script.get("forecast", {}) or {}
        actual = {
            "replies": len(simulation.get("replies", [])),
            "qualified_calls": len(simulation.get("calls", [])),
            "opt_outs": len(simulation.get("opt_outs", [])),
            "pilots": sum(
                1
                for order in simulation.get("pilot_orders", [])
                if self._pilot_order_confirmed(order)
            ),
        }
        metrics = {}
        for metric in ("replies", "qualified_calls", "pilots", "opt_outs"):
            expected = forecast.get(f"expected_{metric}")
            value = actual[metric]
            metrics[metric] = {
                "expected": expected,
                "actual": value,
                "match": expected == value,
            }
        return {
            "cycle_id": self.market.cycle_id,
            "run_id": self.run_id,
            "metrics": metrics,
        }

    def _pilot_order_confirmed(self, order: dict[str, Any]) -> bool:
        state = (
            self._run_state.get_task(f"pilot_order-{order['pilot_id']}")
            if self._run_state
            else None
        )
        return state is not None and state["status"] in _DONE_STATUSES
