"""Trace-backed evaluation system for the TRP2 Week 3 operator agent.

The package builds eval cases from four sources, runs them against the
real implementation through the real control plane (fake external
boundaries only), and records versioned, reproducible results.

Scope and honesty
-----------------

* Every eval case states its provenance (which rule, market behaviour,
  interim scenario or trace it came from).
* Every verdict is derived from persisted records written by the real
  control plane, runtime, orchestration and sales-week stores during the
  trial — never from asserted expectations alone.
* These are **local synthetic evaluations only**. Nothing here is a Sim
  Hours result; the interim scenarios were authored and validated
  locally but never admitted to or graded by Sim Hours.
* ``pass^k`` is computed from repeated trials of this local runner only.
  It measures the share of cases that passed in all ``k`` repeated local
  trials. It does **not** establish live-world reliability, generalisation
  to unseen markets, or any platform result.
"""

from .runner import EvalRunner, TrialResult, CaseResult
from .metrics import pass_at_k, summarize_trials
from .schema import validate_case, validate_results

__all__ = [
    "EvalRunner",
    "TrialResult",
    "CaseResult",
    "pass_at_k",
    "summarize_trials",
    "validate_case",
    "validate_results",
]
