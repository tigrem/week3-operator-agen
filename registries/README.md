# Registries (Steps 3 and 4)

Data-only, test-mode registries loaded by `operator_agent.registry.load_registry()`.
Every JSON file is validated against its schema and then cross-checked by
the loader. Unknown fields, missing required fields, duplicates, broken
references and unsafe settings fail closed.

## Layout

```text
registries/
  schemas/   owner.schema.json, product.schema.json, agent.schema.json, context_recipe.schema.json
  owners/    owner-avery.json
  products/  delivery-harness.json, policy-fit-check.json
  agents/    lead.json, research.json, outreach.json, conversation.json, pilot-delivery.json
  recipes/   context recipes referenced by each agent (recipe-*.json)
```

## Load and inspect

```python
from operator_agent.registry import load_registry

registry = load_registry()               # default registries/ directory
# or: registry = load_registry(Path("/path/to/copied/registries"))
print(registry.version_hash)
product = registry.product("delivery-harness")
print(product.version_hash, product["delivery"]["channel"])
```

All returned mappings are detached copies; mutating them does not change the
loaded registry. Any validation problem raises a `RegistryError` subclass:
`SchemaValidationError`, `DuplicateIdentifierError`, `InvalidReferenceError`
or `UnsafeConfigurationError`.

## Adding an entry

1. Copy the closest existing entry into the right directory (one JSON object
   per file).
2. Give it a unique `id`, a semver `version` and a `lineage` entry.
3. Keep `runtime_mode`, delivery `mode` and all contacts/market URLs in
   sandbox test form (`.example` / `.test`, no credentials).
4. Run the loader and the tests:

```powershell
python -B -X utf8 -c "from operator_agent.registry import load_registry; print(load_registry().version_hash)"
python -B -X utf8 -m unittest discover -s tests -t . -v
```

## Example: second product by config only

`policy-fit-check` is a non-Factory product registered without executor code:

```json
{
  "id": "policy-fit-check",
  "version": "1.0.0",
  "status": "live",
  "owner_id": "owner-avery",
  "capabilities": ["diagnostic_plan"],
  "delivery": {
    "channel": "owner_run_diagnostic",
    "contract_version": "owner-checklist-v1",
    "operations": ["prepare_checklist", "owner_review"],
    "mode": "test"
  }
}
```

(Abbreviated: real entries must also include `name`, `summary`, `fit`,
`offer`, `claims`, `limits`, `capacity`, `objections` and `lineage` as
required by `schemas/product.schema.json`.)

The shared executor routes by the product's `capabilities` and handler
table, so both products run through the same `SharedExecutor.execute(...)`
path:

```python
from operator_agent.executor import SharedExecutor
from operator_agent.registry import load_registry

executor = SharedExecutor(load_registry())
executor.execute("delivery-harness", "pilot_order", {"pilot_id": "pilot-fernway"})
executor.execute("policy-fit-check", "diagnostic_plan", {"prospect_id": "person-elena"})
```

A Factory product must declare contract version `"1"` and all of
`describe`, `submit_order`, `order_status` in `delivery.operations`.

## Example: agent entry fields

Agents share one schema. A specialist entry sets `"role": "specialist"`,
`"base": "lead"`, a unique instruction template with its declared `slots`,
tools with policy tiers (`act`, `act_and_tell`, `wait_for_approval`,
`never`), bounded context sources, exclusions (at least `secrets`,
`raw_traces`; specialists also `other_prospects`), positive budgets, and
`evals.version_gate: true`. Direct side-effect tool names such as
`send_message` or `submit_order` are rejected: external effects must go
through the control plane.

## Limits

The validator implements only the JSON-schema subset listed in
`docs/STEP3_RUNTIME_FOUNDATION.md`. It is not a full JSON Schema engine and
does not load YAML or remote schemas. Cross-record rules are Python checks.
Agent `model` values are `test-unassigned` placeholders in Step 3; no model
provider is invoked.
