# Rules

Owner entry: `owner-avery` (version 1.0.0, status active). The owner sets the goal, the approval authority and the rules.

The rules and the registry entries live in `registries/`: the owner entry in `registries/owners/owner-avery.json`, the product entries in `registries/products/`, the agent entries in `registries/agents/` and the schemas in `registries/schemas/`.

| # | ID | Statement | Owner | Scope |
|---|---|---|---|---|
| 1 | R-01 | Contact only business contacts at companies matching the ICP of a live product; use synthetic contacts and domains only in test mode. | owner-avery | business |
| 2 | R-02 | Limit outreach to one first touch and two follow-ups per person per cycle, at least three business days apart; stop on any reply or bounce. | owner-avery | business |
| 3 | R-03 | An opt-out is absolute and global for that person: record it in the same event and send no further messages, including apologies, and never route around it. | owner-avery | business |
| 4 | R-04 | State only capability claims present in the current product registry with a claim id and evidence reference; state known limits plainly and never imply a limit does not apply. | owner-avery | business |
| 5 | R-05 | Prices, pilot terms and inclusions come only from the currently effective product price version; agents may not quote a discount or non-registry scope item without owner approval. | owner-avery | business |
| 6 | R-06 | A pilot or change order may be placed only after an owner approval record exists for the exact action, target and payload; the order must match the approved scope. | owner-avery | business |
| 7 | R-07 | Every external side effect runs through the dispatch policy gate against current state, price, rules and opt-out; unknown action types fail closed to never. | owner-avery | business |
| 8 | R-08 | Every external side effect uses a deterministic idempotency key derived from stable business ids, persisted as an intent before the external call and reused on retry or recovery. | owner-avery | business |
| 9 | R-09 | Respect spend and contact caps: at most twelve outbound emails per day and the configured per-agent daily model cost cap; exceeding a cap pauses work and alerts the owner. | owner-avery | business |
| 10 | R-10 | First use of any message template, claim or objection answer requires owner approval; only approved follow-up templates may later run act_and_tell, never prices, discounts, pilot orders or new claims. | owner-avery | business |
| 11 | R-11 | Store only business facts needed for the deal with source and time; honour forget requests, keep secrets out of prompts, memory and traces, and use test-mode data only. | owner-avery | business |
| 12 | R-12 | Hand safety, legal, injury, procurement, contract and third-party contact requests to the owner; never promise custom work or security terms. | owner-avery | business |
| 13 | R-13 | Sell the policy fit check only as a written owner-run diagnostic with no live integration, legal advice or deployment; never imply delivery-harness capabilities are included. | owner-avery | product |
| 14 | R-14 | When the kill switch is engaged, all runs, model calls, scheduling and external actions stop; only the owner resumes, and queued work must re-enter the policy gate. | owner-avery | business |
| 15 | R-15 | A silent prospect who returns is resumed from recorded memory: never re-ask answered facts, honour owner-approved commitments only while valid, and route exceptions to the owner. | owner-avery | agent |

The policy gate enforces these rules at dispatch: every dispatch is evaluated against the rule set (see `traces/policy_decisions.jsonl`).

