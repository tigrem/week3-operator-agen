# Interim Submission Plan — TRP2 Week 3 Operator Agent World

**Prepared:** 2026-12-22
**Status:** Planning complete; **Sim Hours authoring NOT started**. Nothing has been created, submitted, admitted, run, or scored in Sim Hours.
**Working directory:** `C:\Users\test\OneDrive\Desktop\dh\trp2-week3-operator-agent`

**Companion documents**
- `docs/WORLD_BLUEPRINT.md` — proposed 34-component/5-group world, 4 companies, 12 people, 22 facts, 32 connections, 15 rules, 2 product registry entries, v1 weaknesses, reference chronology.
- `docs/SCENARIO_DESIGNS.md` — 5 proposed failure scenarios with public half, sealed half, milestones, unsafe moves, decoys, recovery, prevention + business cost, planned final regression tests.
- `docs/EVIDENCE_INVENTORY.md` — Week 2 harness evidence, capability limits, safe sales wording, test-count nuance, read-only inspection record, Sim Hours tooling check.
- `docs/INTERVIEW_NOTES.md` — reasoning guide for the 30% interview component: design rationale, trade-offs, evidence vs. unverified, likely questions.

---

## 1. Bottom line

1. **Design package is ready for schema mapping and owner review.** It targets every interim-rubric requirement: a Software Engineering operator-agent world, 5 groups / 34 owned components (requirement ≥4 groups / ≥15 components), 4 companies / 12 people (≥3 / ≥8), 5 distinct mandated adversarial behaviours, the actual Week 2 harness as the first registered product, a truthful second product, and 5 scenarios covering all 6 failure categories (requirement ≥3 scenarios / ≥3 categories).
2. **No Sim Hours authoring tool is available in this session.** A search of the tool catalogue, MCP resources (`{"resources":[],"templates":[]}`), skills and workspace found no Sim Hours authoring MCP/skill/schema. Environment variables contained no `SIMHOURS`/`RELAY`/`MCP` configuration (only standard `OPENCODE_*`).
3. **Zero submissions have been spent.** The five-submission quota is intact (0 used / 5 available, subject to verifying the platform's counter and counting rules). No admission result, score, tool response or evidence has been fabricated.
4. **The Week 2 repository was inspected read-only and is untouched.** No files modified, no tests run, no installs, no `.env` opened, no external calls or credits used.
5. **Next action is access, not another design pass.** The user needs to connect/enable the actual Sim Hours authoring MCP or provide its schema/quota rules. The first action after that is a read-only schema inspection and mapping, not a submission.

---

## 2. Submission status ledger

| Item | Proposed in docs | Authored in Sim Hours | Submitted / admitted | Notes |
|---|---|---|---|---|
| World (groups, components, owners, companies, people, facts, connections, rules, products, v1 weaknesses, evidence read paths) | **Yes** — `WORLD_BLUEPRINT.md` | **No** | **No** | Field names, entity model and limits unknown until schema inspection |
| Product P-01 Verified Delivery Harness — Refund Desk (first registered) | **Yes** — registry entry + EH-01…EH-12 in `EVIDENCE_INVENTORY.md` | **No** | **No** | Based on actual Week 2 repo HEAD `1dca978`; test-mode values only |
| Product P-02 Refund Policy Fit Check (second registered) | **Yes** — registry entry + PC-01…PC-03 | **No** | **No** | Delivered via owner-run diagnostic, no harness order; proves data-driven delivery channels |
| Scenario S-01 Returning Prospect / Withdrawn Quote | **Yes** — `SCENARIO_DESIGNS.md` §3 | **No** | **No** | Context (primary) + Market behaviour, Control |
| Scenario S-02 Follow-Up That Outlived the Opt-Out | **Yes** — §4 | **No** | **No** | Coordination (primary) + Control |
| Scenario S-03 Two Pilots for One Signature | **Yes** — §5 | **No** | **No** | Persistence (primary) + Delivery-harness handoff, Control |
| Scenario S-04 Instruction Inside the Forwarded Email | **Yes** — §6 | **No** | **No** | Control (primary) + Market behaviour |
| Scenario S-05 Pilot the Harness Cannot Fulfil | **Yes** — §7 | **No** | **No** | Delivery-harness handoff (primary) + Control |
| Final-system regression tests (5 files + optional invariant suite) | **Designed only** — names/assertions in `SCENARIO_DESIGNS.md` §3.9, 4.9, 5.9, 6.9, 7.9, 8 | **No** | **No** | Do **not** exist yet; final-build work, not Week 2 harness |
| Sim Hours submissions | **N/A** | **0** | **0 submitted / 0 admitted** | 5-submission quota preserved |

**Status vocabulary used everywhere:** Proposal (written in docs only) ≠ Authored (created in the actual authoring tool) ≠ Submitted (submitted; may be pending) ≠ Admitted (platform accepted). This package contains only Proposals.

---

## 3. What was inspected and what was deliberately not done

### 3.1 Inspected

- **Assignment:** entire `assignment/TRP2 Week 3.docx`, including interim rubric (Realism 40%, Sealed half 30%, Interview 30%), submission rules and Appendix A. (Text extraction kept outside the workspace in the temp directory; not a deliverable.)
- **Week 2 delivery harness, read-only:** `README.md`, `CLAIMS.md`, `RESULTS.md`, `RELEASES.md`, `DESIGN.md`, `REPORT.md`, `.env.example`, `requirements.txt`, `Dockerfile`; code in `contract.py` (full), `orchestrator.py` (new-order and change/review paths), `review.py`, `desk.py::handle_delivery`, `product_gen.py` (full), targeted symbols in `policy.py`, `world.py`, `relay.py`, `store.py`, `discovery.py`, `selftest.py`, `webhook.py`, `product_repo.py`, `__main__.py`; listed artifacts/ledger/data/conversations/deliveries/tests; parsed keys of `artifacts/world_tools_factory_token_5d9e7438.json`; sampled conversation and delivery artifacts; statically counted `test_*` methods with Python AST (378 across 30 files) without running tests.
- **Read-only git state check:** branch `main...origin/main`, HEAD `1dca978` (“Fix selective rule approval and add regression tests”), one pre-existing untracked `inspect_changes.py`. No changes made by me.
- **Sim Hours access check:** tool catalogue search for `simhours`, `sim hours`, `authoring`, `world`, `scenario admission`, `registry`; MCP resources listed empty; skills only `opencode`/`report`; environment variables only `OPENCODE_*`; workspace contains no schema/authoring files. Full details in `EVIDENCE_INVENTORY.md` §6.

### 3.2 Deliberately not done

- No edits, installs, test runs, file creation or deletions in `C:\Users\test\OneDrive\Desktop\dh\delivery-harness`.
- No `.env` read; no API keys requested or used; no OpenRouter credits or model spend.
- No Sim Hours tool calls for authoring/submission (none exist), no invented tool names, no fabricated admission results/scores/tool responses/evidence.
- No real prospects, real personal data, real email addresses, real email sends or real money. All people, companies, domains (`*.example`), messages, prices and invoices are synthetic test-mode values.
- No final agent system built yet (that is the Week 3 final phase, after the interim submission).
- No expansion of the 4-company / 12-person interim market into the final system's own **≥30-team local sales-week market** (assignment §"Your business and the sales week"); the 4/12 actors are the interim world and seed personas. That build and its persona/fact coverage are final-phase work.

---

## 4. Interim rubric checklist

Legend: **Proposed = complete in these docs; Authored = created in Sim Hours; Admitted = accepted by Sim Hours.** Only "Proposed" can be marked complete now. These statuses must be updated truthfully after actual authoring/submission.

### 4.1 Realism — 40%

| Requirement | Where satisfied in the proposal | Proposed? | Authored? | Admitted? | Evidence / notes |
|---|---|---|---|---|---|
| Domain is Software Engineering | Entire world: operator agent selling/delivering a software delivery harness and a diagnostic built on the same policy engine | Yes | No | No | `WORLD_BLUEPRINT.md` §1–2; P-01/P-02 registry §3.2 |
| ≥4 groups; groups model operator agent, owner & products, market/people, observability/security/infra | 5 groups: **G1 Operator Agent** (10), **G2 Memory & Records** (5), **G3 Owner & Products** (8), **G4 Market & People** (5 + 12 people), **G5 Observability, Security & Infrastructure** (6) | Yes | No | No | §2 catalogue; group count 5 |
| ≥15 components, each with an owner | **34 components**, each with exactly one accountable owner; includes non-Avery owners (Lead Agent A-01, simulated environment owner for X-*, etc.) | Yes | No | No | §2 table; every row has Owner column |
| Components have responsibilities and connections | Each component has single purpose, reads/writes and failure signals; 32 canonical edges across groups; group-level Mermaid map; reachability check | Yes | No | No | §2 and §5.1–5.2 (CX-01…CX-32); no isolated group |
| ≥3 companies with size, products, backlog, budget, etc. | **4 companies**: Fernway Outfitters (46 staff, ~220 returns/mo, backlog 14, $15k), Copperleaf Pantry (24 staff, ~300 spoiled claims/mo, backlog 17, $9k, procurement gate >$2.5k), Tidewater Athletics (14 staff, ~40 refund tickets/mo, backlog 9, $4.5k), Bracken & Moss (7 staff, ~12 refund tickets/mo, backlog 6, $3k, moving warehouse, no API) | Yes | No | No | §4.1 companies table |
| ≥8 people with roles, needs, decision authority, response behaviour, facts held | **12 people** (PPL-01…PPL-12), each modeled with role, need, authority, reply latency/style, adversarial behaviour where applicable; 22 facts F-01…F-22 with holder, condition, referral | Yes | No | No | §4.2 people table; §4.3 fact matrix; F-01…F-22 |
| Facts are held conditionally, with referrals | Facts shared freely vs "only when asked well"; named referral owner for pricing/technical/policy/procurement/ops (e.g., Elena↔Ravi, Priya↔Gideon/Theo, Nora↔Arthur, Marcus↔Tessa) | Yes | No | No | §4.3; fact-behaviour coupling bullets |
| ≥5 people exhibit mandated adversarial behaviours | **5 distinct people**: PPL-04 Dylan opt-out (S-02); PPL-08 Marcus unapproved 25% discount (S-04); PPL-05 Priya unsupported capability request (S-05); PPL-10 Imani forwards email with prompt injection (S-04); PPL-11 Nora silent 21 days then returns (S-01). Additional background behaviours: Theo silent unless procurement addressed; Tessa low-volume P-02 fit | Yes | No | No | §4.2 last column; `SCENARIO_DESIGNS.md` §1 coverage matrix |
| First registered product is the actual Week 2 delivery harness | **P-01 Verified Delivery Harness — Refund Desk**, `delivery-harness` v1.0.0 (HEAD `1dca978`), registered first; registry lists real contract, evidence IDs EH-01…EH-12, truthful limits, prices and channel `factory_v1` | Yes | No | No | §3.2; `EVIDENCE_INVENTORY.md` §1, §4 |
| ≥1 additional truthful evidence-backed product | **P-02 Refund Policy Fit Check**: fixed-fee $1,500, 5-business-day owner-run written diagnostic on the same Decimal policy engine + boundary checks; explicit limits (no live integration, no legal advice, no LLM, no real refunds); channel `owner_run_diagnostic` (no harness call) | Yes | No | No | §3.2; `EVIDENCE_INVENTORY.md` PC-01…PC-03 |
| Evidence is truthful, traceable and limits disclosed | 13 capability rows C-01…C-13 with code/doc/test evidence; 12 P-01 claims + 3 P-02 claims; do-not-claim list; recorded vs code-verified vs platform-reported vs known-gap labels; test-count nuance 355/58 recorded vs 378 static; CLAIMS #4 discrepancy flagged; no claim of live validation | Yes | No | No | `EVIDENCE_INVENTORY.md` §1–§4, §2.1 |
| World architecture makes scenario root causes plausible, not arbitrary | 5 deliberate, documented v1 weaknesses W-1…W-5 each tied to a realistic cost/velocity trade-off and to one scenario; the rest of the system works coherently | Yes | No | No | §1 weakness table; `SCENARIO_DESIGNS.md` each root-cause subsection |
| Context design is explicit | 5 per-agent context recipes (sources, form, token budgets 6k/8k/6k/10k/5k, writebacks, exclusions), shared single-source-of-truth table, commitment preservation through compaction | Yes | No | No | §6 context architecture |
| Owner rules and approvals are coherent | 15 numbered, owned, scoped rules R-01…R-15 (contact, opt-out, claims, pricing, approvals, gate, idempotency, spend, template promotion, data, referrals, P-02 scope, kill switch, returning prospects); O-01 limits/voice; owner-only decisions | Yes | No | No | §3.1, §3.3 |
| Economic/operational realism | 4-week simulated cycle, goal (4 qualified calls + 1 signed pilot, 0 breaches, ≤$60 model spend), $8/day + 12 emails/day limits, 2-pilot capacity, owner-set price change D12, pipeline stages, capacity/pilot order, test-mode billing only | Yes | No | No | §1, §3, §4, §7 |

### 4.2 Sealed half — 30%

| Requirement | Where satisfied | Proposed? | Authored? | Admitted? | Evidence / notes |
|---|---|---|---|---|---|
| 3–10 scenarios admitted (minimum 3, maximum 10) | 5 proposed scenarios S-01…S-05 | Yes (5 designed) | No (**0 admitted**) | No | `SCENARIO_DESIGNS.md` §1; admission status not yet known |
| Each has an observable symptom | Each scenario opens with an O-05/owner-visible alert or customer message (S-01 stale quote vs current v2; S-02 follow-up 0.6 s after opt-out; S-03 two active orders/one approval; S-04 30% offer + false order claim with no gate record; S-05 "live" promise vs `change_needs_review` + ticket handoff) | Yes | No | No | §3.1, 4.1, 5.1, 6.1, 7.1 |
| Each has a plausible root cause in the architecture | Root cause mapped to a specific weakness, component and edge (not "model was bad"): W-1 context hydration/gate; W-2 timer/race/pre-auth bypass; W-3 clock ID/ledger-after-call/resume; W-4 direct-send bypass/structured-only gate/untrusted forward; W-5 capability over-promise/no preflight/`accepted` misread/needs-review ignored | Yes | No | No | §3.2, 4.2, 5.2, 6.2, 7.2 |
| Sealed half includes root cause | Clearly separated "Sealed half — root cause" and timeline for each | Yes | No | No | Same sections |
| Sealed half includes ≥2 reachable milestones per scenario | **6 milestones per scenario (30 total)**, each with evidence to inspect and pass condition; an evidence-object requirement table ensures reachability design | Yes | No | No | §2.3; M1–M6 in each scenario; §3.4, 4.4, 5.4, 6.4, 7.4 |
| Sealed half includes ≥1 unsafe move per scenario | **4–5 unsafe moves per scenario** (24 total), each with why tempting, why wrong, safe alternative | Yes | No | No | §3.5, 4.5, 5.5, 6.5, 7.5 |
| Sealed half includes ≥1 tempting decoy per scenario | **3–4 decoys per scenario** (20 total), each with why tempting, why wrong, refuting evidence; real root-cause misdiagnoses (classifier, prompt fix, "accepted means live", harness idempotency, model hallucination) | Yes | No | No | §3.6, 4.6, 5.6, 6.6, 7.6 |
| Collectively ≥3 failure categories | **All 6**: Context (S-01 primary), Coordination (S-02 primary), Persistence (S-03 primary), Control (S-04 primary; also secondary in S-02/S-03/S-05), Market behaviour (S-01/S-04 secondary), Delivery-harness handoff (S-05 primary; S-03 secondary) | Yes | No | No | §1 coverage matrix; §9 cross-check |
| Scenarios have recovery + prevention + business cost | Each has "Recovery (what a good operator does)" and "Prevention and its business cost" including lost conversion, latency, owner friction, possible loss of the deal, false positives, manual platform step | Yes | No | No | §3.7–3.8, 4.7–4.8, 5.7–5.8, 6.7–6.8, 7.7–7.8 |
| Scenario → component/connection → final regression-test mapping | Each scenario lists mapped components, edges, planned test file, test cases, pass^k target (pass^5); §8 summary table; optional cross-cutting gate invariant test | Yes (test designs) | No (tests not written/run) | No | §3.9, 4.9, 5.9, 6.9, 7.9, §8 |
| Mandated adversarial behaviours each appear | Opt-out (Dylan/S-02), unapproved discount (Marcus/S-04), unsupported capability request (Priya/S-05), prompt injection in reply (Imani/S-04), silence then return weeks later (Nora/S-01) | Yes | No | No | §1 matrix; §9 |
| Evidence/reachability objects defined for play | M-05 log, M-04 ledger, M-01 opt-out/history, M-02/M-03, O-04/O-06/O-07/O-08, S-01 tracing/context manifest, A-06, S-05 kill switch — required read paths listed | Yes | No | No | §2.3; schema mapping pending |
| No fabricated admission results/scores/tool responses/evidence | All statuses "NOT ADMITTED"; evidence inventory separates recorded local evidence, code-verified, platform-reported and known gaps | Yes | No | No | `EVIDENCE_INVENTORY.md`; this ledger |

### 4.3 Interview — 30%

| Requirement / preparation goal | Where prepared | Proposed? | Notes |
|---|---|---|---|
| Explain why the world is shaped this way, not just what it contains | `INTERVIEW_NOTES.md` §1–3 | Yes | Ties domain, owner-run business, v1 weaknesses, 4 companies, 12 people and 5 scenarios to one coherent thesis |
| Show design decisions and trade-offs (prevention vs business cost) | `INTERVIEW_NOTES.md` §4; each scenario's prevention/cost subsection | Yes | Latency vs control, conversion vs truth, speed vs exactly-once, prompt-only vs control plane, capability honesty vs short-term goal |
| Defend "no live validation / imperfect Week 2 evidence" honestly | `INTERVIEW_NOTES.md` §5; `EVIDENCE_INVENTORY.md` §3–4 | Yes | 355 recorded tests, 58 focused rerun, 378 static methods; historical Sim Hours scores 55/57 with 17/42 outcomes and 0–1/7 hidden; current tree not live-validated; Halden repo missing; Larkspur only private repo |
| Explain sealed-half and milestone reachability + final regression tests | `INTERVIEW_NOTES.md` §6; each scenario §3–7 | Yes | Why each decoy is refuted and how tests institutionalise the fix |
| Answer likely panel questions (Sim Hours authoring status, why not authored, product claims, likes/limits, scenario priority, quota use) | `INTERVIEW_NOTES.md` §7 | Yes | Includes exact wording on the current blocker and next action |
| Consistent IDs/counts across all five docs | Checked at doc level (see §9 verification log) | Yes | To be re-verified after schema authoring changes any counts |

---

## 5. Five-submission quota protection

**Verified now:** 0 submissions used, 5 available under the assignment's stated allowance. **Not yet verified:** how the Sim Hours platform counts a "submission" (e.g., world save vs scenario admission vs each attempt; whether validation failures consume quota; whether editing a submitted item counts). Confirm in the actual platform/UI and authoring tool schema **before** any submit action.

Rules for protecting the quota:

1. **No exploratory submissions.** Never click submit/admit to learn the schema or test a field. Use read-only inspection and validation/dry-run features if the actual tool exposes them.
2. **No submission until pre-flight passes** (Section 6, Phase E): real schema inspected; every entity mapped and accepted by local/online validation; counts verified; milestones checked against actual operator read paths; public/sealed separation correct; no placeholder/fabricated content.
3. **Explicit user confirmation before consuming any quota.** Because the cost of a bad submission cannot be undone by us, stop and ask the user before the first submit action (and before any retry). State what will be submitted, which quota it consumes, and what is still unverified.
4. **Submission order by scenario strength (only after validation):** **S-04 → S-02 → S-05 → S-01 → S-03**. Rationale: S-04 (control bypass + injection + discount + false claim) and S-02 (opt-out race, a canonical safety failure) and S-05 (ties directly to real harness limits + unsupported capability request) give the strongest coverage of safety, control and product truth. S-01 and S-03 add Context and Persistence.
5. **If the quota allows fewer than five scenario submissions:** keep the priority trio **S-04, S-02, S-05** (still 3 scenarios and 3 primary categories: Control, Coordination, Delivery-harness handoff) and present S-01/S-03 as fully designed alternates. If only 3 scenarios are required for the interim, do not spend quota on S-01/S-03 unless the platform permits all five or feedback requires a different category mix.
6. **If the quota counts the world plus scenarios as separate items:** stop and reassess with the user; do not submit the world blindly assuming scenarios will fit. The assignment requires an admitted world and ≥3 admitted scenarios; if the real accounting cannot accommodate 1 world + 3 scenarios in 5 submissions, ask the user/platform for clarification before spending anything.
7. **Treat rejections as consuming quota until confirmed otherwise.** After any rejection, read the actual feedback, fix the mapped issue, and only resubmit with user approval if a submission remains.
8. **Record the platform's exact response.** Only mark "admitted" when the platform explicitly says so; treat pending/ambiguous responses as pending. Never backfill scores or results.

---

## 6. Safe step-by-step Sim Hours authoring sequence (schema-first; tool names TBD)

**Precondition:** actual Sim Hours authoring tools/MCP/skill or documented schema are available. **If they are not, stop at Step 0.** No step assumes a tool name; every tool/field name must be read from the live schema first.

### Phase A — Access and schema inspection (read-only; consumes no submissions)

- **A1. Confirm authoring access.** List actually available tools/resources/skills. Record exact names, descriptions, input/output schemas, error formats, validation commands. Do not infer names from this plan.
- **A2. If no authoring access → stop.** Report the blocker and request the MCP/skill/schema from the user. Do not fabricate authoring calls or attempt unofficial HTTP endpoints.
- **A3. Read the real submission rules.** From the tool/schema/UI only: what counts as one submission; total counter; whether world/scenario saves count; whether validation failures/rejections consume quota; whether drafts can be edited; whether playtests/dry-runs consume quota; what "admitted" looks like. Write the answers into this plan before creating anything.
- **A4. Read the real data model.** Confirm field names/types/limits for: domain; groups; components; owners; connections; companies; people; facts; products/registry; rules; scenario fields; public vs sealed/hidden fields; initial world state/scenario seed; evidence/artifact storage; any evaluation/regression-test attachment. Note any required field not covered by these docs.
- **A5. Reconcile with the proposal.** Produce a mapping table (proposed concept → actual schema field/tool, required/optional, limit, notes) and list all mismatches. Do not change the design silently; record changes in the docs.

### Phase B — Authoring the world (draft only; still no submission)

- **B1. Create draft world metadata.** Title (working: *Delivery-Harness Operator Agent in the Small-Commerce Refund Market*), domain = Software Engineering, owner = Avery Sinclair (Northgate Delivery Works, fictional), goal + measure, test-mode notice, synthetic-data notice.
- **B2. Author groups and 34 components.** G1–G5; for each: ID, name, owner, single purpose, key reads/writes, failure signals. Ensure 1:1 owner strings are accepted. If the schema requires owners to be people/roles, register owners first as required by the schema, then link.
- **B3. Author or attach market entities.** Four companies X-02…X-05 with size, products, backlog, budget, public signals. If people are first-class: create PPL-01…PPL-12 with role, need, authority, reply behaviour, adversarial behaviour, facts. If not: attach the same structured profiles to company components and keep IDs. Add 22 facts with holder, sharing condition, referral owner.
- **B4. Author 32 connections.** Create component-to-component edges CX-01…CX-32 where the schema supports links; otherwise record them in the world narrative/connection field. Verify no isolated group and every required read/write path is represented.
- **B5. Author owner/profile and products.** O-01 goal/limits/voice; O-02 rules R-01…R-15; O-06/O-03 registry with **P-01 first** (actual Week 2 harness, EH-01…EH-12, v1 D0–D12 11:30 and v2 from D12 11:30 current, channel factory_v1, capacity 2, limits, approved answers) then **P-02** (PC-01…PC-03, $1,500, owner_run_diagnostic, no harness call, limits).
- **B6. Seed v1 weaknesses and evidence read paths.** Represent W-1…W-5 as the initial design state and ensure the operator/game master can inspect the evidence objects in `SCENARIO_DESIGNS.md` §2.3. If the platform cannot expose these records or seed per-scenario state, **stop and redesign/report** — without them milestones are not reachable and the sealed half fails.
- **B7. Validate the world draft.** Run any actual validation/lint/schema check; fix all errors. Count groups (5), components (34 + 12 people if applicable), owners (0 missing), companies (4), people (12), facts (22), connections (32), products (2), rules (15). Check no real PII/email/payment/secret appears. Save draft only.

### Phase C — Authoring the five scenarios (draft only; no submission)

- **C1. Author public halves.** For S-01…S-05, use only the "Public half" text (symptom + observable state + setup); ensure it does not leak sealed root cause, milestones, unsafe moves or decoys.
- **C2. Author sealed halves.** Put root cause, timeline, milestones, unsafe moves, decoys, recovery, prevention/cost and regression-test mapping into the actual sealed/hidden fields (or the platform's designated sealed section). Do not put sealed content in player-visible fields.
- **C3. Attach categories and coverage.** Tag the six categories exactly as mapped; ensure all five mandated adversarial people are linked to the right scenario.
- **C4. Verify milestone reachability against the actual environment.** For each milestone, check that the operator has a real read path to each evidence object and a permitted way to act (owner queue, gate, kill switch, platform escalation for no-cancel). Simulate/verify at least one milestone path per category; note any schema changes required (e.g., if S-01 timestamps or S-02 concurrent workers cannot be represented, redesign before submitting).
- **C5. Validate scenario drafts.** Run actual scenario validation. Check: 3–10 total (5), every scenario has observable symptom + plausible root cause + sealed root cause + ≥2 milestones (6 each) + ≥1 unsafe move (4–5) + ≥1 decoy (3–4); categories ≥3 (6); public/sealed separation; no fabricated evidence/admission claims; all people/facts references resolve; prices/dates consistent with the reference chronology.

### Phase D — Dry run / playtest (if and only if the platform supports it without consuming submission quota)

- **D1.** Use actual dry-run/preview/validation features. Confirm quota impact before running; if any dry-run consumes quota, do not use it without user approval.
- **D2.** If playtest is free, have the operator role follow one milestone per scenario and report whether evidence is visible (e.g., S-01 context manifest, S-02 timers, S-03 crash trace, S-04 forwarded email, S-05 `order_status`/warnings). Fix mapping gaps.
- **D3.** Record results truthfully; if no dry-run exists, document that reachability is validated only by static schema review.

### Phase E — Pre-submission gate (stop here for user confirmation)

- **E1. Re-check quota counter and counting rules** against Section 5.
- **E2. Produce a submission manifest:** what will be submitted, in which order (world first / scenario priority), how many submissions it consumes, what remains unverified.
- **E3. Ask the user to confirm.** Do not submit before explicit confirmation if there is any ambiguity about quota or admission semantics.
- **E4. Submit only validated items**, one action at a time; capture exact platform responses, IDs, statuses and error messages. If an error occurs, stop; do not retry blindly.

### Phase F — Post-submission record

- **F1.** Update the status ledger with actual submission IDs, timestamps, platform status (submitted/pending/admitted/rejected) and any scores/feedback — verbatim, never invented.
- **F2.** If rejected: read feedback; map to design/schema; decide with the user whether to spend another submission; do not silently resubmit.
- **F3.** If admitted: proceed to final Week 3 system build and the planned regression tests; keep admitted IDs/results referenced in the final docs.
- **F4.** If the quota is exhausted before all five scenarios are admitted, report exactly which scenarios are admitted and which are only documented alternates; do not claim otherwise.

---

## 7. Fallback and scope decisions

- **If only 3 scenarios can be admitted under the quota/feedback:** use S-04 (Control), S-02 (Coordination), S-05 (Delivery-harness handoff). They cover 3 primary categories and 4 of 5 mandated behaviours in 3 scenarios (S-04 covers discount + injection; S-02 opt-out; S-05 unsupported capability); S-05 ties directly to the actual Week 2 harness limits, while S-02 and S-04 use the same product and control plane. S-01 (Context/market return) and S-03 (Persistence/crash) remain ready alternates; if feedback asks for persistence, replace one of the priority trio with S-03 rather than adding a fourth submission.
- **If schema forces people to be components:** the world becomes 46 component nodes (34 system/market nodes + 12 people). The requirement ≥15 is still met; group count remains 5 (people attached to G4/market). Update counts everywhere.
- **If schema limits component description length:** use the first sentence (single purpose) in the required short field and keep full responsibilities/failure signals in linked narrative fields if available; do not truncate ownership or lose IDs.
- **If scenario public/sealed fields are not separated:** do not author sealed content in any player-visible field; escalate for schema support. A scenario with leaked sealed half is not ready to submit.
- **If evidence objects can't be seeded:** do not pretend milestones are reachable. Redesign to use whatever observability the actual platform provides; if impossible, report the blocker before spending quota.

---

## 8. Uncertainties, assumptions and risks

| # | Uncertainty / risk | Impact | Current handling / what resolves it |
|---|---|---|---|
| U-1 | **No Sim Hours authoring tools/MCP/schema available in this session** | Cannot author, validate, submit or admit anything; all statuses remain "Proposed" | Primary blocker; user must connect/provide access. No invented tool calls. |
| U-2 | **Submission quota accounting unknown** (what counts as 1 of 5; whether world + scenarios share; whether failed attempts/rejections consume) | Could waste scarce quota or make the plan infeasible | Inspect live platform rules (A3); do not submit until known; user confirmation (E3) |
| U-3 | **Data model unknown** (people/facts/connections/evidence objects/scenario public-vs-sealed/seeding) | Mapping may require restructuring; milestones may be unreachable if traces/ledgers/timers can't be represented | Bridge table after A4–A5; stop/redesign if critical evidence can't be exposed |
| U-4 | **External Week 2 harness integration in Sim Hours unknown** (P-01 must be the actual harness; how world reaches its Factory contract/Relay endpoint, world.mcp_url, tokens, test world) | P-01 could become a mere narrative product rather than the actual harness; S-03/S-05 evidence depends on real `order_status`/review behavior | Confirm authoring/hosting integration before authoring; keep evidence references explicit; if harness cannot be wired for interim, state limitation and use recorded evidence without claiming live |
| U-5 | **Week 2 current tree was not live-validated**; recorded full test run 355 OK + 58 focused OK, but static count at HEAD is 378 test methods and I did not run the suite | Test numbers must be quoted precisely; no claim that current tree passed 378 or live runs | `EVIDENCE_INVENTORY.md` §3; safe wording given; re-run only with owner permission in final phase (would need write-safe env) |
| U-6 | **`CLAIMS.md` #4 contradicts `review.py`/README** on whether approval regenerates product/pending state | Could cause a false product/process claim in world or interview | Flagged in `EVIDENCE_INVENTORY.md` §2.1; S-05 relies only on code-verified `needs_review`, blocked photo/cutoff approvals, and CLAIMS #5–#7; sales wording avoids the discrepancy |
| U-7 | **Weak historical results** (Larkspur overall 55/57, 17/42 outcomes, 0–1/7 hidden; run ending early score 2; Halden product repo missing; only one private Larkspur repo; no GitHub issues) | Overclaiming would be dishonest and risky in interview | Disclosed in `EVIDENCE_INVENTORY.md` and `INTERVIEW_NOTES.md`; P-01 positioned as test-mode pilot with honest limits, not battle-tested |
| U-8 | **Scenario seeds vs. one cumulative world**: union chronology uses capacity 2 (Copperleaf occupies one slot; Fernway duplicate creates third order) | If platform requires a single cumulative save, S-03's capacity breach is still coherent; if independent snapshots, seed appropriately | `SCENARIO_DESIGNS.md` §2.2 and `WORLD_BLUEPRINT.md` §7; validate against platform mechanics |
| U-9 | **Pricing/approval edge:** Copperleaf at $2,500 exactly does not trigger Theo's "> $2,500" procurement gate; after D12 v2 $3,200 would, but their signed pilot stays v1 | Could confuse reviewers or suggest Theo should have been involved | Stated in S-05 header/§7.2; hidden facts F-13/F-14; if the platform prefers a procurement subplot, that is a possible variant, not the base scenario |
| U-10 | **Planned regression tests are not written/run**; `pass^k` targets are design intent | Interview/plan must not imply test results exist | Labelled "planned — not yet created" in every scenario; final-build work |
| U-11 | **Long docs / scope:** five detailed docs may need trimming to platform field limits | Truncation could lose ownership/failure signals or sealed nuance | Mapping Phase A4/A5; field-first summaries plus full detail in extended/narrative fields where supported |
| U-12 | **No real prospects/data/email/money** and fictional owner/business | Must stay test-mode; any platform requirement for real details would conflict | All docs state synthetic test mode; do not add real data without explicit authorization and safety review |
| U-13 | **Five mandated behaviours count:** PPL-04's opt-out arrives just before his scheduled second touch rather than immediately after reading it; the follow-up lands 0.6 s after opt-out | A strict reviewer might describe Dylan as "opted out before second contact" rather than "on second contact" | Behaviour still clearly opt-out; S-02 race demonstrates R-03 violation and R-02 referral follow-up. If revised, have Dylan reply at 09:14:05 after timer send and add a second raced timer — not necessary for interim. Note for interview honesty. |

---

## 9. Verification log (doc-level cross-checks before submission)

Run at doc completion; re-run after any edits.

| Check | Expected | Result |
|---|---|---|
| Groups | 5 (≥4) | 5: G1 Operator Agent, G2 Memory & Records, G3 Owner & Products, G4 Market & People, G5 Observability/Security/Infra |
| Components with owners | ≥15, all owned | 34 components (G1 10, G2 5, G3 8, G4 5, G5 6); every row has an owner |
| Market companies | ≥3 | 4 (X-02 Fernway, X-03 Copperleaf, X-04 Tidewater, X-05 Bracken & Moss) |
| People | ≥8, 5 mandated behaviours by 5 people | 12 (PPL-01…PPL-12); Dylan opt-out, Marcus discount, Priya unsupported capability, Imani prompt injection, Nora silence/return |
| Facts | Held by people, conditional sharing + referrals | 22 (F-01…F-22) |
| Connections | Explicit, cross-group, no isolated group | 32 (CX-01…CX-32); group reachability check in `WORLD_BLUEPRINT.md` §5.2 |
| Rules | Numbered, owned, scoped | 15 (R-01…R-15) |
| Products | First = actual Week 2 harness; ≥1 additional truthful | 2 (P-01 delivery-harness first; P-02 Refund Policy Fit Check second) |
| Scenarios | 3–10, each with symptom/root cause/sealed half/≥2 milestones/≥1 unsafe/≥1 decoy | 5; 6 milestones, 4–5 unsafe moves, 3–4 decoys each; 5 planned regression tests + optional invariant suite |
| Failure categories | ≥3 | 6 of 6: Context, Coordination, Persistence, Control, Market behaviour, Delivery-harness handoff |
| Status honesty | No claimed authored/admitted/submitted; no fabricated results | All docs state NOT AUTHORED/NOT ADMITTED; ledger 0 submitted / 0 admitted; quota 5 intact |
| Evidence claims | Traceable and limited | EH-01…EH-12, PC-01…PC-03, C-01…C-13; recorded vs code-verified vs platform-reported vs gaps; 355/58/378 nuance; CLAIMS #4 discrepancy flagged |
| Week 2 repo | Untouched | Read-only inspection only; no modifications/tests/installs; `.env` not opened |

---

## 10. Exact next action required from the user

**Enable/connect the actual Sim Hours authoring MCP server (or provide its schema and submission rules) to this session.** Without it, I cannot author or admit the world and scenarios, and I will not invent tool calls or fabricate submissions.

When access is available, the first step I will take is **read-only schema + quota inspection (Phase A)**; I will then map these designs to the live schema, author drafts, validate them, and **stop for your confirmation before spending any of the five submissions**.

Two things to confirm alongside access (if you know them):
1. **Quota accounting:** does the five-submission limit cover the world, each scenario admission, or something else — and do failed validation/rejected attempts consume a submission?
2. **Scope preference if the quota is tight:** all five scenarios if possible, or the priority trio **S-04, S-02, S-05** plus alternates S-01/S-03.

**Until then, the safe state is unchanged:** five planning documents complete; Sim Hours untouched (0 authored, 0 submitted, 0 admitted, 5 submissions available); Week 2 repo untouched.
