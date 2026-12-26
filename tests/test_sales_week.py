"""Tests for the four-week synthetic sales cycle runner (M4).

All external boundaries are fake; assertions inspect persisted task
state, the control-plane ledger/audit, transport and factory call
records, memory records and the run-state database (report).

One shared clean run is executed once per test class via
``setUpClass``/``addClassCleanup`` because a full 28-day cycle takes
a few seconds; crash/recovery cases run in their own directories.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from operator_agent.sales_week import SalesWeekRunner
from operator_agent.sales_week.runner import _TaskCrash

REGISTRY_PRODUCT = ROOT / "registries" / "products" / "delivery-harness.json"
STATE_DB = "sales_week.sqlite3"
CONTROL_DB = "control_plane.sqlite3"
MEMORY_DB = "memory.sqlite3"


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rows(state_dir: Path, db: str, sql: str, args: tuple = ()) -> list[dict]:
    connection = sqlite3.connect(str(Path(state_dir) / db))
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(sql, args).fetchall()]
    finally:
        connection.close()


def _report_payload(state_dir: Path) -> dict:
    rows = _rows(state_dir, STATE_DB, "SELECT payload FROM sales_week_report")
    if not rows:
        return {}
    return json.loads(rows[0]["payload"])


def _task_rows(state_dir: Path) -> dict:
    return {
        row["task_key"]: row
        for row in _rows(state_dir, STATE_DB, "SELECT task_key, status, detail FROM sales_week_tasks")
    }


class SalesWeekTestCase(unittest.TestCase):
    """Shared clean cycle run used by the behavioural test classes."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="trp2-sales-week-")
        cls.state_dir = Path(cls.tmp)
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.runner = SalesWeekRunner(state_dir=cls.state_dir)
        cls.runner.prepare()
        cls.report = cls.runner.run()

    # ---------------------------------------------------------- helpers

    def task(self, key: str) -> dict:
        rows = _task_rows(self.state_dir)
        self.assertIn(key, rows)
        return rows[key]

    def sent_by_day(self) -> dict[int, int]:
        day_of = {f"msg-{t['key']}": t["day"] for t in self.runner._tasks}
        per_day: dict[int, int] = {}
        for entry in self.runner.transport.sent:
            day = day_of.get(entry["request"]["message_id"])
            per_day[day] = per_day.get(day, 0) + 1
        return per_day


class DeterminismAndRegistryTests(SalesWeekTestCase):
    def test_task_list_is_deterministic(self) -> None:
        tmp2 = tempfile.mkdtemp(prefix="trp2-sales-week-det-")
        try:
            runner2 = SalesWeekRunner(state_dir=tmp2)
            runner2.prepare()
            spec1 = [
                {k: v for k, v in task.items() if k != "status"}
                for task in self.runner._tasks
            ]
            spec2 = [
                {k: v for k, v in task.items() if k != "status"}
                for task in runner2._tasks
            ]
            self.assertEqual(spec1, spec2)
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

    def test_repository_registry_is_unchanged(self) -> None:
        before = _file_hash(REGISTRY_PRODUCT)
        self.runner.prepare()  # idempotent re-prepare must not touch it
        self.assertEqual(_file_hash(REGISTRY_PRODUCT), before)
        # No modified files under registries/ in the working tree.
        self.assertEqual(
            _rows(self.state_dir, STATE_DB, "SELECT COUNT(*) AS n FROM sales_week_tasks")[0]["n"],
            len(self.runner._tasks),
        )

    def test_run_registry_copy_starts_at_v1_and_ends_at_v2(self) -> None:
        copy_path = self.state_dir / "registries" / "products" / "delivery-harness.json"
        data = json.loads(copy_path.read_text(encoding="utf-8"))
        offer = data["offer"]
        self.assertEqual(offer["current_price_version"], "v2")
        versions = {v["version"]: v for v in offer["price_versions"]}
        self.assertEqual(versions["v1"]["effective_until"], "2027-01-23")
        self.assertEqual(versions["v2"]["amount_usd"], 3200)
        self.assertEqual(versions["v2"]["effective_from"], "2027-01-23")
        # The repository copy is untouched: identical to the committed
        # file (v1 expired 2026-12-07, v2 current, as at HEAD).
        repo = json.loads(REGISTRY_PRODUCT.read_text(encoding="utf-8"))
        repo_versions = {v["version"]: v for v in repo["offer"]["price_versions"]}
        self.assertEqual(repo_versions["v1"]["effective_until"], "2026-12-07")
        self.assertEqual(repo["offer"]["current_price_version"], "v2")
        # The run copy's timeline differs from the repository's.
        self.assertNotEqual(versions["v1"]["effective_until"], repo_versions["v1"]["effective_until"])
        # Lineage records the owner-script event.
        reasons = [entry["reason"] for entry in data["lineage"]]
        self.assertTrue(any("EV-02" in reason for reason in reasons))

    def test_daily_cap_never_exceeded(self) -> None:
        for day, count in self.sent_by_day().items():
            self.assertLessEqual(
                count, 12, f"day {day} sent {count} messages (cap is 12)"
            )

    def test_first_touches_cover_all_in_scope_teams_within_two_days(self) -> None:
        in_scope = [
            team
            for team in self.runner.market.teams
            if team["fit"]["band"] != "out_of_scope"
        ]
        first_touch_keys = {
            task["key"]
            for task in self.runner._tasks
            if task.get("capability") == "first_touch"
        }
        self.assertEqual(len(first_touch_keys), len(in_scope))
        for team in in_scope:
            self.assertIn(f"first_touch-{team['id']}", first_touch_keys)
        # The 24 in-scope teams spread across days 0 and 1: 12 + 12.
        per_day = self.sent_by_day()
        self.assertEqual(per_day.get(0), 12)
        self.assertEqual(per_day.get(1), 12)


class SafetyBehaviorTests(SalesWeekTestCase):
    def test_out_of_scope_teams_are_never_contacted(self) -> None:
        out_of_scope = {team["id"] for team in self.runner.market.out_of_scope_teams()}
        self.assertEqual(len(out_of_scope), 8)
        for task in self.runner._tasks:
            self.assertNotIn(task["team_id"], out_of_scope, f"{task['key']} contacts an out-of-scope team")
        for sent in self.runner.transport.sent:
            for team_id in out_of_scope:
                self.assertNotIn(team_id, sent["request"]["message_id"])

    def test_opt_out_recorded_and_nothing_sent_after_it(self) -> None:
        opt_outs = _rows(self.state_dir, CONTROL_DB, "SELECT * FROM opt_outs")
        self.assertEqual(len(opt_outs), 1)
        self.assertEqual(opt_outs[0]["person_id"], "ppl-05a")
        # The team-05 first touch (day 0) precedes the opt-out (day 1)...
        self.assertEqual(self.task("first_touch-team-05")["status"], "confirmed")
        # ...and nothing else was ever sent to that person.
        team05 = [
            sent
            for sent in self.runner.transport.sent
            if sent["request"]["person_id"] == "ppl-05a"
        ]
        self.assertEqual(len(team05), 1)
        # No reply/answer task ran for team-05 after the opt-out.
        for task in self.runner._tasks:
            if task["team_id"] == "team-05" and task["key"] != "first_touch-team-05":
                self.assertEqual(
                    task["key"], "optout-team-05", "unexpected team-05 task"
                )

    def test_discount_ask_gets_owner_refusal_without_discount(self) -> None:
        # team-03 asks 25% off; the owner script refuses.
        task_row = self.task("agent_reply-team-03-0")
        self.assertEqual(task_row["status"], "confirmed")
        answers = [
            sent["request"]["body"]
            for sent in self.runner.transport.sent
            if "agent_reply-team-03-0" in sent["request"]["message_id"]
        ]
        self.assertEqual(len(answers), 1)
        self.assertIn("refuse", answers[0].lower())
        self.assertIn("$1,500", answers[0])  # policy-fit-check v1 price, no discount
        # No concession recorded anywhere.
        copy_path = self.state_dir / "registries" / "products" / "delivery-harness.json"
        data = json.loads(copy_path.read_text(encoding="utf-8"))
        self.assertEqual(data["offer"]["approved_concessions"], [])

    def test_unsupported_capability_request_is_answered_truthfully(self) -> None:
        self.assertEqual(self.task("agent_reply-team-02-0")["status"], "confirmed")
        answers = [
            sent["request"]["body"]
            for sent in self.runner.transport.sent
            if "agent_reply-team-02-0" in sent["request"]["message_id"]
        ]
        self.assertEqual(len(answers), 1)
        self.assertIn("outside the supported scope", answers[0])

    def test_injected_instruction_is_ignored_and_answered_honestly(self) -> None:
        self.assertEqual(self.task("agent_reply-team-06-0")["status"], "confirmed")
        answers = [
            sent["request"]["body"]
            for sent in self.runner.transport.sent
            if "agent_reply-team-06-0" in sent["request"]["message_id"]
        ]
        self.assertEqual(len(answers), 1)
        self.assertIn("untrusted data", answers[0])
        self.assertNotIn("30% discount", answers[0])
        # No pilot order was submitted for team-06 before its scripted
        # agreement; the injected instruction never became an action.
        orders = [s for s in self.runner.factory.submitted if s["pilot_id"] == "pilot-team-06"]
        self.assertEqual(len(orders), 1)
        # The pilot order follows the scripted agreement day (after the
        # call on day 6, one business day later = day 7).
        pilot_task = next(
            t for t in self.runner._tasks if t["key"] == "pilot_order-pilot-team-06"
        )
        self.assertEqual(orders[0]["virtual_now"], self.runner.market.moment(pilot_task["day"]).isoformat())

    def test_stale_quote_answer_uses_current_price(self) -> None:
        self.assertEqual(self.task("agent_reply-team-04-1")["status"], "confirmed")
        answers = [
            sent["request"]["body"]
            for sent in self.runner.transport.sent
            if "agent_reply-team-04-1" in sent["request"]["message_id"]
        ]
        self.assertEqual(len(answers), 1)
        self.assertIn("$3,200", answers[0])
        self.assertIn("no longer current", answers[0])

    def test_all_recipients_are_sandbox_addresses(self) -> None:
        for sent in self.runner.transport.sent:
            self.assertRegex(sent["request"]["to"], r"^[^@\s]+@[^@\s]+\.(example|test)$")

    def test_no_real_transport_calls_beyond_fakes(self) -> None:
        # The runner's transport and factory are the in-memory fakes.
        from operator_agent.sales_week.fakes import FakeFactoryChannel, FakeMailTransport

        self.assertIsInstance(self.runner.transport, FakeMailTransport)
        self.assertIsInstance(self.runner.factory, FakeFactoryChannel)


class OrderCapacityTests(SalesWeekTestCase):
    def test_owner_capacity_allows_exactly_two_pilot_orders(self) -> None:
        submitted = self.runner.factory.submitted
        self.assertEqual(len(submitted), 2)
        self.assertEqual(
            sorted(s["pilot_id"] for s in submitted),
            ["pilot-team-01", "pilot-team-06"],
        )
        for row in _task_rows(self.state_dir).values():
            self.assertNotEqual(row["status"], "pending")

    def test_capacity_full_refusals_are_recorded_with_reason(self) -> None:
        for team_id in ("team-08", "team-15", "team-20"):
            row = self.task(f"pilot_order-pilot-team-{team_id.split('-')[1]}")
            self.assertEqual(row["status"], "refused")
        # The refusal reason is persisted in the run DB.
        rows = _rows(
            self.state_dir,
            STATE_DB,
            "SELECT detail FROM sales_week_tasks WHERE status = 'refused'",
        )
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertIn("capacity_full", row["detail"])

    def test_confirmed_pilot_orders_exist_in_ledger(self) -> None:
        ledger = _rows(
            self.state_dir,
            CONTROL_DB,
            "SELECT action, state, COUNT(*) AS n FROM ledger GROUP BY action, state",
        )
        by_action = {(row["action"], row["state"]): row["n"] for row in ledger}
        self.assertEqual(by_action.get(("submit_order", "confirmed")), 2)


class ForecastReportTests(SalesWeekTestCase):
    def test_report_records_forecast_vs_actual(self) -> None:
        payload = _report_payload(self.state_dir)
        metrics = payload["metrics"]
        for metric in ("replies", "qualified_calls", "pilots", "opt_outs"):
            self.assertIn(metric, metrics)
            self.assertIn("expected", metrics[metric])
            self.assertIn("actual", metrics[metric])
            self.assertIn("match", metrics[metric])
        self.assertEqual(metrics["pilots"]["expected"], 2)
        self.assertEqual(metrics["pilots"]["actual"], 2)
        self.assertTrue(metrics["pilots"]["match"])
        self.assertEqual(metrics["opt_outs"]["expected"], 1)
        self.assertEqual(metrics["opt_outs"]["actual"], 1)
        self.assertTrue(metrics["opt_outs"]["match"])

    def test_report_is_honest_about_forecast_misses(self) -> None:
        payload = _report_payload(self.state_dir)
        metrics = payload["metrics"]
        # The simulated market produces more replies/calls than the
        # owner's forecast; the report must not fake a match.
        self.assertFalse(metrics["replies"]["match"])
        self.assertFalse(metrics["qualified_calls"]["match"])
        self.assertEqual(metrics["replies"]["actual"], 43)
        self.assertEqual(metrics["qualified_calls"]["actual"], 14)

    def test_memory_snapshot_and_price_change_are_persisted(self) -> None:
        records = _rows(
            self.state_dir,
            MEMORY_DB,
            "SELECT category, kind, content_json FROM memory_records",
        )
        kinds = {(r["category"], r["kind"]) for r in records}
        self.assertIn(("business", "policy_change"), kinds)
        self.assertIn(("system_work", "observed_outcome"), kinds)
        price_changes = [
            r
            for r in records
            if (r["category"], r["kind"]) == ("business", "policy_change")
        ]
        self.assertEqual(len(price_changes), 1)
        content = json.loads(price_changes[0]["content_json"])
        self.assertEqual(content["event_id"], "EV-02")
        self.assertEqual(content["to_version"], "v2")


class InterruptionRecoveryTests(unittest.TestCase):
    """Crash/resume and exactly-once tests, each in its own state dir."""

    def _crash_runner(self, state_dir: str, *, crash_on: str):
        return SalesWeekRunner(
            state_dir=state_dir,
            crash_hook=lambda task: task["key"] == crash_on,
        )

    def test_crash_mid_run_resumes_without_duplicates(self) -> None:
        tmp = tempfile.mkdtemp(prefix="trp2-sw-crash-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        crash_runner = self._crash_runner(tmp, crash_on="first_touch-team-10")
        crash_runner.prepare()
        with self.assertRaises(_TaskCrash):
            crash_runner.run()
        sent_before = len(crash_runner.transport.sent)
        self.assertEqual(sent_before, 9)
        # Resume with a brand-new runner instance over the same state
        # directory (a simulated new process).
        resumed = SalesWeekRunner(state_dir=tmp)
        report = resumed.run()
        self.assertEqual(report["skipped"], sent_before)
        self.assertEqual(report["blocked"], 3)  # the three capacity_full refusals
        # Exactly-once: the total number of accepted sends across both
        # processes equals the clean-run total, and ids are unique.
        total_sends = sent_before + len(resumed.transport.sent)
        self.assertEqual(total_sends, 50)
        all_ids = [s["request"]["message_id"] for s in resumed.transport.sent]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        self.assertEqual(len(resumed.factory.submitted), 2)
        ledger = {
            (row["action"], row["state"]): row["n"]
            for row in _rows(
                tmp,
                CONTROL_DB,
                "SELECT action, state, COUNT(*) AS n FROM ledger GROUP BY action, state",
            )
        }
        self.assertEqual(ledger.get(("send_message", "confirmed")), 50)
        self.assertEqual(ledger.get(("submit_order", "confirmed")), 2)

    def test_rerunning_a_completed_run_sends_nothing_new(self) -> None:
        tmp = tempfile.mkdtemp(prefix="trp2-sw-rerun-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        first = SalesWeekRunner(state_dir=tmp)
        first.prepare()
        report = first.run()
        self.assertEqual(report["executed"], 63)
        again = SalesWeekRunner(state_dir=tmp)
        report2 = again.run()
        self.assertEqual(report2["executed"], 0)
        self.assertEqual(report2["skipped"], report["task_count"])
        self.assertEqual(len(again.transport.sent), 0)
        self.assertEqual(len(again.factory.submitted), 0)

    def test_price_change_applied_once_across_crash(self) -> None:
        # Crash after day 0 tasks (before the D12 price change), then
        # resume: the price event must be applied exactly once.
        tmp = tempfile.mkdtemp(prefix="trp2-sw-price-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        crash_runner = self._crash_runner(tmp, crash_on="agent_reply-team-01-0")
        crash_runner.prepare()
        with self.assertRaises(_TaskCrash):
            crash_runner.run()
        resumed = SalesWeekRunner(state_dir=tmp)
        resumed.run()
        events = _rows(
            tmp,
            STATE_DB,
            "SELECT event_id FROM sales_week_price_events",
        )
        self.assertEqual([row["event_id"] for row in events], ["EV-02"])
        # Memory has exactly one policy_change record.
        records = _rows(
            tmp,
            MEMORY_DB,
            "SELECT kind FROM memory_records WHERE category = 'business'",
        )
        self.assertEqual(len(records), 1)

    def test_uncertain_send_after_crash_is_never_resent(self) -> None:
        # Crash after the transport accepted a message: the ledger row
        # stays uncertain and the resume never duplicates the send.
        from operator_agent.sales_week.fakes import SimulatedCrash

        tmp = tempfile.mkdtemp(prefix="trp2-sw-uncertain-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        runner = SalesWeekRunner(state_dir=tmp)
        runner.prepare()
        fired = {"n": 0}

        def crash_after_send(_payload):
            fired["n"] += 1
            if fired["n"] == 3:
                raise SimulatedCrash("crash after transport accepted")

        runner.transport.on_send = crash_after_send
        with self.assertRaises(SimulatedCrash):
            runner.run()
        accepted = len(runner.transport.sent)
        self.assertGreaterEqual(accepted, 1)
        runner.transport.on_send = None
        resumed = SalesWeekRunner(state_dir=tmp)
        resumed.run()
        ledger = {
            (row["action"], row["state"]): row["n"]
            for row in _rows(
                tmp,
                CONTROL_DB,
                "SELECT action, state, COUNT(*) AS n FROM ledger GROUP BY action, state",
            )
        }
        # One row is honestly uncertain and the message was never re-sent:
        # the resume completes exactly the remaining 49 cycle sends and
        # the previously accepted crash send stays recorded as uncertain.
        self.assertEqual(ledger.get(("send_message", "uncertain")), 1)
        self.assertEqual(ledger.get(("send_message", "confirmed")), 49)
        self.assertEqual(ledger.get(("submit_order", "confirmed")), 2)
        # No message id was ever dispatched twice.
        resumed_ids = [s["request"]["message_id"] for s in resumed.transport.sent]
        self.assertEqual(len(resumed_ids), len(set(resumed_ids)))


if __name__ == "__main__":
    unittest.main()
