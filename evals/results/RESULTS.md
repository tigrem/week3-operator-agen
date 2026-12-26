# Eval results — local synthetic runs only

Everything in this directory was produced by running the real
implementation locally with fake external boundaries. **No result here
is a Sim Hours result.** The interim scenarios were authored and
validated locally (`docs/AUTHORING_RECORD.md`) and were never admitted
to or graded by Sim Hours.

## Artifacts

| File | What it is |
|---|---|
| `baseline-c93f7a8.json` | Baseline execution: the same 29 eval cases run 3 times (87 records) against the committed tree at `c93f7a8614d89e032b73675fdbb8e7cdba9d3e47`, executed in an isolated `git worktree` (`git worktree add --detach <tmp> c93f7a8…`; `git rev-parse HEAD` re-verified as exactly that sha after the run). The only additions to that tree were this `evals/` package (all 29 case files byte-identical to the current tree) and a minimal `operator_agent/sales_week/` shim containing only `fakes.py` + `__init__.py` — no baseline code was modified. Bundle `system_version` label: `baseline-c93f7a8`. |
| `results-current.json` | The same 29 cases run 3 times (87 records) against the current working tree (M4 sales-week runner present), with the baseline comparison embedded. Bundle `system_version`: `c93f7a8614d89e032b73675fdbb8e7cdba9d3e47`. |

Both bundles were audited record-by-record during the M5 checkpoint:
87 records each, 29 unique cases, exactly one record per
(case, trial) with trial numbers 1–3, every check carrying its
`expect`/`observed`/`status`/`description`, and every `pass^k`
recomputed from the records themselves — 18/29 → 0.6207 (baseline),
29/29 → 1.0000 (current) — matching the stored values under the
documented 4-decimal rounding in `evals/metrics.py`. No rerun was
needed during the final validation; both bundles are complete.

## Baseline execution details (actual observations)

- 18 control-plane/policy-gate cases pass at the baseline: that
  machinery (policy gate, approvals, opt-outs, kill switch,
  idempotency, sandbox validation) is complete at `c93f7a8`.
- 11 cycle/scenario-task cases record honest `error` verdicts (33
  records = 11 cases × 3 trials): `ImportError: cannot import name
  'SalesWeekRunner' from 'operator_agent.sales_week'` — the M4 runner
  does not exist at that commit. These are **unavailable
  functionality, not demonstrated behavioral regressions and not
  proven fixes**: the behavior was never implemented at baseline, so
  nothing regressed from a working state and nothing was repaired in
  previously-passing behavior. They are recorded as `error` (neither
  pass nor fail) in the baseline bundle and are not counted as passes;
  in `results-current.json`'s `baseline_comparison` they appear under
  `changed` as `false → true` only because their baseline contribution
  to `pass^k` was false. `regressions` is empty, and the audit
  re-verified that no case passed at baseline and fails now.
- Baseline pass^k (3 trials): **0.6207** (18/29).

## Unit tests vs local synthetic simulation vs external evaluation

| Layer | What it is | Where |
|---|---|---|
| Unit / regression tests | `python -B -X utf8 -W ignore -m unittest discover -s tests -t .` — the codebase test suite, including the 31 tests of `tests/test_evals.py` that regression-test the eval system itself (schema, checks, metrics, repeatability, missing-evidence handling) | local, no network |
| Local synthetic simulation | `evals/` trials: the real `operator_agent/` implementation executed against fake transports, a deterministic clock, and synthetic `.example` market data | the JSON bundles in this directory |
| External evaluation | **None has occurred.** No Sim Hours access, admission, or grading; nothing in this directory is an external or platform result | — |

## What pass^k means here

`pass^k` is the share of cases that passed in all 3 repeated trials
(τ-bench 2024 definition). Both the runner and the evaluated system are
deterministic, so this measures reproducibility of the exact local
conditions exercised (fake transports, the synthetic market, the
simulated clock). It does **not** establish any live-world or platform
result, reliability under unexercised conditions (real concurrency,
real model variance — the model provider is a deterministic fake), or
statistical generalisation to unseen markets.

## Interim scenarios: before/after

| Scenario | Case id | Baseline (c93f7a8) | Current (working tree) |
|---|---|---|---|
| S-01 returning prospect / stale quote | `s01-returning-prospect-stale-quote` | unavailable at baseline (`error`: no cycle runner at that commit) | pass 3/3 trials |
| S-02 follow-up after opt-out | `s02-followup-after-optout` | pass 3/3 trials (control-plane path alone) | pass 3/3 trials |
| S-04 forwarded instruction | `s04-forwarded-instruction` | unavailable at baseline (`error`) | pass 3/3 trials |
| S-05 pilot unsupported scope | `s05-pilot-unsupported-scope` | unavailable at baseline (`error`) | pass 3/3 trials |

Overall: pass^k **0.6207 → 1.0000**; `baseline_comparison` lists 11
`changed` entries (all `false → true`, all of them the
unavailable-at-baseline cases above plus the cycle/market cases) and 0
regressions.

S-03 was never authored as a scenario (see `docs/AUTHORING_RECORD.md`);
no case claims it, and its absence is recorded rather than substituted.

Every per-check verdict in both artifacts embeds the observed evidence
it was derived from (persisted ledger, policy-decision, audit, run-state
and transport records), so any figure can be checked against the trial
that produced it.
