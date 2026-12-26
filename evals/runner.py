"""Deterministic eval runner: cases -> trials -> persisted results.

One *trial* of one case runs the case's driver in a fresh temporary
state directory, collects the observed evidence mapping from persisted
records, then evaluates each declared check against that evidence.

Checks are small, explicit expressions so results stay auditable:

* ``expect`` is a dotted path into the observed evidence mapping
  (``result.status``, ``ledger.0.state``, ``sent_count``), optionally
  followed by `` == value``, `` != value``, `` in [a, b]``,
  `` not_in [a, b]``, `` >= n``, `` <= n``, `` contains x`` or
  `` is_empty``;
* a check passes when the resolved value satisfies the expression;
* a missing path fails with an explicit ``missing_path`` explanation,
  never silently.

The runner records the observed evidence (or the failure explanation)
for every check, so every verdict is traceable to a value produced by
the real implementation during the trial.
"""

from __future__ import annotations

import json
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .drivers import run_driver
from .schema import validate_case

# ---------------------------------------------------------------------------
# Check expression evaluation
# ---------------------------------------------------------------------------

_COMPARISON = re.compile(
    r"^(?P<path>[A-Za-z0-9_.\-]+)"
    r"(?:\s*(?P<op>==|!=|>=|<=|in|not_in|contains|not_contains|is_empty)\s*(?P<value>.*))?$"
)
_VALUE_OPERATORS = frozenset({"==", "!=", ">=", "<=", "in", "not_in", "contains", "not_contains"})


def resolve_path(observed: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    """Resolve a dotted path against the observed evidence mapping.

    Integer path segments index into lists. Returns
    ``(found, value)``; ``found`` is False when any segment is missing.
    """

    current: Any = observed
    for segment in path.split("."):
        if isinstance(current, Mapping):
            if segment not in current:
                return False, None
            current = current[segment]
        elif isinstance(current, (list, tuple)) and segment.lstrip("-").isdigit():
            index = int(segment)
            if index < 0 or index >= len(current):
                return False, None
            current = current[index]
        else:
            return False, None
    return True, current


def _parse_literal(value_text: str) -> Any:
    text = value_text.strip()
    if text == "true":
        return True
    if text == "false":
        return False
    if text == "null":
        return None
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [part.strip() for part in inner.split(",")]
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        return text[1:-1]
    if text.startswith("'") and text.endswith("'") and len(text) >= 2:
        return text[1:-1]
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def evaluate_check(expect: str, observed: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate one check expression against observed evidence."""

    match = _COMPARISON.match(expect.strip())
    if match is None:
        return {
            "status": "fail",
            "expect": expect,
            "explanation": "check expression did not parse",
        }
    path = match.group("path")
    operator = match.group("op")
    raw_value = match.group("value")
    if operator in _VALUE_OPERATORS and (raw_value is None or not raw_value.strip()):
        return {
            "status": "fail",
            "expect": expect,
            "explanation": f"operator {operator!r} requires a value",
        }
    found, value = resolve_path(observed, path)
    if not found:
        return {
            "status": "fail",
            "expect": expect,
            "explanation": f"missing_path:{path}",
            "observed_keys": sorted(str(key) for key in observed.keys()),
        }
    if operator is None:
        ok = bool(value)
        explanation = None if ok else f"path {path} resolved to a falsy value: {value!r}"
        return {"status": "pass" if ok else "fail", "expect": expect, "observed": value,
                "explanation": explanation}
    if operator in ("==", "!="):
        expected = _parse_literal(raw_value)
        if operator == "==":
            ok = value == expected
            explanation = (
                None if ok else f"{path} observed {value!r}, expected {expected!r}"
            )
        else:
            ok = value != expected
            explanation = (
                None if ok else f"{path} observed {value!r}, expected it to differ from {expected!r}"
            )
        return {"status": "pass" if ok else "fail", "expect": expect, "observed": value,
                "explanation": explanation}
    if operator in (">=", "<="):
        threshold = _parse_literal(raw_value)
        try:
            if operator == ">=":
                ok = value >= threshold
            else:
                ok = value <= threshold
        except TypeError:
            ok = False
            explanation = f"{path} observed {value!r}, not comparable with {threshold!r}"
            return {"status": "fail", "expect": expect, "observed": value,
                    "explanation": explanation}
        explanation = (
            None if ok else f"{path} observed {value!r}, expected {operator} {threshold!r}"
        )
        return {"status": "pass" if ok else "fail", "expect": expect, "observed": value,
                "explanation": explanation}
    if operator == "in":
        options = _parse_literal(raw_value)
        if not isinstance(options, list):
            options = [options]
        ok = value in options
        explanation = (
            None if ok else f"{path} observed {value!r}, expected one of {options!r}"
        )
        return {"status": "pass" if ok else "fail", "expect": expect, "observed": value,
                "explanation": explanation}
    if operator == "not_in":
        options = _parse_literal(raw_value)
        if not isinstance(options, list):
            options = [options]
        ok = value not in options
        explanation = (
            None if ok else f"{path} observed {value!r}, expected none of {options!r}"
        )
        return {"status": "pass" if ok else "fail", "expect": expect, "observed": value,
                "explanation": explanation}
    if operator == "contains":
        needle = _parse_literal(raw_value)
        try:
            ok = needle in value
        except TypeError:
            ok = False
        explanation = (
            None if ok else f"{path} observed {value!r}, expected it to contain {needle!r}"
        )
        return {"status": "pass" if ok else "fail", "expect": expect, "observed": value,
                "explanation": explanation}
    if operator == "not_contains":
        needle = _parse_literal(raw_value)
        try:
            ok = needle not in value
        except TypeError:
            ok = False
        explanation = (
            None if ok else f"{path} observed {value!r}, expected it not to contain {needle!r}"
        )
        return {"status": "pass" if ok else "fail", "expect": expect, "observed": value,
                "explanation": explanation}
    if operator == "is_empty":
        ok = isinstance(value, (list, tuple, dict, str)) and len(value) == 0
        explanation = (
            None if ok else f"{path} observed {value!r}, expected empty"
        )
        return {"status": "pass" if ok else "fail", "expect": expect, "observed": value,
                "explanation": explanation}
    return {"status": "fail", "expect": expect, "explanation": f"unknown operator {operator!r}"}


# ---------------------------------------------------------------------------
# Trial execution
# ---------------------------------------------------------------------------


@dataclass
class CheckOutcome:
    expect: str
    description: str
    status: str
    observed: Any = None
    explanation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "expect": self.expect,
            "description": self.description,
            "status": self.status,
            "observed": self.observed,
            "explanation": self.explanation,
        }


@dataclass
class CaseResult:
    case_id: str
    trial: int
    verdict: str
    observed: dict[str, Any]
    check_results: list[CheckOutcome]
    duration_ms: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "trial": self.trial,
            "verdict": self.verdict,
            "observed": self.observed,
            "check_results": [check.to_dict() for check in self.check_results],
            "duration_ms": self.duration_ms,
            "error": self.error,
        }


@dataclass
class TrialResult:
    system_version: str
    trial: int
    results: list[CaseResult] = field(default_factory=list)
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "system_version": self.system_version,
            "trial": self.trial,
            "duration_ms": self.duration_ms,
            "results": [result.to_dict() for result in self.results],
        }


class EvalRunner:
    """Runs validated eval cases and records traceable results."""

    def __init__(
        self,
        *,
        system_version: str,
        cases: Sequence[Mapping[str, Any]] | None = None,
        case_root: str | Path | None = None,
        results_dir: str | Path | None = None,
    ) -> None:
        self.system_version = system_version
        if cases is not None:
            self.cases = [validate_case(case) for case in cases]
        elif case_root is not None:
            from .schema import load_cases

            self.cases = load_cases(case_root)
        else:
            raise ValueError("provide either cases= or case_root=")
        self.results_dir = Path(results_dir) if results_dir is not None else None

    # ------------------------------------------------------------- trials

    def run_trial(self, trial: int, *, cases: Sequence[Mapping[str, Any]] | None = None) -> TrialResult:
        """Run one trial of every case (or a provided subset)."""

        selected = list(cases) if cases is not None else self.cases
        started = time.perf_counter()
        results: list[CaseResult] = []
        for case in selected:
            results.append(self._run_case(case, trial))
        duration_ms = (time.perf_counter() - started) * 1000.0
        return TrialResult(
            system_version=self.system_version,
            trial=trial,
            results=results,
            duration_ms=duration_ms,
        )

    def run_trials(self, k: int, *, cases: Sequence[Mapping[str, Any]] | None = None) -> list[TrialResult]:
        """Run ``k`` trials of every case."""

        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise ValueError("k must be a positive integer")
        return [self.run_trial(trial, cases=cases) for trial in range(1, k + 1)]

    # -------------------------------------------------------------- cases

    def _run_case(self, case: Mapping[str, Any], trial: int) -> CaseResult:
        case_id = case["id"]
        driver_spec = case["driver"]
        driver_name = driver_spec["name"]
        params = dict(driver_spec.get("params") or {})
        with tempfile.TemporaryDirectory(prefix=f"eval-{case_id}-") as state_dir:
            started = time.perf_counter()
            try:
                observed = run_driver(driver_name, params, state_dir)
                error = None
            except Exception as exc:  # noqa: BLE001 - recorded honestly
                observed = {"error": f"{type(exc).__name__}: {exc}"}
                error = f"{type(exc).__name__}: {exc}"
            duration_ms = (time.perf_counter() - started) * 1000.0
            checks: list[CheckOutcome] = []
            for check in case["checks"]:
                outcome = evaluate_check(check["expect"], observed)
                checks.append(
                    CheckOutcome(
                        expect=check["expect"],
                        description=check.get("description", ""),
                        status=outcome["status"],
                        observed=outcome.get("observed"),
                        explanation=outcome.get("explanation"),
                    )
                )
            if error is not None:
                verdict = "error"
            elif all(check.status == "pass" for check in checks):
                verdict = "pass"
            else:
                verdict = "fail"
        return CaseResult(
            case_id=case_id,
            trial=trial,
            verdict=verdict,
            observed=observed,
            check_results=checks,
            duration_ms=duration_ms,
            error=error,
        )

    # ------------------------------------------------------------ reports

    def write_results(
        self,
        trials: Sequence[TrialResult],
        *,
        output_path: str | Path,
        baseline: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a results bundle with metadata and per-trial records."""

        from .metrics import compare_baseline, pass_at_k

        if not trials:
            raise ValueError("no trials to record")
        records: list[dict[str, Any]] = []
        for trial in trials:
            for result in trial.results:
                records.append(result.to_dict())
        k = len(trials)
        pass_k = pass_at_k(records, k)
        comparison = compare_baseline(baseline, pass_k)
        bundle = {
            "system_version": self.system_version,
            "trials": k,
            "recorded_at": _now_iso(),
            "cases": records,
            "pass^k": pass_k,
            "baseline_comparison": comparison,
            "scope_note": (
                "Local synthetic evaluations only. Fake external boundaries, "
                "deterministic clocks and a synthetic market; not a Sim Hours "
                "result and not a live-world reliability estimate."
            ),
        }
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(bundle, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        return bundle


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
