"""CLI entry point for running the eval suite.

Usage (from the repository root):

    python -m evals.run --trials 3 --out evals/results/results-v2.json
    python -m evals.run --trials 3 --baseline evals/results/baseline.json --out evals/results/results-v2.json

``--baseline`` optionally points at a previously recorded baseline
bundle (as produced by the isolated baseline execution described in
evals/README.md); the output records the before/after comparison.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .metrics import compare_baseline
from .runner import EvalRunner
from .schema import load_cases

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_CASES = _REPO_ROOT / "evals" / "cases"


def _git_commit() -> str:
    import subprocess

    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            cwd=str(_REPO_ROOT),
        ).stdout.strip()
    except Exception:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the TRP2 eval suite")
    parser.add_argument("--trials", type=int, default=3, help="number of repeated trials (k)")
    parser.add_argument("--cases", type=Path, default=_DEFAULT_CASES, help="case directory")
    parser.add_argument("--out", type=Path, required=True, help="output results path")
    parser.add_argument("--baseline", type=Path, default=None, help="baseline results bundle")
    parser.add_argument(
        "--system-version",
        default=None,
        help="label for this system version (defaults to the git commit)",
    )
    args = parser.parse_args(argv)

    if args.trials < 1:
        parser.error("--trials must be >= 1")
    baseline = None
    if args.baseline is not None:
        baseline_doc = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        baseline = baseline_doc.get("pass^k")
        if baseline is None:
            parser.error("baseline bundle has no pass^k section")
    system_version = args.system_version or _git_commit()
    cases = load_cases(args.cases)
    runner = EvalRunner(system_version=system_version, cases=cases)
    trials = runner.run_trials(args.trials)
    bundle = runner.write_results(
        trials,
        output_path=args.out,
        baseline=baseline,
    )
    comparison = bundle["baseline_comparison"]
    summary = {
        "system_version": system_version,
        "trials": bundle["trials"],
        "cases": bundle["pass^k"]["cases"],
        "passed_in_all_trials": bundle["pass^k"]["passed_in_all_trials"],
        "pass^k": bundle["pass^k"]["pass^k"],
        "baseline_comparison_available": comparison["available"],
        "baseline_pass^k": comparison.get("baseline_pass^k"),
        "changed": comparison["changed"],
        "regressions": comparison["regressions"],
        "out": str(args.out),
    }
    print(json.dumps(summary, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
