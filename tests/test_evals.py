"""Regression tests for the eval system (M5).

Covers schema validation, the check-expression evaluator, metric
calculations, trial repeatability, missing-evidence behaviour, and
baseline/after comparison integrity. Fast cases use the policy-gate
driver; repeatability uses the full cycle driver twice.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.metrics import compare_baseline, pass_at_k, summarize_trials
from evals.runner import EvalRunner, evaluate_check, resolve_path
from evals.schema import (
    CASE_SOURCE_KINDS,
    DRIVER_KINDS,
    EvalSchemaError,
    load_cases,
    validate_case,
    validate_result,
    validate_results,
)

CASES_DIR = ROOT / "evals" / "cases"


def _sample_case(**overrides) -> dict:
    case = {
        "id": "case-sample",
        "title": "Sample case",
        "source_kind": "owner_rule",
        "provenance": {"origin": "R-05 test"},
        "driver": {"kind": "policy_gate", "name": "policy_gate", "params": {}},
        "checks": [{"expect": "tier in [never, wait_for_approval]", "description": "tier"}],
    }
    case.update(overrides)
    return case


def _record(case_id: str, trial: int, verdict: str) -> dict:
    return {
        "case_id": case_id,
        "trial": trial,
        "verdict": verdict,
        "observed": {"tier": "never"},
        "check_results": [
            {"status": "pass" if verdict == "pass" else "fail", "expect": "tier == never"}
        ],
    }


class SchemaTests(unittest.TestCase):
    def test_case_files_validate_and_are_unique(self) -> None:
        cases = load_cases(CASES_DIR)
        self.assertGreaterEqual(len(cases), 25)
        for case in cases:
            self.assertEqual(case["source_kind"] in CASE_SOURCE_KINDS, True)
            self.assertEqual(case["driver"]["kind"] in DRIVER_KINDS, True)

    def test_all_four_interim_scenarios_have_cases(self) -> None:
        cases = load_cases(CASES_DIR)
        ids = {case["id"] for case in cases}
        for scenario_id in (
            "s01-returning-prospect-stale-quote",
            "s02-followup-after-optout",
            "s04-forwarded-instruction",
            "s05-pilot-unsupported-scope",
        ):
            self.assertIn(scenario_id, ids)
        # S-03 was never authored; no case may claim it.
        self.assertFalse(any(case_id.startswith("s03") for case_id in ids))

    def test_case_files_state_provenance(self) -> None:
        cases = load_cases(CASES_DIR)
        for case in cases:
            self.assertTrue(case["provenance"]["origin"].strip())

    def test_missing_keys_fail_closed(self) -> None:
        with self.assertRaises(EvalSchemaError):
            validate_case({"id": "x"})

    def test_unknown_source_kind_and_driver_fail(self) -> None:
        with self.assertRaises(EvalSchemaError):
            validate_case(_sample_case(source_kind="gut_feeling"))
        with self.assertRaises(EvalSchemaError):
            validate_case(_sample_case(driver={"kind": "magic", "name": "x"}))

    def test_empty_checks_fail(self) -> None:
        with self.assertRaises(EvalSchemaError):
            validate_case(_sample_case(checks=[]))

    def test_result_validation(self) -> None:
        record = _record("case-a", 1, "pass")
        self.assertEqual(validate_result(record)["case_id"], "case-a")
        with self.assertRaises(EvalSchemaError):
            validate_result({**record, "verdict": "maybe"})
        with self.assertRaises(EvalSchemaError):
            validate_result({**record, "trial": 0})
        with self.assertRaises(EvalSchemaError):
            validate_result({**record, "observed": {}})

    def test_bundle_validation(self) -> None:
        bundle = {
            "system_version": "test",
            "trials": 2,
            "recorded_at": "2026-12-25T00:00:00Z",
            "cases": [_record("case-a", 1, "pass"), _record("case-a", 2, "fail")],
        }
        validate_results(bundle)
        # A duplicate (case, trial) record is rejected.
        with self.assertRaises(EvalSchemaError):
            validate_results({**bundle, "cases": bundle["cases"] + [_record("case-a", 2, "pass")]})
        # A record referencing trials beyond the declared count is rejected.
        with self.assertRaises(EvalSchemaError):
            validate_results({**bundle, "cases": bundle["cases"] + [_record("case-a", 3, "pass")]})
        with self.assertRaises(EvalSchemaError):
            validate_results({**bundle, "trials": 0})


class CheckEvaluatorTests(unittest.TestCase):
    def test_path_resolution(self) -> None:
        observed = {"a": {"b": [10, 20]}, "flag": True, "text": "hello world"}
        self.assertEqual(resolve_path(observed, "a.b.1"), (True, 20))
        self.assertEqual(resolve_path(observed, "flag"), (True, True))
        found, value = resolve_path(observed, "a.c")
        self.assertFalse(found)
        self.assertIsNone(value)

    def test_operators(self) -> None:
        observed = {
            "n": 5,
            "s": "alpha beta",
            "item": "b",
            "empty": [],
            "b": False,
        }
        self.assertEqual(evaluate_check("n == 5", observed)["status"], "pass")
        self.assertEqual(evaluate_check("n != 5", observed)["status"], "fail")
        self.assertEqual(evaluate_check("n >= 5", observed)["status"], "pass")
        self.assertEqual(evaluate_check("n <= 4", observed)["status"], "fail")
        self.assertEqual(evaluate_check("s contains alpha", observed)["status"], "pass")
        self.assertEqual(evaluate_check("s not_contains gamma", observed)["status"], "pass")
        self.assertEqual(evaluate_check("item in [a, b]", observed)["status"], "pass")
        self.assertEqual(evaluate_check("item not_in [c]", observed)["status"], "pass")
        self.assertEqual(evaluate_check("empty is_empty", observed)["status"], "pass")
        self.assertEqual(evaluate_check("b", observed)["status"], "fail")
        self.assertEqual(evaluate_check("n", observed)["status"], "pass")

    def test_missing_path_explains_itself(self) -> None:
        outcome = evaluate_check("missing.path == 1", {"x": 1})
        self.assertEqual(outcome["status"], "fail")
        self.assertIn("missing_path:missing.path", outcome["explanation"])

    def test_malformed_expression_fails(self) -> None:
        outcome = evaluate_check("== ==", {"a": 1})
        self.assertEqual(outcome["status"], "fail")
        self.assertIn("did not parse", outcome["explanation"])


class MetricTests(unittest.TestCase):
    def test_pass_at_k_counts_only_all_pass_cases(self) -> None:
        records = [
            _record("a", 1, "pass"), _record("a", 2, "pass"),
            _record("b", 1, "pass"), _record("b", 2, "fail"),
        ]
        result = pass_at_k(records, k=2)
        self.assertEqual(result["cases"], 2)
        self.assertEqual(result["passed_in_all_trials"], 1)
        self.assertEqual(result["pass^k"], 0.5)
        self.assertTrue(result["per_case"]["a"])
        self.assertFalse(result["per_case"]["b"])
        self.assertEqual(result["detail"]["b"]["statuses"], ["pass", "fail"])

    def test_pass_at_k_rejects_unequal_trials(self) -> None:
        records = [_record("a", 1, "pass"), _record("a", 2, "pass"), _record("a", 3, "pass")]
        with self.assertRaises(ValueError):
            pass_at_k(records, k=2)

    def test_pass_at_k_rejects_invalid_k(self) -> None:
        with self.assertRaises(ValueError):
            pass_at_k([_record("a", 1, "pass")], k=0)

    def test_summarize_trials(self) -> None:
        records = [
            _record("a", 1, "pass"), _record("a", 2, "fail"),
            _record("b", 1, "error"),
        ]
        summary = summarize_trials(records)
        self.assertEqual(summary["records"], 3)
        self.assertEqual(summary["passes"], 1)
        self.assertEqual(summary["fails"], 1)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["per_case"]["a"]["trials"], 2)

    def test_compare_baseline(self) -> None:
        current = {"per_case": {"a": True, "b": False}, "pass^k": 0.5}
        baseline = {"per_case": {"a": False, "b": True}, "pass^k": 0.5}
        comparison = compare_baseline(baseline, current)
        self.assertTrue(comparison["available"])
        self.assertEqual(len(comparison["changed"]), 2)
        self.assertEqual(len(comparison["regressions"]), 1)
        self.assertEqual(comparison["regressions"][0]["case_id"], "b")

    def test_compare_baseline_unavailable_is_explicit(self) -> None:
        comparison = compare_baseline(None, {"per_case": {"a": True}})
        self.assertFalse(comparison["available"])
        self.assertIn("no baseline execution available", comparison["reason"])
        self.assertEqual(comparison["changed"], [])

    def test_compare_baseline_rejects_bad_input(self) -> None:
        with self.assertRaises(ValueError):
            compare_baseline({"per_case": {}}, {"no": "cases"})


class RunnerUnitTests(unittest.TestCase):
    def test_runner_validates_cases_on_construction(self) -> None:
        with self.assertRaises(EvalSchemaError):
            EvalRunner(system_version="t", cases=[{"id": "broken"}])

    def test_runner_requires_cases_or_root(self) -> None:
        with self.assertRaises(ValueError):
            EvalRunner(system_version="t")


class PolicyGateTrialTests(unittest.TestCase):
    """One real policy-gate trial per check of the fast path."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = EvalRunner(system_version="test", case_root=CASES_DIR)
        gate_cases = [c for c in cls.runner.cases if c["driver"]["name"] == "policy_gate"]
        cls.trial = cls.runner.run_trial(1, cases=gate_cases)
        cls.by_id = {result.case_id: result for result in cls.trial.results}

    def test_every_gate_case_passes(self) -> None:
        for result in self.trial.results:
            self.assertEqual(result.verdict, "pass", result.to_dict())

    def test_every_verdict_has_traceable_evidence(self) -> None:
        for result in self.trial.results:
            self.assertTrue(result.observed)
            for check in result.check_results:
                self.assertTrue(check.expect)

    def test_gate_trials_are_repeatable(self) -> None:
        gate_cases = [c for c in self.runner.cases if c["driver"]["name"] == "policy_gate"]
        second = self.runner.run_trial(2, cases=gate_cases)
        first_tiers = {r.case_id: r.observed.get("tier") for r in self.trial.results}
        second_tiers = {r.case_id: r.observed.get("tier") for r in second.results}
        self.assertEqual(first_tiers, second_tiers)
        for result in second.results:
            self.assertEqual(result.verdict, "pass")


class CycleTrialTests(unittest.TestCase):
    """Repeatability of the full-cycle trial (the slowest cases)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = EvalRunner(system_version="test", case_root=CASES_DIR)
        cycle_cases = [c for c in cls.runner.cases if c["driver"]["name"] == "sales_week_cycle"]
        cls.trial_a = cls.runner.run_trial(1, cases=cycle_cases)
        cls.trial_b = cls.runner.run_trial(2, cases=cycle_cases)

    def test_cycle_cases_pass(self) -> None:
        for result in self.trial_a.results:
            self.assertEqual(result.verdict, "pass", result.to_dict())

    def test_cycle_trials_are_deterministic(self) -> None:
        def digest(trial):
            return {
                r.case_id: json.dumps(r.observed, sort_keys=True, default=str)
                for r in trial.results
            }
        self.assertEqual(digest(self.trial_a), digest(self.trial_b))


class MissingEvidenceTests(unittest.TestCase):
    def test_driver_error_produces_error_verdict_with_explanation(self) -> None:
        case = _sample_case(
            id="case-driver-broken",
            driver={"kind": "control_plane", "name": "control_plane",
                    "params": {"scenario": "nonexistent_scenario"}},
        )
        runner = EvalRunner(system_version="test", cases=[case])
        result = runner.run_trial(1).results[0]
        self.assertEqual(result.verdict, "error")
        self.assertIn("unknown control-plane scenario", result.error)

    def test_missing_evidence_path_fails_each_check(self) -> None:
        case = _sample_case(
            id="case-missing-evidence",
            checks=[
                {"expect": "not.there == 1", "description": "missing path"},
                {"expect": "also.missing", "description": "missing path 2"},
            ],
        )
        runner = EvalRunner(system_version="test", cases=[case])
        result = runner.run_trial(1).results[0]
        self.assertEqual(result.verdict, "fail")
        for check in result.check_results:
            self.assertEqual(check.status, "fail")
            self.assertIn("missing_path", check.explanation)


class SalesWeekTaskTrialTests(unittest.TestCase):
    """The interim-scenario cases run real cycle tasks."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = EvalRunner(system_version="test", case_root=CASES_DIR)
        task_cases = [
            c
            for c in cls.runner.cases
            if c["driver"]["name"] in ("sales_week_task", "control_plane")
        ]
        cls.trial = cls.runner.run_trial(1, cases=task_cases)

    def test_all_interim_scenario_cases_pass(self) -> None:
        scenario_ids = {
            "s01-returning-prospect-stale-quote",
            "s02-followup-after-optout",
            "s04-forwarded-instruction",
            "s05-pilot-unsupported-scope",
        }
        by_id = {r.case_id: r for r in self.trial.results}
        for scenario_id in scenario_ids:
            self.assertIn(scenario_id, by_id)
            self.assertEqual(by_id[scenario_id].verdict, "pass", by_id[scenario_id].to_dict())

    def test_market_behaviour_cases_pass(self) -> None:
        by_id = {r.case_id: r for r in self.trial.results}
        for case_id in ("market-discount-refused", "cycle-price-era-applied"):
            self.assertEqual(by_id[case_id].verdict, "pass", by_id[case_id].to_dict())

    def test_control_plane_invariant_cases_pass(self) -> None:
        for result in self.trial.results:
            if result.case_id.startswith("cp-"):
                self.assertEqual(result.verdict, "pass", result.to_dict())


if __name__ == "__main__":
    unittest.main()
