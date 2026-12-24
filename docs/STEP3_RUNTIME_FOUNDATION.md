# Step 3 Runtime Foundation Notes

This note documents the Step 3 runtime slice only. Everything here is
test-mode code exercised with in-memory fakes. It does **not** run specialist
reasoning, call a model provider, contact real mail or Factory endpoints,
touch Sim Hours, run the four-week sales simulation, or prove end-to-end
delivery.

## Modules

| Module | Responsibility |
|---|---|
| `operator_agent/identifiers.py` | Canonical JSON, SHA-256 hashing, deterministic message idempotency key and order `order_id`/`run_id` from stable business fields. |
| `operator_agent/registry/schema.py` | Stdlib validator for the JSON-schema subset used by registry schemas. Unknown schema keywords are rejected. |
| `operator_agent/registry/loader.py` | Loads `owner`/`product`/`agent` entries, validates against schemas, applies cross-record and safety checks, exposes read-only `ValidatedRecord` mappings with per-entry and bundle version hashes. |
| `operator_agent/store.py` | SQLite control-plane store (`ledger`, `orders`, `policy_decisions`, `approvals`, `kill_switch`, `opt_outs`, `audit_events`), explicit `BEGIN IMMEDIATE` transactions, guarded ledger transitions. |
| `operator_agent/factory_adapter.py` | Thin Factory contract v1 wrapper around an injected channel: `describe` contract-version check, required order fields, sandbox URL check, response validation. |
| `operator_agent/control_plane.py` | `ControlPlane` seam from `docs/CONTROL_PLANE_CONTRACT.md` §8: opt-outs, approvals, mail dispatch, pilot/change order submission, status refresh, recovery, kill switch, ledger/audit reads. |
| `operator_agent/executor.py` | One product-agnostic `SharedExecutor.execute(product_id, capability, inputs)` path with a capability-handler table. Plans work only; performs no external side effect. |

## Registry layer

- **Approach:** stdlib JSON parsing and a small validator (`SchemaValidator`)
  supporting `type`, `required`, `properties`, `additionalProperties`,
  `enum`, `pattern`, `minLength`, `maxLength`, `minimum`, `maximum`,
  `items`, `minItems`, `maxItems`, `uniqueItems`, `format` (`date`,
  `date-time`) plus schema `title`/`description`/`$schema`. Registry folders
  must be `registries/schemas/`, `registries/owners/`, `registries/products/`
  and `registries/agents/`, each with JSON entries.
- **Entry validation:** unknown or missing fields are rejected (strict
  `additionalProperties: false`). Duplicate `id` values across files and
  duplicate nested ids (rules, capabilities, claims, price versions, tools)
  are rejected. Broken JSON, non-object entries and missing directories fail
  closed with `RegistryError` subclasses.
- **Cross-record rules:** product `owner_id`, owner rule scopes,
  objection-to-claim ids, `current_price_version`, concession approvers,
  agent `base` references (no unknown base, no cycle), exactly one active
  lead, at least three active specialists, distinct instruction templates,
  specialist tool sets and context source sets, template slots present in the
  template, and positive budget/context limits.
- **Safety checks:** `runtime_mode` must be `test`; owner email and
  `world.mcp_url` must be sandbox (`.example`/`.test`, no embedded
  credentials); credential-like keys (`api_key`, `password`, `secret`,
  `access_token`, …) and secret-looking values are rejected; agents must
  exclude `secrets` and `raw_traces` (specialists also `other_prospects`);
  direct un-gated side-effect tool names (`send_message`, `submit_order`,
  `raw_http`, …) are rejected; agent daily cost cap must not exceed the
  owner's `max_agent_daily_cost_usd`; product concurrent capacity must not
  exceed the owner's `max_active_engagements`; Factory-channel products must
  declare contract version `1` and operations `describe`, `submit_order`,
  `order_status`; `evals.version_gate` must be true; stand-in access without
  named people is rejected.
- **Version hashes:** each entry hash is SHA-256 over canonical JSON; the
  registry bundle hash covers all entry hashes. Loaded records are read-only
  detached copies. The executor trace includes the registry hash and product
  hash.
- **Validator limitations:** this is not a full JSON Schema implementation
  (no `$ref`, `allOf`/`anyOf`/`oneOf`, `if/then`, `patternProperties`,
  numeric `multipleOf`, YAML, or remote schema resolution). Cross-record
  rules are explicit Python code, not schema-encoded. The registry is
  loaded from local files with no hot reload, author UI or signatures.
  Agent `model` fields use `test-unassigned` placeholders because no model
  provider is bound in Step 3. The daily-cost check applies each active
  agent's cap against the minimum owner cap across loaded owners.

## Durable control plane

- SQLite file `control_plane.sqlite3` under `state_dir`; WAL mode,
  `synchronous=FULL`, foreign keys on, `BEGIN IMMEDIATE` per write. Each
  operation opens a fresh connection so a new `ControlPlane` or direct
  SQLite connection observes durable state.
- Ledger states: `intent`, `in_flight`, `confirmed`, `failed`, `uncertain`.
  `ALLOWED_TRANSITIONS` and SQL `WHERE state = ?` guards reject invalid or
  concurrent transitions; `idempotency_key` and `order_id` are unique.
- **Dispatch order:** idempotency lookup → kill-switch check → policy
  evaluation (fail closed to `never` on exceptions, malformed responses or
  unknown tiers) → approval validation for `wait_for_approval` actions, and
  always for orders → final opt-out check for messages → durable `intent` →
  durable `in_flight` + attempt increment → external boundary call → explicit
  `confirmed`/`failed`/`uncertain` transition with audit events.
- **Approvals:** owner-only (`PermissionError` for non-owners, audited),
  bound to exact action, target, payload hash (request excluding
  `approval_id`), expiry checked at dispatch, consumed once by the logical
  idempotency key. Replaying a completed operation returns the stored result
  with `replayed=true`.
- **Kill switch:** owner-only engage/resume, durable, blocks messages and
  orders before policy/external calls. Resume does not execute previously
  blocked work. Recovery of an unknown-order retry is also suppressed while
  the switch is engaged (left `uncertain`).
- **Recovery:** `recover_in_flight()` scans `intent`/`in_flight` rows in
  creation order. A mail `in_flight` row becomes `uncertain` with
  `in_flight_unconfirmed`, `external_ref=null` and zero resends. An order
  `in_flight` row is reconciled with `order_status` first; a known order is
  marked `confirmed` with no extra `submit_order`; an unknown order gets one
  retry with the same deterministic `order_id`/`run_id`.
- **Factory semantics:** `describe` must confirm contract version `1`;
  `accepted:false` becomes `failed`/`factory_rejected` with no status poll;
  `accepted:true` records submission confirmation only, then `order_status`
  is persisted; `live` is true only when the observed order state is `live`.
  `deploying`/`stage=change_needs_review` and `failed` order states keep
  `live=false`. `refresh_order_status` calls only `order_status`.

## Shared executor

- `SharedExecutor(registry).execute(product_id, capability, inputs)` resolves
  the product, rejects unknown/non-live products and unsupported
  capabilities, then dispatches to a handler registered by capability name.
- `delivery-harness` capabilities `pilot_order` and `change_order` use the
  same Factory-plan handler; `policy-fit-check` capability `diagnostic_plan`
  uses the owner-run diagnostic handler. The same executor instance plans
  both products; a third Factory product can be added by registry config
  alone. Tests also statically check that `executor.py` contains no product
  id branches.
- Results are plans only (`status="planned"`). Creating a plan is **not**
  dispatching a message, submitting an order, delivering a product or
  running an agent. Execution through the control plane is a separate
  explicit call.

## Evidence map (tests)

- `tests/test_control_plane_safety.py` — the 17 Step 2 safety tests (Tests
  A–E) unchanged in behavior; only the docstring and the open helper were
  updated so they assert directly against the implemented `ControlPlane`.
- `tests/test_registry.py` — default registry structure, schema rejection of
  unknown/missing fields, duplicate ids, invalid references, unsafe
  configuration, read-only entries and hash stability.
- `tests/test_executor.py` — one executor for both products, third product
  by config, unknown product/unsupported capability/non-live rejection,
  channel mismatch rejection, no product-id branching.
- `tests/test_step3_runtime.py` — fail-closed policy variants, owner-only
  approvals/kill switch, idempotency payload conflict, transport
  rejection/exception/malformed outcomes, fresh SQLite connection
  persistence, invalid state transitions, append-only opt-outs, order
  approval requirements/expiry/mismatch, sandbox validation, change-order
  fields, contract-version mismatch, unknown-order retry rejection,
  kill-switch recovery suppression, status refresh, Factory adapter unit
  checks.

## Not done in Step 3

- No model gateway, agent prompts executed by a model, context assembler,
  token/cost accounting, or specialist reasoning loop (Phase 6 remainder).
- No checkpoint/step trace store, trigger handlers, scheduler, heartbeat or
  multi-worker leases (Phase 4). Recovery here is the control-plane seam
  only.
- No policy rule-expression engine: the control plane accepts an injected
  policy evaluator and only enforces the tier response. Owner rule text and
  registry versions are data in this slice, not a live rule engine.
- No mail receipt query/reconciliation; `in_flight` mail is conservatively
  `uncertain` and never auto-resent.
- No scoped memory store, claim checker, owner edit propagation, market
  simulation, evals or weekly artifacts (Phases 7–10).
- No concurrency/load test across processes and no live Factory/mail/Sim
  Hours validation.
