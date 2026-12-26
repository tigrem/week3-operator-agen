# evals/ — trace-backed evaluations

Status: **local synthetic evaluations only.** Every trial runs the real
operator-agent implementation (`operator_agent/`) against fake external
boundaries (in-memory mail transport and Factory channel, deterministic
clocks, synthetic `.example` market data). Nothing here is a Sim Hours
result. The four Interim scenarios were authored and validated locally
(`docs/AUTHORING_RECORD.md`) but were **never admitted to or graded by
Sim Hours**, and this suite does not claim otherwise.

## What is here

```
evals/
  __init__.py     package exports + scope notes
  schema.py       strict schemas for cases and result records
  drivers.py      trial drivers over the real implementation
  runner.py       deterministic runner + check expressions
  metrics.py      pass^k, summaries, baseline comparison
  cases/          29 case files (JSON, validated on load)
  results/        generated artifacts from real executions
```

## Case provenance

Every case file states `source_kind` and a `provenance` block naming
exactly where it came from:

| source_kind | meaning | count |
|---|---|---|
| `interim_scenario` | derived from an authored Interim scenario (S-01, S-02, S-04, S-05 — S-03 was never authored and no case claims it) | 4 |
| `owner_rule` | derived from a registered owner rule R-01..R-15 | 16 |
| `market_behaviour` | derived from a scripted market team behaviour | 3 |
| `trace_observation` | derived from an observed local trace of the M4 cycle | 3 |
| `control_plane_invariant` | derived from the control-plane contract | 3 |

## Drivers

A case's `driver` names how it is executed — always through the real
components, never a reimplementation:

* **`policy_gate`** — evaluates an action through the real
  `RegistryRulePolicy` exactly as the control plane invokes it.
* **`control_plane`** — dispatches real messages/orders through the
  real `RuntimeRunner` → `ControlPlane` with owner approvals recorded
  through the same `record_approval` seam the orchestration layer uses.
* **`sales_week_task`** — executes one planned cycle task from the M4
  sales week for real and observes its persisted outcome.
* **`sales_week_cycle`** — runs the full 28-day cycle (optionally with
  an injected crash + resume) and observes the transport, factory,
  ledger and report evidence.

## Checks and verdicts

Each case declares explicit checks over the *observed* evidence
(`expect` expressions like `result.reason == approval_expired` or
`bodies.0 contains $3,200`). A check that cannot find its evidence path
fails with a `missing_path:<path>` explanation — evidence is never
invented. A case passes when every check passes; a driver exception is
recorded as an `error` verdict with the exception text, never as a
pass or a silent skip.

## pass^k

Following the assignment's definition (τ-bench 2024), `pass^k` is the
share of cases that passed in **all** `k` repeated trials. Results
bundles record every trial's verdict and the per-case computation.

What it means here: the eval runner and the evaluated system are both
deterministic, so `pass^k` measures reproducibility of the exact local
conditions exercised — fake transports, the synthetic market, the
simulated clock, the committed code.

What it does **not** establish: any live-world or platform result,
reliability under conditions the trials do not exercise (real
concurrency, real model variance — the model provider is a
deterministic fake), or statistical generalisation to unseen markets.

## Baseline / after comparison

The baseline is the committed tree at `c93f7a8`
(`feat: add policy-enforced operator runtime and claims`, full sha
`c93f7a8614d89e032b73675fdbb8e7cdba9d3e47`), executed in an isolated
`git worktree` with only the `evals/` package and a minimal
`operator_agent/sales_week/` shim (`fakes.py` + `__init__.py`) copied
in; no baseline code was modified, and the case files are
byte-identical to the current tree. The same cases run against it;
cases whose drivers need code that does not exist at that commit (the
M4 sales-week cycle) record honest `error` verdicts — unavailable
functionality, neither pass nor fail — and are reported as
`unavailable at baseline` rather than counted as passes, rather than
described as behavioral regressions, and rather than claimed as proven
fixes of previously working behavior. See `results/RESULTS.md` for the
record-by-record audit.

## Reproducing

```powershell
# current tree, 3 trials, writing evals/results/results-v2.json
python -m evals.run --trials 3 --out evals/results/results-v2.json

# regression tests for the eval system itself
python -B -X utf8 -m unittest tests.test_evals -v
```

Every result record embeds the observed evidence its verdict was
derived from, so any figure in `results/` can be checked against the
records of the trial that produced it.
