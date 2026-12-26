"""Deterministic metrics over repeated eval trials.

``pass^k``
----------

Following the assignment's definition (τ-bench 2024), ``pass^k`` is the
share of cases that passed in **all** ``k`` repeated trials. A case that
flakes once in ``k`` trials scores 0 for that case. The suite-level
figure is the mean over cases.

What it means here: ``pass^k`` is computed from repeated trials of this
local, deterministic eval runner against the current code. It measures
the runner's and the system's stability under the exact local
conditions exercised (fake transports, synthetic market, deterministic
clocks).

What it does **not** establish:

* any live-world or Sim Hours result (no external evaluation has
  occurred);
* reliability under conditions the local trials do not exercise
  (different markets, real concurrency, real model variance — the
  runtime model provider is a deterministic fake);
* statistical generalisation: with a deterministic runner the figure
  mainly proves reproducibility; it is not a probability estimate over
  an unseen distribution.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .schema import validate_result


def pass_at_k(results: Sequence[Mapping[str, Any]], k: int) -> dict[str, Any]:
    """Compute pass^k over per-trial result records.

    ``results`` contains one record per (case, trial) pair; every case
    must have exactly ``k`` trial records. Returns a per-case pass/fail
    map plus the aggregate share.
    """

    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("k must be a positive integer")
    if not results:
        raise ValueError("no results provided")
    by_case: dict[str, list[Mapping[str, Any]]] = {}
    for entry in results:
        validated = validate_result(entry)
        by_case.setdefault(validated["case_id"], []).append(validated)
    per_case: dict[str, bool] = {}
    detail: dict[str, dict[str, Any]] = {}
    for case_id, case_results in by_case.items():
        trials = sorted(case_results, key=lambda r: r["trial"])
        if len(trials) != k:
            raise ValueError(
                f"case {case_id!r} has {len(trials)} trial records; expected exactly {k}"
            )
        statuses = [record["verdict"] for record in trials]
        all_passed = all(status == "pass" for status in statuses)
        per_case[case_id] = all_passed
        detail[case_id] = {
            "trials": len(trials),
            "statuses": statuses,
            "pass^k": all_passed,
        }
    total = len(per_case)
    passed = sum(1 for value in per_case.values() if value)
    return {
        "k": k,
        "cases": total,
        "passed_in_all_trials": passed,
        "pass^k": round(passed / total, 4) if total else 0.0,
        "per_case": per_case,
        "detail": detail,
    }


def summarize_trials(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarise trial outcomes without requiring equal trial counts."""

    if not results:
        raise ValueError("no results provided")
    by_case: dict[str, list[str]] = {}
    errors = 0
    for entry in results:
        validated = validate_result(entry)
        by_case.setdefault(validated["case_id"], []).append(validated["verdict"])
        if validated["verdict"] == "error":
            errors += 1
    case_summary = {
        case_id: {
            "trials": len(statuses),
            "passes": sum(1 for s in statuses if s == "pass"),
            "fails": sum(1 for s in statuses if s == "fail"),
            "errors": sum(1 for s in statuses if s == "error"),
        }
        for case_id, statuses in by_case.items()
    }
    total = len(results)
    passes = sum(1 for r in results if r["verdict"] == "pass")
    return {
        "records": total,
        "passes": passes,
        "fails": sum(1 for r in results if r["verdict"] == "fail"),
        "errors": errors,
        "cases": len(by_case),
        "pass_rate_all_trials": round(passes / total, 4) if total else 0.0,
        "per_case": case_summary,
    }


def compare_baseline(
    baseline: Mapping[str, Any] | None,
    current: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare a baseline pass^k map against the current one.

    ``baseline`` may be ``None`` (comparison unavailable); the result
    says so explicitly rather than inventing a comparison.
    """

    if not isinstance(current, Mapping) or "per_case" not in current:
        raise ValueError("current must be a pass_at_k result mapping")
    if baseline is None:
        return {
            "available": False,
            "reason": "no baseline execution available",
            "changed": [],
            "regressions": [],
        }
    if not isinstance(baseline, Mapping) or "per_case" not in baseline:
        raise ValueError("baseline must be a pass_at_k result mapping or None")
    base_cases = baseline["per_case"]
    current_cases = current["per_case"]
    changed: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    for case_id, passed in sorted(current_cases.items()):
        if case_id not in base_cases:
            changed.append({"case_id": case_id, "from": "absent", "to": bool(passed)})
            continue
        was = bool(base_cases[case_id])
        if was != bool(passed):
            changed.append({"case_id": case_id, "from": was, "to": bool(passed)})
            if was and not passed:
                regressions.append({"case_id": case_id, "from": was, "to": bool(passed)})
    for case_id, passed in sorted(base_cases.items()):
        if case_id not in current_cases:
            changed.append({"case_id": case_id, "from": bool(passed), "to": "absent"})
    return {
        "available": True,
        "baseline_pass^k": baseline.get("pass^k"),
        "current_pass^k": current.get("pass^k"),
        "changed": changed,
        "regressions": regressions,
    }
