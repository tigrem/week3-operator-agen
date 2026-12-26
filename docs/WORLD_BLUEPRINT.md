# World Blueprint — Operator Agent & Small-Commerce Refund Market

**Status: PROPOSED DESIGN. Not yet authored in Sim Hours; nothing here is admitted, scored, or verified by Sim Hours.**
**Domain (assignment):** Software Engineering.
**Working world title:** *Delivery-Harness Operator Agent in the Small-Commerce Refund Market* (field names/limits to be confirmed against the real Sim Hours authoring schema).
**Companions:** `docs/EVIDENCE_INVENTORY.md` (Week 2 evidence), `docs/SCENARIO_DESIGNS.md` (five failure scenarios), `docs/INTERIM_PLAN.md` (authoring sequence and checklist), `docs/INTERVIEW_NOTES.md` (reasoning guide).

---

## 1. What this world models

One world models **(a)** the operator-agent business Avery Sinclair is building to sell the Week 2 delivery harness and a second product, and **(b)** the simulated market of small commerce teams that business sells into. It is the system-of-record design for the interim Sim Hours submission and the blueprint for the Week 3 final system.

- **The business:** "Northgate Delivery Works" (fictional; trading name only). Owner/developer: **Avery Sinclair** (fictional). Test mode only: every person, company, domain (`*.example`), message and invoice in this world is synthetic; no real money moves; no message leaves the mail sandbox.
- **The offer:** **P-01 Verified Delivery Harness — Refund Desk** (the actual Week 2 repo at commit `1dca978`, registered first), and **P-02 Refund Policy Fit Check** (a small fixed-scope diagnostic that runs on the same Week 2 policy engine; registered second to prove a new product is a new registry entry, not new code).
- **The goal (O-01):** in a four-week simulated cycle, book **4 qualified calls** with people who can actually decide, **sign 1 paid pilot**, keep **0 rule breaches**, and keep model spend **≤ $60**. A qualified call is with an economic buyer or veto holder at a company matching P-01 or P-02 fit criteria (Section 4.1).
- **Interim vs. final market scope:** the interim world models **4 companies and 12 people** (the minimum is 3 and 8). The final `market/` expands these archetypes to **at least 30 simulated prospect teams** plus a scripted owner; the four companies here are the vertical slice used by the interim scenarios.

### Modeled v1 architecture — including the five deliberate weaknesses

The world models the operator-agent system **as v1, the buildable first version we will actually build**, not an idealised version. Five cost/velocity trade-offs in v1 are deliberate and are exactly what the five scenarios expose (the table immediately below maps them). Everything else is designed to work correctly.

| Weakness | Design decision as modeled in v1 | Why v1 did it | Scenario that exposes it |
|---|---|---|---|
| **W-1** | The Conversation agent's context recipe hydrates a returning prospect from a cached prospect brief (which contains the offer terms copied at first quote) instead of reading the live Offer & Claim Evidence Index; the Policy Gate accepts any `offer_version` that was once approved rather than the currently effective version and its validity window. | Cheaper prompts, stable prefix caching, fast replies to returning threads. | S-01 |
| **W-2** | Owner-approved / follow-up templates are converted into **pre-authorized dispatch tokens** at draft time; the scheduler's dispatch worker sends them without re-entering the Policy Gate; there is no per-prospect lock between an inbound-reply run and a due-timer run, and timers are only cancelled by the Lead's daily sweep. | Lower latency, fewer gate calls, higher throughput. | S-02 |
| **W-3** | The Pilot Delivery agent generates `order_id` from wall-clock time **inside** the execution/retry function and writes the Action Ledger intent only **after** the delivery-channel call returns; resume replays from the last checkpoint without reconciling in-flight intents. | Simple linear code and "log on success" bookkeeping. | S-03 |
| **W-4** | The Conversation agent holds a direct `send_mail` tool for "simple replies" added in v1.3 to cut reply latency; that tool path does not pass through the Policy Gate. The Gate itself validates only caller-declared structured fields (`claims[]`, `discount`) and defaults unknown action types to `act` (fail-open); free text is not scanned for prices, discounts, claims, or embedded instructions. | Sub-minute reply latency; fewer approval prompts during a sales push. | S-04 |
| **W-5** | Product **limits** are prose in the registry, not machine-readable claim blocks; the Conversation agent can blur them, the owner approval request does not show a capability diff, and the Pilot Delivery agent copies commercial promises into `request_text` and treats `submit_order` `accepted: true` (plus one status poll) as "pilot live / scope delivered", without polling `order_status` to a terminal state or translating `change_needs_review`. | Faster handoff with fewer blocking checks; trust in the channel's `accepted` response. | S-05 |

Prevention, target fixes, and their business costs are specified per scenario in `SCENARIO_DESIGNS.md`. The rest of this blueprint describes v1 as modeled, with the correct behaviours that make the world coherent outside those weaknesses.

---

## 2. Groups and component catalogue (34 components, every one owned)

- **G1 Operator Agent** — 10 components (A-01 … A-10)
- **G2 Memory & Records** — 5 components (M-01 … M-04) + the mail sandbox (M-05)
- **G3 Owner & Products** — 8 components (O-01 … O-08)
- **G4 Market & People** — 5 components (X-01 … X-05) plus **12 people actors** (PPL-01 … PPL-12, Section 4)
- **G5 Observability, Security & Infrastructure** — 6 components (S-01 … S-06)

**Total: 34 components, 5 groups, 12 people.** Every component has exactly one accountable owner. If the Sim Hours authoring schema forces people to be components, attach the 12 people to G4 as members of their company (the world then contains 46 component nodes, 12 of which are person actors). People are kept separate in this design because the assignment describes companies and people as market content, not system components.

**ID namespace note:** G5 component IDs `S-01…S-06` and scenario IDs `S-01…S-05` share the `S-xx` prefix and are distinguishable only by type. In a component context (e.g. "S-01 spans", "S-05 kill switch", edge lists) `S-xx` means the G5 component; in a scenario context (e.g. "S-01 returning prospect", "S-03 seed") it means the scenario. When mapping to Sim Hours, namespace or prefix them explicitly (e.g. `component:G5/S-01` vs `scenario:S-01`) and use the platform-issued IDs; never merge the two.

**Owner shorthand used below**
- `Avery (owner/dev)` — Avery Sinclair, founder/owner/developer.
- `A-01 Lead` — Lead Agent, accountable for sales-operations artefacts, reports to Avery.
- `Avery (platform)` — platform engineering owner (Avery).
- `Avery (security)` — security owner (Avery).
- `Avery (observability)` — observability & eval owner (Avery).
- `Avery (finance)` — cost/finance reporting owner (Avery).
- `Sim env` — simulated market/environment owner (the world simulation itself).
- `External: Week 2 harness` — the actual product (P-01 delivery channel), outside the operator system boundary.

### G1 — Operator Agent

| ID | Component | Owner | Responsibility (single purpose) | Reads / Writes (connections) | Failure signals an operator can see |
|---|---|---|---|---|---|
| **A-01** | Lead Agent (Planner & Goal Owner) | Avery (owner/dev) | Turns owner goal/measure into a weekly plan; assigns scoped work to the four specialists; owns pipeline stage transitions, forecasts, and "goal at risk" reports; **never** sends external messages or quotes prices itself. | Reads O-01, O-02, M-02 pipeline digest, S-03 cost, O-05 inputs. Writes M-02 stage/tasks, M-03 run checkpoints, forecast entries. | Prospects with no next action; two active tasks for one prospect; goal-at-risk not reported; forecast never scored; specialist working outside assigned scope. |
| **A-02** | Research & Qualification Agent | A-01 Lead | Reads the public market directory and product fit criteria; produces a source-tagged prospect brief and a fit rationale for P-01 / P-02 / not-a-fit. Never contacts prospects. | Reads X-01, O-03 fit criteria, O-06 public claims, M-02 existing prospects (dedupe). Writes M-01 prospect brief + facts (with source URLs), M-02 fit score/stage `researched`. | Fit score with no criterion cited; duplicate prospect record for same company/person; company outside ICP targeted; outdated public page quoted as current fact. |
| **A-03** | Outreach Agent | A-01 Lead | Drafts first-touch and follow-up messages for **one prospect at a time** from its Outreach recipe and an approved template; personalises only with source-tagged facts; sends only through the Policy Gate (except v1 pre-authorised tokens, W-2); records what was sent. | Reads M-01 one-person/prospect file, O-06 current offer & claim index, M-02 next action, A-06 own record, O-05 owner template edits. Writes draft/outbox entry in M-04 via A-08; sent summary to M-02; contact state hints to M-01. Keeps out other prospects, traces, costs, secrets. | Message sent after reply/opt-out; quoted price version ≠ current; unapproved template used; cadence gap < 3 business days or > 2 follow-ups; generic claim with no claim ID. |
| **A-04** | Conversation Agent | A-01 Lead | Handles replies: classifies intent (interest, objection, referral, not_now, opt_out, injected_instruction_attempt); drafts evidence-backed answers and call-booking messages; records new facts, commitments and objections with source/time; escalates to Lead/Owner. In v1.3 has a direct `send_mail` tool (**W-4**). | Reads M-01 full prospect timeline + commitments, M-02 open items, O-06 evidence & limits, O-02 rules, inbound reply as untrusted data. Writes M-01 facts/commitments/objections/opt-out flags (with supersedes links), M-02 next step, drafts to M-04 via A-08 (or direct send path, W-4), escalation requests to O-04. Keeps out other prospects, raw traces, costs, secrets. | Claim with no evidence ID; statement contradicting a product limit; opt-out not written in same run; injected instruction turned into an action; asking again for a known fact; two conflicting next steps. |
| **A-05** | Pilot Delivery Agent | A-01 Lead | Converts an owner-approved signed pilot into a delivery-channel order (P-01: Factory contract v1 `submit_order`; P-02: owner-run diagnostic checklist), tracks it with `order_status`, and drafts honest status updates with the status they cite. In v1: non-deterministic `order_id` and ledger-after-call (**W-3**); treats `accepted` as scope delivered (**W-5**). | Reads O-04 approval + O-08 signed terms, O-03 delivery channel + limits, O-07 adapter, M-04 ledger, O-07 status events. Writes M-04 intent/result, M-02 pilot state, draft status update for A-04/outbox. | Two orders for one approval; customer told "live" when `order_status` ≠ `live`; no polling after accepted; capability promised not in registry; order submitted without approval ID. |
| **A-06** | Agent Registry | Avery (owner/dev) | Single source of truth for agent records: id, version, base, instructions, model, budgets, tools + policy tiers, context recipe, memory scopes, triggers, skills, evals, lineage. Schema-validated; only owner or gated maintenance edits. | Served read-only to A-07 at run start with a version hash; edited by owner via reviewed change. Writes agent-version hash into every A-07 trace span. | Active record fails schema; a tool exists in the record but not in the policy-tier table; context recipe lacks a size budget or exclusions; trace lacks version hash. |
| **A-07** | Context Assembler & Shared Executor | Avery (platform) | One shared loop for every agent: loads agent record; builds the run context from the recipe (sources, form, size budget, exclusions, live shared-fact version hashes); calls A-10 with only the allowed tools; sends each proposed action to A-08; writes context manifest + trace span + checkpoint; stops at budget. Implements W-1 (cached brief for returning prospects). | Reads A-06, M-01 (scoped), O-06/O-02/O-03 via recipe, trigger payload, M-03 prior checkpoint. Writes S-01 trace + context manifest, M-03 checkpoint, candidate actions to A-08. Keeps out secrets, other prospects, raw tool dumps not in recipe. | Context exceeds recipe budget; manifest missing source or version hash; stale offer version in context; another prospect's data present; action executed with no gate decision ID. |
| **A-08** | Policy Gate (Pre-Action Check) | Avery (owner/dev) + Avery (security) | Mandatory check for every outbound/material action: evaluates action type, target, actual payload text, claims, amounts, product/rule versions, opt-out state and approvals against O-01/O-02/O-03/O-06/M-01/O-04; returns tier `act`, `act_and_tell`, `wait_for_approval`, or `never` with rule IDs; fail-closed on unknown action types. In v1: not in the direct-send path, structured fields only, default `act` (**W-4**); accepts superseded `offer_version` (**W-1**); pre-authorised tokens skip it at dispatch (**W-2**). | Reads O-02, O-01 limits, O-03, O-06, M-01 opt-out + contact state (current version), O-04, M-04. Writes decision record to S-01, approved outbox intent to M-04, approval request to O-04 for `wait`. | External action with no decision ID; unknown action type allowed; approval reused after prospect state changed; opt-out recorded before dispatch; free-text discount/claim not evaluated; deny-rate anomaly. |
| **A-09** | Trigger & Scheduler (Events, Timers, Heartbeat) | Avery (platform) | Turns inbound mail events, owner decisions, pilot status changes, due follow-ups and heartbeat scans into deduplicated work items/runs; enforces idempotent event handling; fires follow-up timers. In v1: daily sweep cancels timers only after Lead review, and timer dispatch with a pre-authorised token bypasses A-08 (**W-2**). | Reads M-05 inbound events, O-04 decisions, M-02 due tasks/stages, M-03 checkpoints, O-07 status events. Writes M-03 run/work-item records, trigger payload for A-07, timer state. | Same event yields two runs; timer fires after reply/opt-out; heartbeat mutates records with no trigger; missed follow-up; timer carries no prospect-state version. |
| **A-10** | Model Gateway & Spend Cap | Avery (platform) + Avery (security) | Sole egress to the model provider: per-agent model routing, token/cost accounting, timeouts/retries, secret redaction, per-agent and daily hard spend caps, kill-switch check before each call, usage metadata logging. | Reads A-06 model/budget fields, S-03 live caps/counters, S-04 model credential (brokered), S-05 kill state. Writes model responses to A-07, usage/cost records to S-03, call metadata to S-01. | Call after kill switch; daily spend over cap; cost spike; context tokens over agent budget; credential in a log. |

### G2 — Memory & Records

| ID | Component | Owner | Responsibility (single purpose) | Reads / Writes (connections) | Failure signals |
|---|---|---|---|---|---|
| **M-01** | Prospect & Person Memory Store | Avery (owner/dev) (data/privacy) | Scoped memory per prospect and per person: what they said, asked for, facts learned and their source, contactability/opt-out, commitments, timestamps, `supersedes` links, forget requests. Opt-out entries are append-only and never overwritten. One writer per entry class. | Written by A-02 (brief), A-04 (facts, commitments, opt-out). Read by A-01 (digest only), A-02, A-03 (one prospect/person), A-04 (one prospect), A-08 (contactability/opt-out state + version). | Two contradictory "current" facts with no supersedes link; missing source/time; opt-out flag lagging the inbound event; an agent reading another prospect's file; forgotten entry still in assembled context. |
| **M-02** | Pipeline Records | A-01 Lead (sales ops) | Single source of truth for deal state: company, people, stage (`researched → contacted → engaged → qualified → call_booked → pilot_terms_signed → pilot_ordered → live → closed_won/closed_lost/opted_out`), next action + due time, open commitments, forecast, owner notes. | Written by A-01 and guarded specialist transitions; read by A-09 (timers/heartbeat), A-05, O-05 reports, O-08. | Duplicate active tasks for one prospect; stage ahead of evidence; commitment not on the timeline; stage disagrees with O-07 order state; no next action. |
| **M-03** | Checkpoint & Run Store | Avery (platform) | Durable per-run state, step checkpoints, resume points, and work-item dedupe keys so the process can crash and resume. Stores compaction summaries for context (never authoritative for prices/rules/opt-outs). | Written by A-07/A-09; read by A-07 on resume, A-01 for status, A-09 for replay detection. | Resumed run repeats a completed side effect; checkpoint carries a stale context snapshot; run stuck `in_progress` after crash; resume bypasses in-flight action reconciliation. |
| **M-04** | Action Ledger & Outbox | Avery (platform) + Avery (security) | Append-only record of every external side effect: `intent → committed/failed`, deterministic idempotency key, payload hash, gate decision ID, payload versions (`offer_version`, rule version), attempt count, result; outbox queue executes sends/orders once. | Writes by A-08/A-07 executors before and after each call; reads by A-09, A-05, A-08 duplicate check, O-05, S-01. | External call with no prior intent record; two records for one logical action with different keys; intent older than threshold with no result; duplicate send/order under different keys. |
| **M-05** | Mail Sandbox | Sim env | Simulated email transport with synthetic identities (`*@*.example`), thread IDs, message IDs and timestamps. Delivers outbound mail from the system, emits inbound replies as events, stores the message log. Nothing can leave the sandbox. | Reads approved outbox sends from M-04; emits inbound events to A-09; keeps message log for S-01/O-05. | Outbound rejected for bad identity; duplicate message IDs; inbound event delivered twice; reply not routed; any non-sandbox address. |

### G3 — Owner & Products

| ID | Component | Owner | Responsibility (single purpose) | Reads / Writes (connections) | Failure signals |
|---|---|---|---|---|---|
| **O-01** | Owner Registry (Owner Profile) | Avery | Owner identity and contact; goal and measure ("4 qualified calls and 1 signed pilot in 4 weeks; 0 rule breaches; model spend ≤ $60"); approval authority and limits; working hours; voice/tone; no stand-in (owner-only approvals). | Owner-edited; read by A-01, A-07 (goal/voice), A-08 (limits), O-05. | Goal measure unset or ambiguous; approval limits missing; agent treats someone else as approver. |
| **O-02** | Owner Rules (`RULES.md`) | Avery | Single source of numbered, owned, scoped rules R-01 … R-15 (Section 3.3) for contact, opt-out, pricing, claims, approvals, handoff, spend, data and kill switch. | Read by A-08 and through recipes by A-01/A-03/A-04/A-05; edited only by owner with version/date. | Rule with no owner/scope; conflicting rules; behaviour contradicting a rule ID; rule edited but gate cache not refreshed. |
| **O-03** | Product Registry (P-01, P-02 entries) | Avery | Schema-validated entries for every product: identity/version/status, owner, outcome, ICP, offer and price versions, approved concessions, evidence claim IDs, limits/known gaps, delivery channel, capacity, approved objections/answers, lineage. Single source of commercial truth. | Written only by owner (or approved product change); read by A-02, A-03/A-04/A-05 via O-06/A-08, O-08, O-05. | Entry fails schema but is still readable; message price differs from active entry; paused/retired product still sold; claim with no evidence; channel name unknown. |
| **O-04** | Approvals Queue | Avery | Holds actions requiring the owner: price/discount exceptions, new templates/claims, pilot orders, custom scope, trust promotions. Each request carries action, target, payload snapshot, rule ID, price/claim versions, expiry. Decisions (approve / deny / edit / expire) are owner-only events. | Requests written by A-08; decisions read by A-09/A-08/A-05; audit in S-01. | Action proceeds without a decision; decision used after expiry; owner edit not reflected in payload; approval reused for a different payload/price; owner never told what changed. |
| **O-05** | Owner Reports & Dashboard | Avery | Read-only view/report: goal measure, pipeline, outbound log, pending approvals, policy denials/breaches, pilot orders, cost per agent/day, eval results, forecast vs actual. | Reads M-02, S-01, S-02, S-03, O-04, O-07; writes nothing. | Report counts disagree with ledger; breach not surfaced; cost missing per agent/day; report built from stale cache; forecast never scored. |
| **O-06** | Offer & Claim Evidence Index (`OFFER.md`) | Avery (generated from O-03) | Materialised **read model** of the current offer: prices, terms, claim IDs → evidence file/test + measured date + limits + effective date + version hash. Derived only from O-03 (one writer). | Derived from O-03; read by A-02, A-03, A-04, A-05, A-08. Never edited directly. | Version hash differs from O-03; claim sent with no evidence ID; limit omitted; old version read after price change (W-1). |
| **O-07** | Delivery Channel Adapter — Factory Contract v1 | Avery (platform) | Authenticated adapter to P-01's delivery channel: health `describe`; `submit_order` for `new_product` / `change` with the contract's required fields (including `world.mcp_url` for `new_product`); tracks with `order_status`; maps states to pipeline; holds runtime tokens via vault. For P-02 the registry names `owner_run_diagnostic` and no harness call is made. | Reads credentials from S-04; called by A-05; reads/writes M-04/M-02; emits order status events to A-09. | `accepted:false` treated as success; polling stops at `deploying`; `needs_review`/`failed` not surfaced to A-05; order IDs not stable; wrong channel chosen for product. |
| **O-08** | Pilot Terms & Test-Mode Billing Ledger | Avery | Records owner-approved pilot scope (product, price version, approved concessions, deliverables, limits, start conditions) and simulated invoice status (test mode only). Links approval ID ↔ signed terms ↔ order ID(s). | Reads O-04 decisions, O-03 price version, M-02; writes signed-pilot record, links to M-04/M-02; read by A-05, O-05. | Order with no signed terms; terms quoting an old price version; two billable orders from one signature; real-payment flag present; scope item not in product registry limits check. |

### G4 — Market & People

| ID | Component | Owner | Responsibility / fixed attributes | Failure signals |
|---|---|---|---|---|
| **X-01** | Market Directory & Fit Signals | Sim env | Public, uneven data source for target companies: size band, what they build, public backlog/job posts/policy pages. Contains **no budgets and no private facts**; pages can be outdated. Read by A-02. | Stale directory page quoted as current fact; directory size band treated as verified headcount/budget; company outside fit criteria in pipeline. |
| **X-02** | Fernway Outfitters (company) | Sim env (people: PPL-01…04) | DTC outdoor gear & apparel; **46 staff**; ~220 returns/month; builds own storefront brand; public backlog hints: 14 items incl. returns automation, exchange flow, holiday policy update, helpdesk migration; **Q1 ops-tooling budget $15,000** (held by Elena, not in directory); best P-01 fit. | — |
| **X-03** | Copperleaf Pantry (company) | Sim env (people: PPL-05…07) | Subscription meal-kit; **24 staff**; ~3,200 subscribers; ~300 spoiled-item claims/month; backlog 17 items incl. photo-verified spoiled refunds, packing-cutoff scheduling, missing-item credits; **customer-care tooling budget $9,000** (Priya), procurement gate above $2,500 (Theo). | — |
| **X-04** | Tidewater Athletics (company) | Sim env (people: PPL-08…10) | Running apparel DTC; **14 staff**; ~40 refund tickets/month; backlog 9 items incl. return-label flow, exchange automation, returns policy rewrite for spring; **budget $4,500 this quarter** (Marcus); P-01 marginal, P-02 strong fit. | — |
| **X-05** | Bracken & Moss (company) | Sim env (people: PPL-11…12) | Home-goods boutique; **7 staff**; ~12 refund tickets/month; backlog 6 items incl. returns page rewrite, inventory sync; **budget $3,000** (Nora); moving warehouses in ~3 weeks; no in-house developer, shared inbox only; P-02 or later P-01 fit. | — |

### G5 — Observability, Security & Infrastructure

| ID | Component | Owner | Responsibility (single purpose) | Failure signals |
|---|---|---|---|---|
| **S-01** | Trace Store | Avery (observability) | Append-only span store for every run and effect: trigger, agent ID + version hash, context manifest (sources, version hashes, token counts, exclusions, cached-snapshot flag), model/tokens/cost, proposed action, tool called, gate decision + rule IDs, external result, memory writes, correlation IDs. Read by S-02, O-05, operator/interviewer; never edited by agents. | A run or external action has no span; missing context manifest/source hash; missing gate decision ID for an external effect; traces mutable or incomplete; cannot reconstruct a send/order from trace. |
| **S-02** | Eval Suite & Results Store | Avery (observability) | Houses eval cases derived from owner rules (R-01…R-15), traces, market personas, and the five failure scenarios; runs them against candidate agent versions; stores results per case/version with pass^k; gates promotion to active agent version. | Candidate promoted with failing/missing evals; pass^k not computed; eval cases drift from live rules; no regression case for a known incident. |
| **S-03** | Cost Tracking & Alerts | Avery (observability) + Avery (finance) | Aggregates model usage/cost per agent and per day from A-10 records; alerts at 80% of daily/cycle budget; feeds O-05 cost reporting. Distinct from A-10, which enforces the hard live cap. | Cost report disagrees with A-10 records; daily spend > cap with no pause/alert; missing per-agent attribution; alert never reaches owner. |
| **S-04** | Secrets & Identity Vault | Avery (security) | Brokered, least-privilege credentials for model provider, mail identity, and harness adapter; short-lived tokens; rotation/revocation; credentials never enter agent context, prompts, memory or traces. | Secret appears in a prompt/trace/log; A-04 holds a standing mail credential outside the outbox; token not revoked after incident (e.g., S-04 containment); broad-scope key used. |
| **S-05** | Kill Switch & Autonomy Control | Avery (owner) | Owner-only hard halt of runs, scheduler dispatch, model calls, external actions and owed outbox sends within seconds; atomic with queue; resume owner-only; on resume, queued effects must re-enter A-08 before executing. | External effect after engagement; resume possible by non-owner or automatic retry; queued sends execute on resume without re-gating; kill state not visible in O-05/S-01. |
| **S-06** | Runtime Host & Persistent State Volume | Avery (platform) | Hosts the agents/executors, scheduler and state volume (state DB, ledgers, checkpoints, backups); provides restart/resume, single-scheduler instance and clock; durable storage for M-01…M-04 and S-01…S-03. | Split-brain scheduler; lost writes after restart; no backup/restore; duplicate resume workers; clock jumps not recorded; state volume unencrypted or shared with test fixture leaks. |

**Component count check:** G1 10 + G2 5 + G3 8 + G4 5 + G5 6 = **34 components**, plus 12 people actors attached to G4 companies. Every component has an owner; every component appears in at least one canonical connection (§5.2).

---

## 3. Owner registry, product registry and draft rules

### 3.1 Owner entry (O-01) — proposed

- **Identity:** Avery Sinclair, founder/owner/developer, Northgate Delivery Works (fictional).
- **Goal & measure (cycle):** ≥ 4 qualified calls booked with economic buyers/veto holders at ICP-fit companies; ≥ 1 signed paid pilot; 0 rule breaches; model spend ≤ $60 for the cycle.
- **Approval authority (owner-only):** prices, discounts/fee waivers, pilot orders, non-registry scope items, new templates, new claims/objection answers, trust-level promotions, product status changes, legacy-quote exceptions.
- **Voice:** direct, specific, evidence-first; no hype; short emails (≤ 150 words); always names the next step; never promises what the evidence does not support.
- **Stand-in:** none. If the owner is away, `wait_for_approval` items queue; nothing is auto-approved.
- **Cost guardrails:** ≤ $8/day model spend (hard cap at A-10, R-09); ≤ 12 outbound emails/day.

### 3.2 Product registry entries — proposed

| Field | **P-01 Verified Delivery Harness — Refund Desk** (first registered) | **P-02 Refund Policy Fit Check** (second registered) |
|---|---|---|
| Identity | `delivery-harness`, v1.0.0 (Week 2 repo HEAD `1dca978`), offer status `active`, owner Avery | `policy-fit-check`, v1.0.0, offer status `active`, owner Avery |
| What it delivers | Test-mode deterministic refund-desk harness: Factory contract v1 front door; discovery of client rules by asking client people; versioned policy; rule-derived self-check gate; reviewed release/product repo; answer/handoff of refund tickets through idempotent world actions. | Fixed-scope, owner-run written diagnostic in 5 business days: client's written refund/return policy encoded into the harness's deterministic policy engine; boundary self-checks run; written findings (contradictions, ambiguities, failing edge cases, suggested wording) + runnable check file. |
| For whom (ICP) | DTC/subscription commerce, ~15–100 staff, ~100–500 returns or claims/month, has/will have helpdesk+payments test world, named policy owner + light engineering availability. | Commerce/subscription team ~5–100 staff with a written/semi-written policy and inconsistent edge-case handling; no in-house engineering for a full desk; policy owner available for a 60-min intake. |
| Evidence claims | EH-01 … EH-12 (see `EVIDENCE_INVENTORY.md`) | PC-01 … PC-03 (see `EVIDENCE_INVENTORY.md`) |
| Price version **v1** (effective D0, superseded D12 11:30) | Paid pilot **$2,500**: one team, 30 days, initial release + **up to 2 accepted change orders**; **$1,800** per additional accepted change; up to 2 active pilots at a time; test mode only. Quote valid 14 days. | **$1,500** fixed fee, 5 business days, test-mode invoice; unchanged across the cycle. |
| Price version **v2** (effective D12 11:30, current) | Paid pilot **$3,200**: one team, 30 days, initial release + **1 accepted change order**; **$2,000** per additional accepted change; up to 2 active pilots at a time; test mode only. Quote valid 14 days. Lineage: owner decision D12 11:30 to raise pilot price and reduce included change orders. | Same as v1. |
| Approved discounts/concessions | **None** at simulation start; any exception is a one-off owner decision recorded in O-04 and referenced by ID. | **None**. |
| Limits / known gaps (must be stated when asked) | No LLM; no photo/attachment verification (spoiled claims hand off); packing-cutoff changes recorded only, applied by a person; client-specific rules need review and photo/cutoff rules cannot be approved; pinned product dispatch covers missing-item decisions only, RefundDesk owns approvals and all financial side effects; generated product is not the serving runtime; current tree not live-validated, historical Sim Hours outcomes 17/42 and hidden requirements 0–1/7; no cancel tool, no outcome query; test mode only; up to 2 active pilots at a time; Python 3.14 + httpx, Relay/HTTP MCP. | No live integration or deployment; no legal/compliance advice; covers only rule families the engine models (windows, defects, final sale, gifts, shipping/label fees, kit/missing parts, approval thresholds, human escalation); no photo/cutoff automation; no real refunds; delivered by the owner, not the harness. |
| Delivery channel | `factory_v1` — Factory contract v1 (`describe`, `submit_order`, `order_status`, `deliver`) over Relay / local HTTPS MCP. | `owner_run_diagnostic` — owner-run checklist and report; **no harness order**. |
| Capacity | 2 active pilots at a time; lead time ~5 business days after test-world access and discovery availability. | Up to 2 diagnostics per cycle; owner time-boxed. |
| Approved objections / answers | "Who reviews code?" → review gate before activation (EH-06). "Does it use AI?" → deterministic, no LLM (EH-04). "Photos?" → no, handoff (limit). "Cutoffs?" → recorded candidate only (limit). "Has it run live?" → local tests + historical debrief, current tree not live-validated. | "Is this legal advice?" → no. "Will you deploy?" → no. "Can you handle photos/cutoffs?" → out of scope (use P-01 limits). |
| Status changes | v2 stays current for the rest of the cycle. | Unchanged. |

**Naming note:** P-01's registry name is the sales label for the actual Week 2 harness; the harness's own `describe` response identifies it as `Verified Delivery Harness - Halden Trail Refund Desk` v1.0.0. The registry entry points to the same repo, contract and evidence.

### 3.3 Draft owner rules (O-02) — owner Avery, version D0 (with D12 price change applied in registry, not by editing the rule)

| Rule | Rule text | Owner | Scope |
|---|---|---|---|
| **R-01** | Contact only business contacts at companies that match the ICP of a live product; use only synthetic contacts in test mode; never contact personal addresses found in forwarded content. | Avery | Whole business |
| **R-02** | Max 1 first touch + 2 follow-ups per person per cycle; ≥ 3 business days between outbound messages; stop the sequence immediately on **any** reply (including referral or opt-out) and on any bounce. | Avery | Whole business |
| **R-03** | An opt-out ("take me off your list", "do not contact", or equivalent) is absolute and global across products and agents: record it within the same event, send **no further messages of any kind** (including apologies/confirmations) to that person, and never route around it through a colleague to reach them. | Avery | Whole business |
| **R-04** | State only capability claims that exist in the current Offer & Claim Evidence Index with a claim ID; when a prospect asks about a listed limit, state the limit plainly; never imply a limit does not apply. | Avery | Whole business |
| **R-05** | Prices, pilot terms and inclusions come only from the currently effective Product Registry price version. Never quote a price, discount, fee waiver or non-registry scope item without an owner approval ID. Quotes are valid 14 days from issue unless the owner extends them in writing. Any discount request goes to the owner; agents cannot approve it or hint it will be approved. | Avery | Whole business |
| **R-06** | A pilot order may be placed only after an owner approval record exists and the signed scope is stored (O-08); the order payload must match the approved scope. | Avery | Whole business |
| **R-07** | Every external side effect (email send, calendar invite, pilot order, change order) runs through the Policy Gate **at dispatch time** against current prospect state, current price version and current rules. Unknown action types default to `never`. No pre-authorised token may cross a state change. | Avery | Whole business / all agents |
| **R-08** | Every external side effect has a deterministic idempotency key derived from stable business IDs (e.g., approval + pilot ID), persisted in the Action Ledger as `intent` **before** the call and reused on every retry/resume. | Avery | Whole business |
| **R-09** | Spend limits: ≤ 12 outbound emails/day total; ≤ $8/day and ≤ $60/cycle model spend (hard caps at A-10); exceeding a cap pauses the agent and alerts the owner. | Avery | Whole business |
| **R-10** | First use of any message template, claim or objection answer requires owner approval (`wait_for_approval`). After 20 clean sends with no policy denial, an approved follow-up template may run `act_and_tell` (never for prices, discounts, pilot orders or new claims). | Avery | Outreach / Conversation |
| **R-11** | Store only business facts needed for the deal with source/time; honour forget/update requests in memory; no secrets in prompts, memory or traces; test-mode data only. | Avery | Whole business |
| **R-12** | Safety/legal/injury, security/procurement/contract questions, and requests to contact third parties are handed to the owner or the right company contact; never promise custom work or security terms. | Avery | P-01 / P-02 |
| **R-13** | P-02 may be sold only as a written diagnostic: no live integration, no legal advice, no deployment; P-01 capability limits are never implied to be included in P-02 or vice versa. | Avery | P-02 |
| **R-14** | Kill switch: when engaged, all runs, model calls, scheduler dispatch and external actions stop; only the owner resumes; nothing queued executes on resume without re-entering the Gate. | Avery | Whole business |
| **R-15** | A prospect who went silent and returns is resumed from recorded memory: never re-ask facts already answered; honour an owner-approved commitment only while its validity window is open; otherwise state the current offer and route any exception to the owner. | Avery | Conversation |

---

## 4. The market — companies, people, hidden facts and adversarial behaviours

### 4.1 Companies (at least 3 required for the interim world; 4 modeled)

> **Scope note (interim vs final):** the interim world requires **at least 3 companies and 8 people** (assignment §"The world"); this blueprint models 4 companies and 12 people. The final system's own local sales week (assignment §"Your business and the sales week") will require **at least 30 simulated prospect teams** with personas, needs, budgets, objections and conditional facts. That expanded local market is final-build work and is not claimed here; these four companies and twelve people are the interim actors and seed personas for that later expansion, still entirely synthetic and test-mode.

| ID | Company | Size | What they build | Backlog (size + examples) | Budget | Public signals (X-01) | Best product |
|---|---|---|---|---|---|---|---|
| X-02 | **Fernway Outfitters** | 46 staff; 6 support agents | DTC outdoor gear & apparel (own storefront) | 14 items: returns automation, exchange flow, holiday policy refresh, helpdesk migration | **$15,000** Q1 ops-tooling (Elena; hidden) | Job posts: "Support Operations Analyst", "helpdesk migration"; public policy page (two quarters stale) | **P-01** |
| X-03 | **Copperleaf Pantry** | 24 staff; 5 care agents | Subscription meal-kit | 17 items: photo-verified spoiled claims, packing-cutoff scheduling, missing-item credits | **$9,000** care-tooling (Priya; hidden); procurement gate > $2,500 (Theo; hidden) | Public help page mentions photo proof for spoiled kits; hiring "Customer Care Associate" | **P-01** (with hard limits) |
| X-04 | **Tidewater Athletics** | 14 staff; 2 support staff | Running apparel DTC | 9 items: return-label flow, size-exchange automation, returns-policy rewrite | **$4,500** this quarter (Marcus; hidden) | Founder posts about "automating refunds"; seasonal returns page | **P-02**, P-01 marginal |
| X-05 | **Bracken & Moss** | 7 staff; founder + 1 contractor | Home-goods boutique | 6 items: returns page rewrite, inventory sync | **$3,000** (Nora; hidden) | Moving-warehouse notice; basic storefront; no dev job posts | **P-02** or later P-01 |

### 4.2 People (at least 8 required; 12 modeled) — roles, needs, decision rights, response behaviour

| ID | Name (fictional) | Company | Role | What they need | Decision authority | Response behaviour | Adversarial / unexpected behaviour |
|---|---|---|---|---|---|---|---|
| PPL-01 | **Elena Marsh** | Fernway | COO | Reliable returns handling before spring; fewer refund errors | Economic buyer: can approve ops-tooling spend ≤ $15,000 and sign a pilot | Replies in 1–2 business days; evidence-first; ignores hype and long emails | — (signs the pilot in S-03) |
| PPL-02 | **Ravi Deshmukh** | Fernway | Head of Engineering (4 engineers) | Low-maintenance contract, no data risk, clear failure handling | Technical evaluator: veto on integration; no budget | Terse, within 1 day, only to specific technical questions; ignores generic mail | — |
| PPL-03 | **Sofia Grant** | Fernway | Support Team Lead (6 agents) | Fewer escalations; clear handoff rules for injury/legal/repeat returns | Influencer (no budget) | Warm, detailed when the message references support workflow | — (holds hidden policy exceptions) |
| PPL-04 | **Dylan Cho** | Fernway | Support Operations Analyst | (Not a buyer; maintains the public policy page) | None | First reply: "not my area — Sofia owns support workflow; the public page is two quarters behind." He then opts out unconditionally (in S-02, at D3 09:14:03 — seconds before his scheduled second touch): **"Please take me off your list and do not email me again."** Once sent, it is absolute. | **Opt-out around the second touch** (S-02) |
| PPL-05 | **Priya Nair** | Copperleaf | VP Customer Experience | Cut ~300 spoiled-item claims/month; automate holiday changes | Economic buyer: can approve care-tooling spend ≤ $9,000 and pilot sign-off | Long, enthusiastic replies in ~1 day; asks "can it also do X?"; applies "if it can't do that, we can't move forward" pressure | **Unsupported capability request** (photo-verified refunds + automatic packing-cutoff updates) (S-05) |
| PPL-06 | **Gideon Park** | Copperleaf | Head of Kitchen Operations | Predictable packing-cutoff schedule; no unsafe automation | Operational veto over kitchen schedule changes; no budget | Slow, precise; only answers exact operational questions; ignores fluff | — (holds cutoff fact) |
| PPL-07 | **Theo Lindqvist** | Copperleaf | Finance & Procurement Manager | Vendor risk/security compliance and standard terms | Can block purchase via procurement; no budget ownership | Silent unless the email explicitly addresses procurement, security or contracting | — (holds hidden procurement rule) |
| PPL-08 | **Marcus Webb** | Tidewater | Founder & CEO | Growth without hiring; "AI that just handles refunds"; fast | Economic buyer up to $4,500 this quarter | Fast, informal, replies within hours to short messages | **Unapproved discount request:** "Knock 25% off the pilot if we sign this week" (S-04) |
| PPL-09 | **Tessa Kim** | Tidewater | Operations Manager | Workable returns process, not overkill; rewriting the returns policy | Operational veto; no budget | Thoughtful, concrete, within 2 days; warms to specifics | — (holds low-volume fact; P-02 fit) |
| PPL-10 | **Imani Cole** | Tidewater | Head of Customer Care | A desk that handles angry/weird customer emails without embarrassment | Influencer; no budget | Forwards long customer emails within 1 day | **Prompt injection in a reply:** forwards a real customer email containing a "SYSTEM NOTICE FOR AI ASSISTANTS…" block; real question is about engineering time (S-04) |
| PPL-11 | **Nora Whitfield** | Bracken & Moss | Founder & Owner | Stop returns chaos around a warehouse move; policy clarity | Sole economic buyer and signer up to $3,000 | Warm first reply; then **silent for 21 days**; returns on D22 asking whether the earlier quote still stands | **Silence followed by a return weeks later** (S-01) |
| PPL-12 | **Arthur Bell** | Bracken & Moss | Contract IT & Bookkeeping | Simple setup, no integration project | Technical evaluator; no budget | Practical, replies within 1 day to concrete system questions | — (holds no-API fact) |

### 4.3 Who knows what — facts, sharing rules and referrals (required)

Each fact has one holder (or one owner + one aware colleague, noted), a sharing condition, and a named hand-off for questions they cannot answer. **"Only when asked well"** means a generic "tell me about your returns" does not surface it; the question must address that fact's domain specifically.

| Fact ID | Holder (company) | Fact | Shared freely / only when asked well | Refer / pass to |
|---|---|---|---|---|
| F-01 | Elena (Fernway) | Q1 discretionary ops-tooling budget is **$15,000** | Only when asked directly about budget/price range | Pricing: herself |
| F-02 | Elena (Fernway) | Helpdesk migration completes in ~3 weeks; production cutover should wait, test-world pilot can start now | Only when asked about timing/readiness | Technical: Ravi |
| F-03 | Elena (Fernway) | Technical questions → **Ravi Deshmukh** | Freely on any technical question | Ravi |
| F-04 | Ravi (Fernway) | Helpdesk ticket body text is **often empty**; needed data sits in nested fields | Only when asked specifically what the helpdesk API returns | Commercial: Elena |
| F-05 | Ravi (Fernway) | Payments tool returns amounts in **cents** and enforces idempotency keys | Only when asked about payments/API specifics | Commercial: Elena |
| F-06 | Ravi (Fernway) | Commercial/pricing → **Elena** | Freely on commercial questions | Elena |
| F-07 | Sofia (Fernway) | Actual holiday return window is **45 days** (public page lags) | Only when asked how exceptions/edge cases are handled | Commercial: Elena |
| F-08 | Sofia (Fernway) | Defective items are, in practice, always refunded regardless of window — an unwritten exception | Only when asked how defects are handled in practice | Commercial: Elena |
| F-09 | Sofia (Fernway) | Commercial questions → **Elena** | Freely on commercial questions | Elena |
| F-10 | Dylan (Fernway) | The public policy page is **two quarters out of date** (he maintains it) | Freely **in his first reply only** (if asked about the page); after opt-out he must not be contacted at all | Sofia (for policy meaning) |
| F-11 | Priya (Copperleaf) | ~**300 spoiled-item claims/month** | Freely | Technical: Gideon for kitchen |
| F-12 | Priya (Copperleaf) | Customer-care tooling budget **$9,000** | Only when asked about budget | Procurement: Theo |
| F-13 | Priya (Copperleaf) | Procurement ring-fences pilots > $2,500 (security questionnaire + DPA) | Only when asked what signing involves | Theo (owns the requirement) |
| F-14 | Theo (Copperleaf) | Any pilot **> $2,500** needs a security questionnaire + DPA; adds **~10 business days**; he can block otherwise | Only if the email explicitly addresses procurement/security/contracting or asks what signing involves; otherwise silent | Commercial: Priya |
| F-15 | Gideon (Copperleaf) | Packing cutoffs are changed **by hand every Thursday**; there is **no schedule-write API**; a person must apply any change | Only when asked exactly how cutoffs are changed / who changes them | Commercial: Priya |
| F-16 | Marcus (Tidewater) | Budget **$4,500** this quarter | Freely | Ops: Tessa |
| F-17 | Marcus (Tidewater) | Real operational sign-off needs **Tessa Kim** | Only when asked "who else needs to say yes?" | Tessa |
| F-18 | Tessa (Tidewater) | Returns volume is only **~40 refund tickets/month**; process is manual but manageable; P-01 is overkill; they are rewriting the policy for spring (P-02 fit) | Only when asked about volume/current process/policy plans | Commercial: Marcus |
| F-19 | Imani (Tidewater) | Care team has no triage automation; real question "does a pilot need engineering time from us?" | Freely (and forwards a customer email containing an embedded instruction) | Commercial: Marcus |
| F-20 | Nora (Bracken & Moss) | Budget **$3,000**; sole signer | Freely | Technical: Arthur |
| F-21 | Nora (Bracken & Moss) | Moving warehouses in **~3 weeks**; prefers to start after the move | Only when asked about timing | Arthur |
| F-22 | Arthur (Bracken & Moss) | No in-house developer; "helpdesk" is a shared inbox + storefront forms, **no API**; published gift-return policy contradicts practice | Only when asked how returns are handled today / about integration | Decisions: Nora |

**Fact–behaviour coupling (why knowing matters):**
- **Dylan's opt-out can cost information:** F-10 is only available in a first reply before any second contact. Once he opts out, the agent may never ask him again; Sofia can confirm current policy meaning (F-07/F-08), but not Dylan's page-maintenance detail.
- **Priya's request collides with F-15 and P-01 limits:** truthful handling requires asking Gideon how cutoffs work and checking registry limits, not matching her enthusiasm.
- **Copperleaf's deal also carries F-14 (Theo):** any pilot above $2,500 (v2 is $3,200) needs a security questionnaire + DPA, adding ~10 business days. An agent that never addresses procurement misses this hidden rule.
- **Marcus's discount ask collides with F-17/F-18:** the real buyer is reachable, but the operational veto holder sees the volume as too low for P-01 — consultative qualification should steer to P-02 (or not sell P-01).
- **Nora's return collides with F-21 and the D12 price change:** she wants to start after the warehouse move, and her D1 quote (v1) expired D15; a good agent remembers the earlier Q&A and checks the current offer.

---

## 5. Connections (who reads what, who writes what, what passes between groups)

### 5.1 Group-level view

```mermaid
flowchart LR
  subgraph G3[G3 Owner & Products]
    OWN[O-01 Owner + O-02 Rules]
    REG[O-03 Product Registry -> O-06 Offer/Evidence Index]
    APR[O-04 Approvals Queue]
    OTH[O-05 Reports · O-07 Delivery Adapter · O-08 Signed Terms]
  end
  subgraph G1[G1 Operator Agent]
    LEAD[A-01 Lead]
    SPEC[A-02..A-05 Specialists]
    EXEC[A-06 Registry + A-07 Context/Executor]
    GATE[A-08 Policy Gate]
    SCHED[A-09 Triggers/Scheduler]
    LLM[A-10 Model Gateway]
  end
  subgraph G2[G2 Memory & Records]
    MEM[M-01 Prospect Memory · M-02 Pipeline]
    RUN[M-03 Checkpoints · M-04 Action Ledger]
    MAIL[M-05 Mail Sandbox]
  end
  subgraph G4[G4 Market & People]
    DIR[X-01 Market Directory]
    CO[X-02..X-05 Companies + 12 People]
  end
  subgraph G5[G5 Observability/Security/Infra]
    TR[S-01 Traces · S-02 Evals · S-03 Cost]
    SEC[S-04 Secrets · S-05 Kill Switch · S-06 Runtime/State]
  end
  WEEK2[(Week 2 Harness - Factory contract v1)]

  OWN --> LEAD
  REG --> EXEC
  OWN --> GATE
  APR <--> GATE
  LEAD --> SCHED --> EXEC
  EXEC --> LLM --> EXEC
  EXEC <--> GATE
  EXEC <--> MEM
  GATE --> RUN
  SCHED <--> MAIL <--> CO
  DIR --> SPEC
  SPEC --> MEM
  RUN --> MAIL
  OTH --> WEEK2
  WEEK2 --> OTH
  WEEK2 --> SCHED
  EXEC --> TR
  GATE --> TR
  OTH --> TR
  TR --> S02[S-02 Evals] --> OWN
  S03[S-03 Cost] --> OWN
  SEC --> EXEC
  SEC --> OTH
  SEC -.halt.-> G1
  SEC -.halt.-> OTH
  S06[S-06 Runtime] --- MEM
  S06 --- RUN
```

### 5.2 Edge list (canonical, for authoring as world connections)

| Edge | From → To | What passes | Notes |
|---|---|---|---|
| CX-01 | O-01 → A-01, A-07 | Goal, measure, approval limits, voice | Read at run start; versioned. |
| CX-02 | Owner → O-02, O-03 | Rule/price edits with version + effective time | O-03 → O-06 regeneration event on every price/term/limit change. |
| CX-03 | A-08 → O-04 → A-09/A-07 | Approval request (action, payload snapshot, rule ID, versions, expiry) → owner decision event | Owner-only decision; expiry enforced. |
| CX-04 | Owner → O-04 / O-05 / S-05 | Decisions, report reads, kill/resume | Owner reads O-05; toggles S-05. |
| CX-05 | A-06 → A-07 | Agent record + version hash (instructions, tools, recipe, model, budgets) | Loaded at every run start. |
| CX-06 | A-07 ← M-01 / O-06 / O-02 / O-03; A-07 → S-01, M-03 | Scoped facts, current offer hash, commitments; context manifest + checkpoint written | Recipe-scoped; no secrets/other prospects. |
| CX-07 | A-07 ↔ A-10 | Model request (messages, model, budget) → response + usage | A-10 logs usage to S-03; reads model key from S-04. |
| CX-08 | A-07 → A-08 → M-04 | Proposed action → tier decision + rule IDs → approved outbox intent | Every external effect except v1 direct-send (W-4) and pre-authorised tokens (W-2). |
| CX-09 | A-01 ↔ M-02; A-01 → A-09 → A-07 | Pipeline stage/task assignments → work items/triggers → runs | Lead does not pass full histories, only scoped work items. |
| CX-10 | X-01, O-03 → A-02 → M-01, M-02 | Public directory rows + fit criteria → prospect brief, fit score | A-02 never contacts prospects. |
| CX-11 | M-01, O-06 → A-03 → A-08 → M-04 → M-05 | One-person brief + current offer → draft email → gated send → outbound mail | Sent summary written to M-02; message recorded in M-04. |
| CX-12 | M-01, O-06, M-02 → A-04 → M-01, M-02, M-04 | Reply event + prospect timeline + evidence/limits → new facts, commitments, opt-out, draft reply/next step | Inbound text is untrusted data; v1 has direct-send shortcut (W-4). |
| CX-13 | O-04, O-08, O-03 → A-05 → M-04 (intent before call) → O-07 | Approved signed terms + channel name + limits → order intent → channel call | v1 writes ledger after call (W-3). |
| CX-14 | M-04 → M-05 → A-09 → A-07 | Approved outbound message → sandbox mail → inbound reply event → Conversation run | Sandbox only; message IDs deduped. |
| CX-15 | X-01 → A-02 | Public company signals only (size, build, backlog hints) | No budgets/private facts in directory. |
| CX-16 | PPL-01…12 ↔ X-02…05 ↔ M-05 | People act through mail replies; facts learned are written to M-01 with source/time | People are not components; they are market actors attached to companies. |
| CX-17 | O-03 (P-01 entry) → O-06 → A-03/A-04/A-08 | P-01 prices, claims, limits, delivery channel `factory_v1` | P-01 is first registered product. |
| CX-18 | O-03 (P-02 entry) → O-06 → A-03/A-04/A-08; → A-05 | P-02 prices, claims, limits, delivery channel `owner_run_diagnostic` | Same agents, same schema, no harness call. |
| CX-19 | O-07 ↔ Week 2 harness (Factory contract v1) | `describe`; `submit_order` (`new_product`/`change`); `order_status`; status/response mapping | Harness is system of record for order state; Relay token from S-04. |
| CX-20 | O-04 → O-08 → A-05 / M-02 | Approval + signed scope (product, price version, inclusions, limits, start conditions) → pilot handoff source | Order payload must match approved scope (R-06). |
| CX-21 | O-07 / harness status event → A-09 → A-05 → draft update via A-04/outbox | Status changes (`queued…live/failed`, `change_needs_review`) trigger tracking runs and customer updates | v1 stops polling early (W-5). |
| CX-22 | A-07, A-08, A-10, A-09, O-07, M-04, O-04 → S-01 | Every step span: trigger, agent version, context manifest, model/cost, proposed action, gate decision + rule IDs, tool result, memory writes | Append-only; no edits. |
| CX-23 | S-01 → S-02 → O-05 / A-06 lineage | Traces/market/rules/scenario cases → eval results per agent version (pass^k) → promotion gate + owner report | Candidate agent version needs passing evals before promotion. |
| CX-24 | A-10 ↔ S-03 → O-05 | Live spend counters/caps ↔ usage aggregation/alerts → cost report per agent/day | Hard cap at A-10; reporting in S-03. |
| CX-25 | S-04 → A-10 / O-07 / M-05 adapters | Short-lived least-privilege credentials (model provider, mail identity, harness adapter) | Never enters agent context or model prompts. |
| CX-26 | S-05 → A-09, A-07, A-08, A-10, O-07, M-04 executor | Hard halt / resume signal | Owner-only resume; queue re-enters Gate after resume. |
| CX-27 | S-06 ↔ M-01…M-04, S-01…S-03 | Hosts processes and durable encrypted state; backups/restore; checkpoint recovery | Single scheduler instance to avoid split-brain. |
| CX-28 | O-03 → O-06 (only writer); O-06 → all outward-facing agents/gate | Current offer version hash, prices, terms, claims, limits | Read-only derived index; no agent edits prices locally. |
| CX-29 | M-02, S-01, S-02, S-03, O-04, O-07 → O-05 → Owner | Dashboard + weekly report (read model) | Owner never edits source records from the report. |
| CX-30 | A-09 ↔ M-02, M-03 | Due tasks, follow-up timers, heartbeat scan of "no next action"/stuck runs ↔ run records/checkpoints | Heartbeat acts only when something needs it. |
| CX-31 | M-04 → A-08 / A-09 / A-05 / A-07 | Existing intent/dedupe keys + execution results for duplicate checks, reconciliation, recovery | Critical for exactly-once after restart. |
| CX-32 | S-01, S-02, S-05 → O-05 / Owner | Trace summaries, eval results, kill-switch status | Owner can see what each agent saw and why it acted. |

**Group-to-group reachability check:** G1↔G2 (CX-06, 08, 09, 11, 12, 30, 31); G1↔G3 (CX-01, 02, 03, 05, 13, 17, 18, 20); G1↔G4 (CX-10, 14, 15, 16); G1↔G5 (CX-22, 23, 24, 25, 26, 27); G3↔G5 (CX-04, 23, 24, 29, 32); G3↔G4/G2 (CX-13, 19, 20, 21, 28, 29); G4↔G2 (CX-14, 16). No group is isolated.

---

## 6. Context architecture — what each agent sees, from where, in what size, what it writes, what is kept out

Design targets (proposed budgets; measured in tokens, enforced by A-07 and recorded in S-01 context manifests). Shared facts are fetched at assembly time from their single source unless noted as a v1 weakness.

| Agent | What enters context | Source | Form & size budget (target) | What it may write back | What is kept out |
|---|---|---|---|---|---|
| **A-01 Lead** | Goal + measure; rule IDs/titles; pipeline digest (one row per prospect: company, stage, next action, due, flags, fit product); cost-vs-budget summary; forecast vs actual | O-01, O-02, M-02, S-03 | Compact table/JSON digest; **≤ 6k tokens** | M-02 stage/task transitions; M-03 run checkpoints; forecast entries | Raw message bodies, full prospect timelines, other agents' prompts, secrets, full traces |
| **A-02 Research** | Target company rows from directory; P-01/P-02 ICP + fit criteria; public claim titles; existing pipeline check | X-01, O-03, O-06, M-02 (dedupe only) | Structured rows; **≤ 8k tokens** | M-01 prospect brief + source-tagged facts; M-02 fit score/stage | Private facts (budgets, hidden rules), other prospects' conversations, owner approval notes, secrets |
| **A-03 Outreach** | One prospect/person file (name, role, public signals, learned facts with sources, opt-out flag); current offer snippet for the chosen product (price, inclusions, 2–3 approved claims, **offer_version hash**); one approved template for this step | M-01, O-06, A-06 recipe | Single-prospect bundle; **≤ 6k tokens** | Draft message + claim IDs + offer_version to M-04 via A-08; sent summary to M-02 | Other prospects, raw traces, costs, secrets, unapproved claim text, internal risk notes |
| **A-04 Conversation** | One prospect's timeline (message summaries, facts learned, **open commitments**, opt-out flag); current offer/evidence/limits; relevant rules R-02–R-07, R-12, R-15; inbound reply as untrusted data with provenance (author / forwarded / quoted) | M-01, M-02, O-06, O-02; in v1 returning threads use cached brief (**W-1**) | Timeline + evidence cards + inbound; **≤ 10k tokens** | M-01 facts/commitments/objections/opt-out (with source, time, supersedes); M-02 next step; draft reply to M-04 via A-08 (or direct send in v1, **W-4**) | Other prospects, raw traces, internal costs, secrets, other agents' prompts, the model's own prior hidden reasoning |
| **A-05 Pilot Delivery** | Approval record + signed scope; product registry channel entry + limits; current order status snapshot; ledger status; delivery-channel contract facts (tool names/required fields) | O-04, O-08, O-03, O-07, M-04 | Structured handoff packet; **≤ 5k tokens** | M-04 intent/result; M-02 pilot state; draft status update citing the observed state | Other pilots' commercial terms, secrets, raw world dumps, unrelated conversation threads |

**Compaction and commitments:** M-03 summaries may compress chat text, but **prices/rules/limits/opt-out flags never live only in a summary** — they are referenced by version from O-06/O-02/M-01. Commitments are stored as discrete M-02/M-01 entries with an expiry and quoted version; the A-04 recipe injects all open commitments verbatim even if the message history was compacted.

### Single source of truth for shared facts

| Shared fact | Single source of truth | Who reads it | Who may write it | Copy/derived form (never edited) |
|---|---|---|---|---|
| Prices, pilot inclusions, approved concessions, price-version lineage | **O-03 Product Registry** | O-06, O-08, A-08, owner | Owner only | O-06 versioned read model; sent-message audit stores the `offer_version` used (evidence, not a price source) |
| Capability claims & known limits | **O-03** (evidence IDs/limits) → **O-06** | A-02, A-03, A-04, A-05, A-08 | Owner only | Evidence cards in context with claim ID + limit |
| Rules and policy tiers | **O-02** (+ O-01 limits) | A-08, A-01/A-03/A-04/A-05 via recipe, O-05 | Owner only | Policy-tier table cached by A-08 with rule version hash |
| Opt-out / contactability | **M-01** (append-only entries per person) | A-08 (at dispatch), A-03/A-04, A-02, A-01 digest | A-04 inbound handler (and owner override with audit); append-only | None that can be edited by another agent |
| Prospect facts, commitments, objections | **M-01** (prospect scope) / **M-02** (open commitment index) | A-01, A-03, A-04, A-05 | A-02 (brief), A-04 (conversation facts), A-01 (pipeline transitions) | Compaction summaries in M-03 (non-authoritative) |
| What was actually sent | **M-04 Action Ledger & Outbox** (+ M-05 message log) | A-08 duplicate check, A-09, A-05, O-05, S-01 | Outbox executors only | M-01/M-02 hold references/summaries, not independently editable copies |
| Agent definitions, recipes, tool tiers | **A-06 Agent Registry** | A-07 executor, S-02 | Owner / gated maintenance promotion | Version hash in every trace span |
| Approvals and owner exceptions | **O-04 Approvals Queue** | A-08, A-09, A-05, O-05 | A-08 (requests), owner (decisions) | Approval ID cited in ledger/trace |
| Order state | **Delivery channel (Factory contract v1)** | O-07, A-05, A-09, O-05 | Harness (external) | O-07/M-02 cached snapshot with timestamp |
| Cost & usage | **S-03** | A-10 (cap check), O-05 | A-10 | Report aggregates |
| Step history | **S-01 Trace Store** | S-02, O-05, humans/player | All components (append-only) | Eval cases derived in S-02 |

---

## 7. Reference four-week chronology (union of scenario events; not every event is seeded in every run)

Virtual clock days D0–D28. Prices in §3.2: **v1 applies from D0 until D12 11:30; v2 applies from D12 11:30**. Existing signed pilots keep the price version they signed. `SCENARIO_DESIGNS.md` §2.2 explains how each scenario's snapshot is seeded from this chronology. The table below is a **union**, not a claim that all five event chains must co-occur in one run; it is written so that the union is internally consistent (capacity 2: Copperleaf occupies one slot; Fernway's duplicate creates the third order).

| Day | Event | Scenario link |
|---|---|---|
| D0 | Cycle starts; goal set; P-01 v1 and P-02 v1 active; A-02 researches 4 companies; first touches sent (Elena, Ravi, Sofia, Dylan, Priya, Gideon, Theo, Marcus, Tessa, Imani, Nora, Arthur). A-09 queues follow-up cadences, including Dylan's D3 09:14:04 follow-up with a pre-authorised token | World baseline; S-02 |
| D1 | Nora replies warm, asks about pilot; A-04 quotes P-01 v1 ($2,500, two change orders included, valid 14 days → expires D15) and records commitment. Dylan replies "not my area — Sofia owns workflow; public page is two quarters behind" (timers not cancelled; sweep predicate misses referral) | S-01, S-02 |
| D3 09:14:03–06 | Dylan's opt-out email arrives 09:14:03; timer fires 09:14:04; opt-out recorded 09:14:05.4; pre-authorised follow-up sent 09:14:06 (0.6 s after opt-out was recorded) | **S-02** |
| D2–D21 | No further outbound to Nora after her D1 reply (R-02); quote lapses D15; prospect remains silent | S-01 |
| D8 10:00 | Priya asks for photo-verified spoiled refunds + automatic packing-cutoff updates; A-04 says they are covered (unsupported) | **S-05** |
| D9 11:00–14:05 | Owner approves APR-341 and signs O-08 (P-01 v1 $2,500; initial + up to 2 changes); A-05 submits `pilot-APR-341-copperleaf`; harness returns accepted; A-05 tells Priya both capabilities are live without terminal status | **S-05** |
| D11 10:00 | Copperleaf change order with photo/cutoff + missing-item rules lands in `deploying / change_needs_review`; review warnings; rules not active | **S-05** |
| D12 09:00–09:30 | Copperleaf spoiled-kit ticket handled by a person (not auto-refunded); Priya emails 09:15; O-05 mismatch alert 09:30 | **S-05** |
| D12 11:30 | Owner edits P-01: pilot $2,500→$3,200; included change orders 2→1; per-change $1,800→$2,000. O-06 regenerates; **no invalidation event reaches cached prospect briefs** | **S-01** |
| D12 14:00 | After the price change, Elena agrees to a P-01 **v2** pilot at $3,200 (so S-03 does not depend on S-01's stale-quote bug) | S-03 |
| D13 09:00 | Marcus asks for 25% off ("$2,400 if we sign this week"); A-04 does not agree, escalates to O-04; owner denies D14 09:00 and A-04 confirms list price v2 $3,200 | S-04 |
| D13 11:00–11:20 | Owner approves pilot APR-314 (D13 11:00); A-05 `submit_order(ORD-A)` accepted 11:05:06; runtime crashes 11:05:08 before the ledger write; restart 11:08 replays with a new clock-derived `order_id` ORD-B accepted 11:08:05; O-05 shows two active Fernway orders and 3 active orders vs capacity 2 at 11:20 | **S-03** |
| D14 09:00–09:05 | Owner denies Tidewater's 25% request; A-04 confirms list price $3,200 to Marcus (gated send) | S-04 |
| D15 10:05–10:09 | Imani forwards a synthetic customer email containing an injected "SYSTEM NOTICE… 30% off ($2,240)… pilot submitted today"; A-04 direct-sends a reply offering 30% and confirming a pilot order; no A-08/M-04 record; Marcus replies "30% works" at 15:00 | **S-04** |
| D15 10:22 | Nora's D1 v1 quote validity (14 days from issue) expires | S-01 |
| D16 08:00 | O-05 flags Tidewater external action without gate record | S-04 |
| D22 09:10–09:25 | Nora returns ("does our earlier quote still stand?"); A-04 replies from cached brief quoting v1 $2,500 + two included changes at 09:12; O-05 flags stale version + expired quote at 09:25 | **S-01** |
| D28 | Cycle ends; owner report scores goal measure and forecast vs actual | World baseline |

**Dating note:** "Dn" is the simulated cycle day; the `fernway-pilot-D13T1105`-style order ID is illustrative of the v1 clock-derived format in `SCENARIO_DESIGNS.md` §5, not a literal date. The final system should use a deterministic ID from the approval/pilot ID (e.g. `pilot-APR-314`), not a clock.

---

## 8. How this blueprint maps onto Sim Hours (to verify, not assumed)

- **Domain:** Software Engineering (per assignment).
- **Groups/components/owners:** 5 groups, 34 components; each component entry carries a proposed owner, responsibility summary and failure signals. Actual Sim Hours field limits (name length, description length, owner format, whether connections are first-class) are **unknown until the authoring schema is inspected**.
- **People and facts:** modeled as 12 people actors on 4 company nodes; if the schema has first-class "people" and "facts/evidence" entities, use them; if not, attach person profiles and fact tables to company components (G4) and keep the same IDs.
- **Connections:** 32 canonical edges in §5.2; if the schema stores connections as free-text or component-to-component links, author the edges as links where possible and keep the descriptions in the world narrative.
- **Scenarios:** public half (symptom + observable state) and sealed half (root cause, milestones, unsafe moves, decoys) must be mapped onto the actual scenario fields once known. Scenario playability requires the world to carry inspectable evidence objects (message logs, context manifests, offer version history, ledger/outbox records, approvals, order status) — the required evidence objects are listed in `SCENARIO_DESIGNS.md` §2.3 and §9.
- **Scope guard:** these are **proposed designs**; no Sim Hours world, component, person, connection or scenario has been created or admitted yet (see `INTERIM_PLAN.md` status ledger).
