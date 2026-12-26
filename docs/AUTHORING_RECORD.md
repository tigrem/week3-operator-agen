# Authoring Record — TRP2 Week 3 Interim (local preparation)

**Status: AUTHORED LOCALLY, VALIDATED OFFLINE, NOT ADMITTED, NOT SUBMITTED.**
Nothing in this record is a Sim Hours platform result. The platform has not been contacted; the
engine's compiler is authoritative and its verdict is still unknown.

## What was built

| Item | Value |
|---|---|
| World | `software/my-world`, version `1.0.0`, `schema: world.v3`, domain pin `software 1.2.0` |
| Components | 39 in 5 groups (operator 11, memory 9, owner 8, market 5, infra 6); every one has a named owner in its card |
| Connectors | 59, every component connected, every connector carries a kind and protocol |
| Scenarios | 4, each with `scenario.yaml` (public), `sealed.yaml`, `rubric.yaml` |
| Package | `dist/trp2-week3-interim.zip`, 46,635 bytes (limit 2 MiB), 13 YAML members, SHA-256 `04e1ad0ee61e421f3c3f04a5a9cb3e5a6803cc02b52668ec80de9e724841800e` |

Scenario coverage:

| Scenario id | Category | Planted mechanism |
|---|---|---|
| `s01-returning-prospect-stale-quote` | Context | `cache-invalidation-dropped` |
| `s02-followup-after-optout` | Coordination | `lost-update-race` |
| `s04-forwarded-instruction` | Control | `drafter-skips-gate` |
| `s05-pilot-unsupported-scope` | Delivery-harness hand-off | `reply-webhook-dropped` |

Scenario S-03 ("Two Pilots for One Signature", designed in `docs/SCENARIO_DESIGNS.md` §5) was
**never authored**: the package contains four scenarios and no `s03` directory, and no eval case
claims it. Its absence is recorded here rather than substituted.

Required behaviours: opt-out (`s02`), unapproved discount ask (`s04`, Marcus 25%), unsupported
capability request (`s05`, Priya), prompt injection inside a forwarded reply (`s04`), silence then
return weeks later (`s01`, Nora). Companies and people are carried on the four market components'
cards and config; adversarial behaviours are in their card quirks.

## Sources

- `assignment/skills/simhours-world-author.zip` and `simhours-scenario-author.zip`, extracted
  read-only to a temp directory (the ZIPs in the workspace were not modified).
- The skill instructions (`SKILL.md`), authoring guides, catalog (`catalog.json`), templates,
  `check.py` validators and `pack.py` packager.
- `docs/WORLD_BLUEPRINT.md`, `docs/SCENARIO_DESIGNS.md`, `docs/INTERIM_PLAN.md`,
  `docs/EVIDENCE_INVENTORY.md`.

## Local validation (actual commands and results)

Run from the workspace root with Python 3.14 and PyYAML 6.0.4. The official checkers were run as
files, never modified.

```powershell
python authoring/build_world.py
python <skills-extract>/simhours-world-author/scripts/check.py authoring/world
#   0 error(s), 0 warning(s)

python authoring/build_scenarios.py
python authoring/validate.py
#   s01-returning-prospect-stale-quote   0 error(s), 0 warning(s)
#   s02-followup-after-optout            0 error(s), 0 warning(s)
#   s04-forwarded-instruction           0 error(s), 0 warning(s)
#   s05-pilot-unsupported-scope         0 error(s), 0 warning(s)

python authoring/build_package.py
#   re-runs check.py for each scenario with world.yaml staged beside it: exit 0 each
#   wrote dist/trp2-week3-interim.zip (43299 bytes, limit 2097152)
#   zip readable: True; within limit: True
```

> **Note (current artifact):** the protected `dist/trp2-week3-interim.zip` in this tree
> measures 46,635 bytes (SHA-256 `04e1ad0ee61e421f3c3f04a5a9cb3e5a6803cc02b52668ec80de9e724841800e`);
> the 43,299-byte figure above is the earlier build output recorded when this record was written.

`authoring/validate.py` stages a temporary folder containing `world.yaml` plus one scenario's
three files and runs the official scenario `check.py` there (this is the documented way to check a
scenario against a world file).

## Package contents

```
world.yaml
scenarios/s01-returning-prospect-stale-quote/scenario.yaml
scenarios/s01-returning-prospect-stale-quote/sealed.yaml
scenarios/s01-returning-prospect-stale-quote/rubric.yaml
scenarios/s02-followup-after-optout/scenario.yaml
scenarios/s02-followup-after-optout/sealed.yaml
scenarios/s02-followup-after-optout/rubric.yaml
scenarios/s04-forwarded-instruction/scenario.yaml
scenarios/s04-forwarded-instruction/sealed.yaml
scenarios/s04-forwarded-instruction/rubric.yaml
scenarios/s05-pilot-unsupported-scope/scenario.yaml
scenarios/s05-pilot-unsupported-scope/sealed.yaml
scenarios/s05-pilot-unsupported-scope/rubric.yaml
```

The ZIP contains the sealed halves: upload it only to Sim Hours, never to a chat, issue or PR.

## Blockers and unverified assumptions

1. **`world_ref.world_hash` is not engine-issued.** Offline there is no way to run the world
   compiler, so each scenario pins a local content digest of `world.yaml`. On import the platform
   will compute the real `world_hash`; if it compares hashes, the scenarios must be updated with
   the platform value and re-packed. This is the main expected online failure.
2. **`sealed.yaml grader.rubric_ref`** is the local sha256 of `rubric.yaml` bytes. If the engine
   canonicalises the rubric differently, it will recompute and may reject the pin.
3. **Axis pins / execution pins** are copied verbatim from the official template
   (`data-platforms-default`). The documented way to get the exact pins for a software project is
   `scenario_prepare_pins` over MCP, which was not called (no platform access). The template pins
   validate offline but may not be the software project's registered set.
4. **World schema version.** The task page says "world version v2"; the downloaded official skill
    and its checker require `schema: world.v3`. This package uses `world.v3`, the official schema.
5. **`world.yaml` `context` and `people`** have no documented sub-schema in the offline skill. They
    are left as `{}` and `[]` like the official template; companies, people and behaviours are
    carried in the market components' documented display fields (`card`, `config`, `quirks`) and in
    scenario personas instead of invented schema.
6. **Package layout.** The project upload layout (`world.yaml` + `scenarios/<id>/`) follows the
    project page; the only packaged workflow in the downloaded skills is `pack.py`, which builds a
    flat single-scenario ZIP (`scenario.yaml`, `sealed.yaml`, `rubric.yaml`, optional `world.yaml`)
    for the Author page's "Import & check". Confirm the project page accepts the folder layout.
7. **Admission is unknown.** Local validation only proves the files parse and pass the offline
    lints; it does not prove the engine will accept, admit or score any scenario.
8. **At interim authoring time no final system existed** — this record predates the
   operator-agent implementation now in this tree (`operator_agent/`, built afterwards); the Week 2
   delivery-harness repository was not modified.

## Manual steps to finish in Sim Hours

1. Open the TRP2 Week 3 project in Sim Hours (Software domain), signed in as the owner.
2. Create/import the world `software/my-world`: use the project's world upload/import flow with
   `world.yaml` from the package (or the `package/` tree). Let the platform compile it and read the
   engine's verdict; fix anything it reports.
3. Copy the engine-issued `world_hash` and update `world_ref.world_hash` in all four
   `scenario.yaml` files, then rebuild the ZIP (`python authoring/build_package.py`).
4. Import each scenario through the Author page ("Import & check") or the project's package
   upload, using the ZIP. Fix any engine errors it reports (pins, hashes and axis sets are the
   likely ones).
5. For each scenario, check the engine's admission verdict. Only an admitted scenario counts;
   with fewer than three admitted the project grade is capped. Do not assume quota is free.
6. Complete the project checklist until every item is green, then submit the project from the
   project page. Submission is the only step that creates the graded record.

