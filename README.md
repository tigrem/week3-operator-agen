# TRP2 Week 3 Operator Agent

This repository contains the operator agent system for the TRP2 Week 3
assignment, together with the evidence its owner asked for: the registry
entries, the simulated market, the `traces/` and `memory/` evidence
exports, the `evals/` result bundles, and the nine root documents
(`README.md`, `OFFER.md`, `RULES.md`, `ARCHITECTURE.md`, `CONTEXT.md`,
`FAILURES.md`, `RESULTS.md`, `AUTONOMY.md`, `CLAIMS.md`).

## Layout

| Path | What is in it |
| --- | --- |
| `registries/` | Schemas and entries for the owner (`owners/`), the products (`products/`) and the agents (`agents/`), plus context recipes and product evidence references. |
| `market/` | The simulated market (`market.json`, 32 synthetic teams), the cycle definition (`cycle.json`) and the owner's simulation script (`owner_script.json`). |
| `operator_agent/` | The implementation: control plane, runtime runner and providers, policy gate, registry loader, claims store, memory store, context assembler, workflow/checkpoint store, sales-week runner and scheduler. |
| `traces/` | JSON/JSONL export of the controlled sales-week cycle, produced from the run's SQLite state; `traces/manifest.json` is the provenance manifest. |
| `memory/` | End-of-week memory snapshots (`end-of-week-1..4.json`) plus full memory records and audit. |
| `evals/` | Local synthetic evaluation system: 29 case files, drivers, runner and the saved result bundles (`evals/results/results-current.json`, `evals/results/baseline-c93f7a8.json`). |
| `docs/` | Planning and contract documents from the earlier steps. |

## How to start and run

Requirements: Python 3.14, `langgraph==1.3.6`,
`langgraph-checkpoint-sqlite==3.2.0`, `pyyaml==6.0.4`.

Run the test suite (unit, regression and eval-system tests):

```powershell
python -B -X utf8 -m unittest discover -s tests -t .
```

Run the sales week (one full 28-day synthetic cycle) from a scratch state
directory:

```python
from pathlib import Path
from operator_agent.sales_week import SalesWeekRunner

runner = SalesWeekRunner(state_dir=Path("state"))
runner.prepare()
report = runner.run()
runner.close()
```

Run the local synthetic evaluations (29 cases, three trials each):

```powershell
python -m evals.run --trials 3 --out evals/results/results-v2.json
```

### Operator agent worker

The operator agent is a Relay long-poll worker over the Sim Hours relay
transport. Configuration is read at startup from the process
environment: `OPERATOR_STATE_DIR` (required), optional
`OPERATOR_REGISTRY_ROOT`, `OPERATOR_OWNER_ID`, `OPERATOR_WORKER_ID`,
`OPERATOR_WAIT_S`, `OPERATOR_ERROR_BACKOFF_S`, `OPERATOR_IDLE_DELAY_S`
and `OPERATOR_RECOVER_ON_START`; the Relay endpoint comes from
`SIMHOURS_RELAY_URL` and `SIMHOURS_RELAY_KEY`. CLI overrides
`--state-dir`, `--registry-root`, `--owner-id` and `--worker-id` are
also available.

```powershell
$env:OPERATOR_STATE_DIR = "state"
$env:SIMHOURS_RELAY_URL = "https://simhours.10academy.org/api/mcp/relay"
$env:SIMHOURS_RELAY_KEY = "<relay key shown at endpoint registration>"
python -B -X utf8 -m operator_agent
```

The worker wires the validated registry, policy gate, control plane,
runtime runner, workflow/claims/memory stores, an inbound webhook event
store and the Relay client/worker, then recovers interrupted local
work before polling. Webhook inbox items are persisted and deduplicated
with conflict detection; `call` and `health` items are only handled
through a schema-verified operator contract adapter. Because the
authoritative `operator@1.0.0` input/output schemas are not available in
this repository, those items fail closed with
`contract_schema_unavailable` / `health_schema_unavailable` until a
verified adapter is installed. A provisional, fail-closed
application-level implementation of the candidate `operator@1.0.0`
guide lives in `operator_agent/operator_contract_adapter.py`
(`OperatorContractAdapter`). It can be supplied explicitly via the
existing `contract_adapter` wiring parameter, or installed by setting
`OPERATOR_CONTRACT_ADAPTER=true` in the environment (default: not
installed, fail-closed). When installed by the application it is wired to
the same `RuntimeRunner`, `SalesWeekRunner`, `ControlPlane` and registry
the worker uses: `start_session` opens a durable runtime session and
prepares the sales week, `tick` advances the sales week, `mail.received`
and explicit runtime requests execute through `RuntimeRunner`, `status`
reads the session lifecycle, and `stop` returns an integer `open_actions`,
closes the runtime session and engages the control-plane kill switch.
There is no world MCP client in this repository, so `start_session`
validates the required world URL and expiry without contacting the world.
`world.operator_token` is optional: if it is supplied it is validated and
redacted, and it is never persisted. It is not a claim of live contract
compatibility. SIGINT/SIGTERM request graceful shutdown.

## Framework and models

- Orchestration uses LangGraph with durable SQLite checkpoints
  (`operator_agent/orchestration/`, `langgraph-checkpoint-sqlite`).
- The model provider is not a real gateway: agent registry records bind
  the model as `test-unassigned` / `no-model-bound`, and the runtime uses
  deterministic fake providers (`operator_agent/runtime/providers.py`).
  There is no real model call, no real message and no real money in this
  repository.
- All external boundaries (mail, Factory channel) are fakes; all data is
  synthetic `.example` test data.

## Credit

Code reused from the Week 2 delivery harness (evidence referenced by the
product claims `EH-*` in `registries/products/delivery-harness.json`
and `traces/claims.jsonl`). Published techniques and libraries (LangGraph,
LangChain context-engineering references, pass^k definition from
I- Bench 2024) are credited here; the parts written for this week are
marked as own work.

## Scope

Everything here is a local synthetic execution. No Sim Hours access,
admission or grading has occurred. Nothing in this repository is a
Sim Hours result, and no real person, real message or real money is
involved. See `evals/README.md` for the distinction between unit tests,
local synthetic evaluations and external evaluation.
