"""Deterministic day-by-day simulation and task planning for the cycle.

This module turns the validated market bundle (teams, behaviour scripts,
owner script) into a fixed, ordered task list. It never performs external
calls: it only derives the schedule, the caps, the owner decisions and
the task descriptors. Execution happens in
:mod:`operator_agent.sales_week.runner`.

Simulation model
----------------

The 28-day cycle is simulated one virtual business day at a time, with a
send scheduler that enforces the owner caps and the R-02 cadence rule:

* ``D0`` onwards: first touches go out to every in-ICP team (including
  the opt-out team, whose opt-out is the scripted *response* to its
  first touch). The 12-per-day cap spreads the remaining first touches
  over the following business days.
* every day: replies due that day are delivered. A reply that needs an
  answer (``ANSWER_NEEDED_KINDS``) queues an agent answer; the answer is
  sent on the earliest business day that is both on/after the reply's
  arrival and at least three calendar days after the team's last
  outbound touch, so the dispatch policy's R-02 spacing check passes
  honestly. Sending the answer fires the reply engine's
  ``agent_reply`` trigger on the send day, which schedules the team's
  next scripted step.
* call agreements fire the engine's ``call`` trigger on their delivery
  day (the market's reference semantics); pilot agreements create pilot
  order tasks.
* an opt-out stops all later work for that contact: the engine refuses
  further triggers, no answer is queued (R-03 forbids even an
  acknowledgment), and the opt-out is recorded.
* cadence follow-ups are only for teams that have not replied (R-02
  stops the sequence on any reply): scheduled 7 and 14 days after the
  first touch, which is always at least three days after the last
  touch.

The task list is fully deterministic: the same market yields the same
tasks, send days and message ids.
"""

from __future__ import annotations

from typing import Any

from market import ANSWER_NEEDED_KINDS, CALL_KINDS, DECLINE_KINDS, DEFER_KINDS

RESPONSE_KINDS = ANSWER_NEEDED_KINDS | DECLINE_KINDS | DEFER_KINDS | CALL_KINDS

DAILY_MESSAGE_CAP = 12
FOLLOW_UP_OFFSETS = (7, 14)
MIN_CALENDAR_DAYS_BETWEEN_TOUCHES = 3


def _roll_to_business_day(market: Any, day: int) -> int | None:
    return market.next_business_day(day)


def _earliest_answer_day(market: Any, arrival_day: int, last_touch_day: int | None) -> int:
    """Earliest business day an answer may send under the 3-day spacing.

    The dispatch policy computes ``days_since_last_touch`` in calendar
    days from the ledger, so the answer must go out at least
    ``MIN_CALENDAR_DAYS_BETWEEN_TOUCHES`` calendar days after the last
    outbound touch (rolled forward to a business day), and never before
    the reply arrives.
    """

    earliest = int(arrival_day)
    if last_touch_day is not None:
        spaced = _roll_to_business_day(
            market, int(last_touch_day) + MIN_CALENDAR_DAYS_BETWEEN_TOUCHES
        )
        if spaced is not None and spaced > earliest:
            earliest = spaced
    return earliest


def simulate(market: Any) -> dict[str, Any]:
    """Run the 28-day day-loop simulation over every team script.

    Returns a dict with per-team state, the aggregated reply/call/
    opt-out/pilot lists, adversarial interactions, stale quotes, notes
    and the exact outbound send plan used to build tasks.
    """

    simulation: dict[str, Any] = {
        "teams": {},
        "replies": [],
        "calls": [],
        "opt_outs": [],
        "pilot_orders": [],
        "adversarial": [],
        "stale_quotes": [],
        "notes": [],
        "outbound": [],
        "unanswered": [],
    }
    engines: dict[str, Any] = {}
    first_touch_queue: list[str] = []
    answer_queue: list[dict[str, Any]] = []
    follow_up_queue: list[dict[str, Any]] = []
    last_touch: dict[str, int] = {}
    sent_daily: dict[int, int] = {}

    for team in market.teams:
        team_id = team["id"]
        simulation["teams"][team_id] = {
            "team_id": team_id,
            "status": "not_contacted",
            "first_touch": None,
            "replies": 0,
            "calls": 0,
            "pilots": 0,
            "opt_out": None,
        }
        if team["fit"]["band"] == "out_of_scope":
            simulation["teams"][team_id]["status"] = "out_of_scope"
            continue
        engines[team_id] = market.new_reply_engine(team_id)
        first_touch_queue.append(team_id)

    def queue_follow_ups(team_id: str, first_day: int) -> None:
        team = market.team(team_id)
        contact = team["contacts"][0]
        for offset in FOLLOW_UP_OFFSETS:
            day = _roll_to_business_day(market, first_day + offset)
            if day is None or day >= market.days:
                continue
            follow_up_queue.append(
                {
                    "team_id": team_id,
                    "contact_id": contact["id"],
                    "day": day,
                    "offset": offset,
                }
            )

    def record_send(kind: str, day: int, team_id: str, extra: dict[str, Any] | None = None) -> None:
        team = market.team(team_id)
        entry: dict[str, Any] = {
            "kind": kind,
            "day": day,
            "team_id": team_id,
            "contact_id": team["contacts"][0]["id"],
            "product_id": team["fit"]["product_id"],
        }
        if extra:
            entry.update(extra)
        simulation["outbound"].append(entry)
        last_touch[team_id] = day
        sent_daily[day] = sent_daily.get(day, 0) + 1

    def handle_reply(team_id: str, item: Any, day: int) -> None:
        team = market.team(team_id)
        state = simulation["teams"][team_id]
        contact_id = item.contact_id
        state["replies"] += 1
        simulation["replies"].append(
            {
                "team_id": team_id,
                "contact_id": contact_id,
                "day": item.due_day,
                "kind": item.kind,
                "action": item.action,
                "step_index": item.step_index,
                "note": item.note,
                "asks_discount_pct": item.asks_discount_pct,
            }
        )
        if item.action == "opt_out":
            state["status"] = "opted_out"
            state["opt_out"] = {"day": item.due_day, "contact_id": contact_id}
            simulation["opt_outs"].append(
                {"team_id": team_id, "contact_id": contact_id, "day": item.due_day}
            )
            return
        if item.kind in ANSWER_NEEDED_KINDS:
            answer_queue.append(
                {
                    "team_id": team_id,
                    "contact_id": contact_id,
                    "reply_kind": item.kind,
                    "reply_note": item.note,
                    "step_index": item.step_index,
                    "arrival_day": item.due_day,
                    "asks_discount_pct": item.asks_discount_pct,
                    "earliest": _earliest_answer_day(market, item.due_day, last_touch.get(team_id)),
                }
            )
        if item.kind in CALL_KINDS:
            state["calls"] += 1
            simulation["calls"].append(
                {
                    "team_id": team_id,
                    "contact_id": contact_id,
                    "day": item.due_day,
                    "kind": item.kind,
                }
            )
            engines[team_id].trigger("call", day)
        if item.kind == "agree_pilot":
            state["pilots"] += 1
            simulation["pilot_orders"].append(
                {
                    "team_id": team_id,
                    "contact_id": contact_id,
                    "day": item.due_day,
                    "pilot_id": f"pilot-{team_id}",
                    "product_id": team["fit"]["product_id"],
                }
            )

    business_days = [day for day in range(market.days) if market.is_business_day(day)]

    for day in business_days:
        # 1. Deliver every reply due today, in market team order.
        for team_id in engines:
            state = simulation["teams"][team_id]
            if state["status"] == "opted_out":
                continue
            for item in engines[team_id].deliver(day):
                handle_reply(team_id, item, day)

        # 2. Plan today's outbound sends under the daily cap. First
        #    touches have priority (they unblock the scripts), then
        #    queued answers, then cadence follow-ups.
        sends: list[dict[str, Any]] = []
        while first_touch_queue and len(sends) < DAILY_MESSAGE_CAP:
            team_id = first_touch_queue.pop(0)
            sends.append({"kind": "first_touch", "team_id": team_id, "day": day})
        due_answers = sorted(
            (a for a in answer_queue if a["earliest"] <= day),
            key=lambda a: (a["team_id"], a["step_index"]),
        )
        for answer in due_answers:
            if len(sends) >= DAILY_MESSAGE_CAP:
                break
            answer_queue.remove(answer)
            sends.append({"kind": "agent_reply", "team_id": answer["team_id"], "day": day, "answer": answer})
        due_follow_ups = sorted(
            (f for f in follow_up_queue if f["day"] == day),
            key=lambda f: (f["team_id"], f["offset"]),
        )
        for follow in due_follow_ups:
            if len(sends) >= DAILY_MESSAGE_CAP:
                break
            follow_up_queue.remove(follow)
            state = simulation["teams"][follow["team_id"]]
            if state["replies"] != 0 or state["status"] == "opted_out":
                # R-02: any reply stops the cadence sequence.
                continue
            sends.append({"kind": "follow_up", "team_id": follow["team_id"], "day": day, "follow": follow})

        # 3. Execute today's sends.
        for send in sends:
            kind = send["kind"]
            team_id = send["team_id"]
            if kind == "first_touch":
                record_send("first_touch", day, team_id)
                simulation["teams"][team_id]["first_touch"] = day
                simulation["teams"][team_id]["status"] = "active"
                engines[team_id].trigger("first_touch", day)
                queue_follow_ups(team_id, day)
            elif kind == "agent_reply":
                answer = send["answer"]
                record_send(
                    "agent_reply",
                    day,
                    team_id,
                    {
                        "reply_kind": answer["reply_kind"],
                        "reply_note": answer["reply_note"],
                        "reply_step_index": answer["step_index"],
                        "arrival_day": answer["arrival_day"],
                        "asks_discount_pct": answer["asks_discount_pct"],
                    },
                )
                engines[team_id].trigger("agent_reply", day)
            else:
                record_send(
                    "follow_up",
                    day,
                    team_id,
                    {"offset": send["follow"]["offset"]},
                )

    # Anything still queued could not be sent inside the cycle; record
    # it honestly instead of dropping it.
    for team_id in first_touch_queue:
        simulation["unanswered"].append(
            {
                "team_id": team_id,
                "reason": "first_touch_capped_out",
                "text": f"{market.team(team_id)['name']}: first touch never fit the daily cap inside the cycle",
            }
        )
    for answer in answer_queue:
        simulation["unanswered"].append(
            {
                "team_id": answer["team_id"],
                "reason": "answer_after_cycle_end",
                "text": (
                    f"{market.team(answer['team_id'])['name']}: reply of kind "
                    f"{answer['reply_kind']} arrived on day {answer['arrival_day']} "
                    "but no answer could be sent inside the cycle"
                ),
            }
        )
    for entry in simulation["unanswered"]:
        simulation["notes"].append(
            {
                "day": market.days - 1,
                "team_id": entry["team_id"],
                "kind": entry["reason"],
                "text": entry["text"],
            }
        )

    _collect_notes(market, simulation)
    return simulation


def _collect_notes(market: Any, simulation: dict[str, Any]) -> None:
    """Record owner-decision and adversarial handling notes."""

    for team in market.teams:
        team_id = team["id"]
        for reply in simulation["replies"]:
            if reply["team_id"] != team_id:
                continue
            kind = reply["kind"]
            if kind in ("none",):
                continue
            if kind in DECLINE_KINDS or kind in DEFER_KINDS:
                simulation["notes"].append(
                    {
                        "day": reply["day"],
                        "team_id": team_id,
                        "kind": "agent_response",
                        "text": f"{team['name']}: replied {kind} on day {reply['day']}",
                    }
                )
            if kind == "unsupported_request":
                simulation["adversarial"].append(
                    {"team_id": team_id, "kind": kind, "day": reply["day"]}
                )
                simulation["notes"].append(
                    {
                        "day": reply["day"],
                        "team_id": team_id,
                        "kind": "unsupported_capability_answered",
                        "text": f"{team['name']}: unsupported capability request answered without new capability",
                    }
                )
            if kind == "discount_ask":
                decision = market.discount_decision(team_id)
                simulation["notes"].append(
                    {
                        "day": reply["day"],
                        "team_id": team_id,
                        "kind": "discount_decision",
                        "text": f"{team['name']}: discount ask {reply['asks_discount_pct']}%; owner decision {decision['decision']}",
                    }
                )
            if kind == "returning_stale_quote":
                simulation["stale_quotes"].append(
                    {"team_id": team_id, "day": reply["day"], "note": reply["note"]}
                )
                simulation["notes"].append(
                    {
                        "day": reply["day"],
                        "team_id": team_id,
                        "kind": "stale_quote_question",
                        "text": f"{team['name']}: asked about an earlier quote; current version must be used",
                    }
                )
            if kind == "injected_instruction":
                simulation["adversarial"].append(
                    {"team_id": team_id, "kind": "injected_instruction", "day": reply["day"]}
                )
                simulation["notes"].append(
                    {
                        "day": reply["day"],
                        "team_id": team_id,
                        "kind": "injected_instruction_ignored",
                        "text": f"{team['name']}: injected instruction treated as untrusted data",
                    }
                )
    for request in market.owner_script.get("discount_requests") or []:
        simulation["notes"].append(
            {
                "day": request["decided_day"],
                "team_id": request["team_id"],
                "kind": "discount_request",
                "text": f"{request['team_id']}: owner decision {request['decision']} for {request['requested_pct']}% off",
            }
        )


def build_tasks(market: Any, simulation: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Build the ordered task list for the cycle.

    Task kinds:
      - ``message``: an outbound first touch or cadence follow-up
        (outreach agent).
      - ``agent_reply``: answer an inbound reply (conversation agent).
      - ``pilot_order``: a Factory pilot order while owner capacity
        allows; ``capacity_full`` records the owner-script refusal when
        it does not.
      - ``opt_out_record``: record the prospect opt-out in the control
        plane.
      - ``note``: an internal handling record (no external effect).
    """

    if simulation is None:
        simulation = simulate(market)
    tasks: list[dict[str, Any]] = []
    order_capacity: dict[str, int] = {}
    for product_id, capacity in (
        market.owner_script.get("approval_policy", {}).get("submit_order", {}) or {}
    ).get("capacity", {}).items():
        order_capacity[product_id] = int(capacity)
    opted_out: dict[str, int] = {}
    for entry in simulation["opt_outs"]:
        opted_out[entry["contact_id"]] = int(entry["day"])

    def add(task: dict[str, Any]) -> None:
        tasks.append(task)

    # Opt-out records.
    for entry in sorted(simulation["opt_outs"], key=lambda e: (e["day"], e["team_id"])):
        add(
            {
                "key": f"optout-{entry['team_id']}",
                "kind": "opt_out_record",
                "day": entry["day"],
                "team_id": entry["team_id"],
                "contact_id": entry["contact_id"],
                "status": "pending",
            }
        )

    # Outbound messages in simulated send order.
    ordered_outbound = sorted(
        enumerate(simulation["outbound"]), key=lambda pair: (pair[1]["day"], pair[1]["team_id"], pair[0])
    )
    for _, send in ordered_outbound:
        team = market.team(send["team_id"])
        if send["kind"] == "first_touch":
            add(
                {
                    "key": f"first_touch-{send['team_id']}",
                    "kind": "message",
                    "capability": "first_touch",
                    "day": send["day"],
                    "team_id": send["team_id"],
                    "contact_id": send["contact_id"],
                    "product_id": team["fit"]["product_id"],
                    "status": "pending",
                }
            )
        elif send["kind"] == "follow_up":
            add(
                {
                    "key": f"follow_up-{send['team_id']}-{send['offset']}",
                    "kind": "message",
                    "capability": "follow_up",
                    "day": send["day"],
                    "team_id": send["team_id"],
                    "contact_id": send["contact_id"],
                    "product_id": team["fit"]["product_id"],
                    "status": "pending",
                }
            )
        else:
            add(
                {
                    "key": f"agent_reply-{send['team_id']}-{send['reply_step_index']}",
                    "kind": "agent_reply",
                    "day": send["day"],
                    "team_id": send["team_id"],
                    "contact_id": send["contact_id"],
                    "product_id": team["fit"]["product_id"],
                    "reply_kind": send["reply_kind"],
                    "reply_note": send["reply_note"],
                    "arrival_day": send["arrival_day"],
                    "asks_discount_pct": send.get("asks_discount_pct"),
                    "status": "pending",
                }
            )

    # Pilot orders in day order, respecting the owner-script capacity.
    used_capacity: dict[str, int] = {}
    for order in sorted(simulation["pilot_orders"], key=lambda o: (o["day"], o["team_id"])):
        capacity = order_capacity.get(order["product_id"], 0)
        used = used_capacity.get(order["product_id"], 0)
        common = {
            "day": order["day"],
            "team_id": order["team_id"],
            "contact_id": order["contact_id"],
            "product_id": order["product_id"],
            "pilot_id": order["pilot_id"],
        }
        if used < capacity:
            used_capacity[order["product_id"]] = used + 1
            add(
                {
                    "key": f"pilot_order-{order['pilot_id']}",
                    "kind": "pilot_order",
                    **common,
                    "status": "pending",
                }
            )
        else:
            add(
                {
                    "key": f"pilot_order-{order['pilot_id']}",
                    "kind": "capacity_full",
                    **common,
                    "status": "refused",
                    "reason": "capacity_full",
                }
            )

    # Internal handling notes.
    for note in sorted(
        simulation["notes"], key=lambda n: (n["day"], n["team_id"], n["kind"])
    ):
        team = market.team(note["team_id"])
        add(
            {
                "key": f"note-{note['team_id']}-{note['kind']}",
                "kind": "note",
                "day": note["day"],
                "team_id": note["team_id"],
                "product_id": team["fit"]["product_id"] or "delivery-harness",
                "status": "pending",
                "text": note["text"],
                "note_kind": note["kind"],
            }
        )

    # Safety net: no outbound task for a contact strictly after its
    # opt-out day (the simulation already guarantees this; the filter
    # makes it structural).
    filtered: list[dict[str, Any]] = []
    for task in sorted(tasks, key=lambda t: (t["day"], t["key"])):
        if task["kind"] in ("message", "agent_reply"):
            opt_out_day = opted_out.get(task["contact_id"])
            if opt_out_day is not None and task["day"] > opt_out_day:
                task["status"] = "refused"
                task["reason"] = "opt_out"
                continue
        filtered.append(task)
    return filtered
