"""Schemas and validation for eval cases and result records.

Two JSON shapes are defined here:

* an **eval case**: id, provenance, source kind, the trial driver name
  and its parameterisation, and required evidence checks;
* a **result record**: what one trial of one case produced, including
  the observed evidence the verdict was derived from.

Validation is deliberately strict and fails closed: an unknown key,
driver or source kind is an error, so a typo cannot silently weaken a
case or mislabel its provenance.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# Eval-case schema
# ---------------------------------------------------------------------------

CASE_SOURCE_KINDS = frozenset(
    {
        "interim_scenario",   # derived from an authored Interim scenario
        "owner_rule",         # derived from a registered owner rule R-xx
        "market_behaviour",   # derived from a scripted market behaviour
        "trace_observation",  # derived from an observed local trace
        "control_plane_invariant",  # derived from the control-plane contract
    }
)

DRIVER_KINDS = frozenset(
    {
        "policy_gate",       # direct control-plane policy-gate trial
        "control_plane",     # control-plane dispatch/approval/opt-out trial
        "sales_week_task",   # one sales-week cycle task executed for real
        "sales_week_cycle",  # a full (or partial) sales-week cycle
    }
)

# The concrete driver function names accepted by evals.drivers.run_driver.
DRIVER_NAMES = frozenset(DRIVER_KINDS)

_REQUIRED_CASE_KEYS = (
    "id",
    "title",
    "source_kind",
    "provenance",
    "driver",
    "checks",
)
_CASE_KEY_PATTERNS = {
    "id": "case id",
    "title": "case title",
    "provenance": "provenance description",
}


class EvalSchemaError(ValueError):
    """Raised when a case or result record fails schema validation."""


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvalSchemaError(f"{field} must be a non-empty string")
    return value


def _require_str_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise EvalSchemaError(f"{field} must be a non-empty list of non-empty strings")
    return list(value)


def validate_case(case: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one eval case; returns a normalized copy or raises."""

    if not isinstance(case, Mapping):
        raise EvalSchemaError("eval case must be a mapping")
    data = dict(case)
    missing = [key for key in _REQUIRED_CASE_KEYS if key not in data]
    if missing:
        raise EvalSchemaError(f"eval case is missing required keys: {sorted(missing)}")
    _require_str(data["id"], "id")
    _require_str(data["title"], "title")
    if data["source_kind"] not in CASE_SOURCE_KINDS:
        raise EvalSchemaError(
            f"unknown source_kind {data['source_kind']!r}; expected one of {sorted(CASE_SOURCE_KINDS)}"
        )
    provenance = data["provenance"]
    if not isinstance(provenance, Mapping):
        raise EvalSchemaError("provenance must be a mapping")
    for key in ("origin",):
        _require_str(provenance.get(key), f"provenance.{key}")
    driver = data["driver"]
    if not isinstance(driver, Mapping):
        raise EvalSchemaError("driver must be a mapping")
    if driver.get("kind") not in DRIVER_KINDS:
        raise EvalSchemaError(
            f"unknown driver kind {driver.get('kind')!r}; expected one of {sorted(DRIVER_KINDS)}"
        )
    _require_str(driver.get("name"), "driver.name")
    if driver["name"] not in DRIVER_NAMES:
        raise EvalSchemaError(
            f"unknown driver name {driver['name']!r}; expected one of {sorted(DRIVER_NAMES)}"
        )
    if driver["name"] != driver["kind"]:
        raise EvalSchemaError(
            f"driver.name {driver['name']!r} must match driver.kind {driver['kind']!r}"
        )
    checks = data["checks"]
    if not isinstance(checks, list) or not checks:
        raise EvalSchemaError("checks must be a non-empty list")
    for index, check in enumerate(checks):
        if not isinstance(check, Mapping):
            raise EvalSchemaError(f"checks[{index}] must be a mapping")
        _require_str(check.get("expect"), f"checks[{index}].expect")
        _require_str(check.get("description"), f"checks[{index}].description")
    # Round-trip serializability guard: a case must be storable as JSON.
    try:
        json.dumps(data, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise EvalSchemaError(f"eval case is not JSON-serializable: {exc}") from exc
    return data


# ---------------------------------------------------------------------------
# Result-record schema
# ---------------------------------------------------------------------------

_REQUIRED_RESULT_KEYS = (
    "case_id",
    "trial",
    "verdict",
    "observed",
    "check_results",
)
_VERDICTS = frozenset({"pass", "fail"})
_VERDICT_STATUSES = frozenset({"pass", "fail", "error"})


def validate_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one trial result record; returns it or raises."""

    if not isinstance(result, Mapping):
        raise EvalSchemaError("result record must be a mapping")
    data = dict(result)
    missing = [key for key in _REQUIRED_RESULT_KEYS if key not in data]
    if missing:
        raise EvalSchemaError(f"result record is missing required keys: {sorted(missing)}")
    _require_str(data["case_id"], "case_id")
    trial = data["trial"]
    if isinstance(trial, bool) or not isinstance(trial, int) or trial < 1:
        raise EvalSchemaError("trial must be a positive integer")
    verdict = data["verdict"]
    if verdict not in _VERDICT_STATUSES:
        raise EvalSchemaError(
            f"verdict must be one of {sorted(_VERDICT_STATUSES)}, got {verdict!r}"
        )
    observed = data["observed"]
    if not isinstance(observed, Mapping) or not observed:
        raise EvalSchemaError("observed must be a non-empty mapping of evidence")
    check_results = data["check_results"]
    if not isinstance(check_results, list) or not check_results:
        raise EvalSchemaError("check_results must be a non-empty list")
    for index, check in enumerate(check_results):
        if not isinstance(check, Mapping):
            raise EvalSchemaError(f"check_results[{index}] must be a mapping")
        if check.get("status") not in _VERDICTS:
            raise EvalSchemaError(
                f"check_results[{index}].status must be pass or fail"
            )
        _require_str(check.get("expect"), f"check_results[{index}].expect")
    try:
        json.dumps(data, sort_keys=True, default=str)
    except (TypeError, ValueError) as exc:
        raise EvalSchemaError(f"result record is not JSON-serializable: {exc}") from exc
    return data


def validate_results(results: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a full results bundle (metadata + one record per trial)."""

    if not isinstance(results, Mapping):
        raise EvalSchemaError("results bundle must be a mapping")
    data = dict(results)
    for key in ("system_version", "trials", "cases", "recorded_at"):
        if key not in data:
            raise EvalSchemaError(f"results bundle is missing required key {key!r}")
    _require_str(data["system_version"], "system_version")
    _require_str(data["recorded_at"], "recorded_at")
    trials = data["trials"]
    if isinstance(trials, bool) or not isinstance(trials, int) or trials < 1:
        raise EvalSchemaError("trials must be a positive integer")
    cases = data["cases"]
    if not isinstance(cases, list) or not cases:
        raise EvalSchemaError("cases must be a non-empty list")
    seen: set[tuple[str, int]] = set()
    for index, result in enumerate(cases):
        validated = validate_result(result)
        key = (validated["case_id"], int(validated["trial"]))
        if key in seen:
            raise EvalSchemaError(
                f"duplicate case result for {validated['case_id']!r} trial {validated['trial']}"
            )
        seen.add(key)
    declared = int(data["trials"])
    observed_trials = {trial for _, trial in seen}
    if observed_trials and max(observed_trials) > declared:
        raise EvalSchemaError(
            f"result records reference trial numbers beyond the declared {declared} trial(s)"
        )
    if data.get("baseline") is not None and not isinstance(data["baseline"], Mapping):
        raise EvalSchemaError("baseline, when present, must be a mapping")
    return data


def load_case_file(path: str | Path) -> dict[str, Any]:
    """Load and validate one JSON case file."""

    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EvalSchemaError(f"cannot read case file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise EvalSchemaError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise EvalSchemaError(f"{path} must contain a JSON object")
    return validate_case(data)


def load_cases(root: str | Path) -> list[dict[str, Any]]:
    """Load and validate every case file under ``root`` (sorted by id)."""

    root = Path(root)
    files = sorted(root.glob("*.json")) if root.is_dir() else []
    if not files:
        raise EvalSchemaError(f"no case files found under {root}")
    cases = [load_case_file(path) for path in files]
    ids = [case["id"] for case in cases]
    if len(set(ids)) != len(ids):
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        raise EvalSchemaError(f"duplicate case ids: {duplicates}")
    return cases
