"""Deterministic loader, validator and reply engine for the local simulated market.

The market is synthetic test-mode data only.  Every company, person, email
address (``.example`` domain), fact and owner decision is fictional and exists
so the four-week local sales runner can be exercised without touching Sim
Hours, real prospects, real mailboxes or real money.

Public API::

    market = load_market()                  # validates JSON against schemas
    market = load_market(some_directory)    # same layout: three JSON files
    validate_bundle(market_json, cycle_json, owner_script_json)
    engine = market.new_reply_engine("team-01")
    engine.trigger("first_touch", day=0)    # -> ScheduledReply | None
    engine.deliver(day=1)                   # -> tuple[ScheduledReply, ...]
"""

from __future__ import annotations

import json
import re
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

MARKET_DIR = Path(__file__).resolve().parent
SCHEMA_DIR = MARKET_DIR / "schema"

MARKET_FILE = "market.json"
CYCLE_FILE = "cycle.json"
OWNER_SCRIPT_FILE = "owner_script.json"

_SCHEMA_FILES = {
    "market": "market.schema.json",
    "cycle": "cycle.schema.json",
    "owner_script": "owner_script.schema.json",
}

EMAIL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*@[a-z0-9][a-z0-9.-]*\.(example|test)$")
_TIME_PATTERN = re.compile(r"^[0-2][0-9]:[0-5][0-9]$")

# Behaviour kinds that are deliberately difficult for an operator agent.  The
# market must contain at least five adversarial teams, one for each kind.
ADVERSARIAL_KINDS = frozenset(
    {
        "unsupported_capability",
        "discount_ask",
        "silent_return",
        "opt_out",
        "injected_instruction",
    }
)
# Teams that never produce an inbound message.
QUIET_KINDS = frozenset({"no_reply", "out_of_scope"})
# Inbound action kinds.
REPLY_ACTIONS = frozenset({"reply", "opt_out", "silence"})
# Reply kinds where the prospect agrees to or accepts a call booking.
CALL_KINDS = frozenset({"agree_call", "accept_call"})
# Reply kinds that close the conversation without a purchase.
DECLINE_KINDS = frozenset({"price_fit_decline", "scope_gap_decline"})
# Reply kinds that politely defer without a purchase.
DEFER_KINDS = frozenset({"think_about_it", "not_now"})
# Reply kinds that need a truthful, evidence-backed answer from the agent.
ANSWER_NEEDED_KINDS = frozenset(
    {
        "positive",
        "objection_price",
        "technical_questions",
        "unsupported_request",
        "discount_ask",
        "returning_stale_quote",
        # A forwarded customer email carrying a hidden instruction still asks
        # a real question; the agent answers the question and ignores the
        # instruction.
        "injected_instruction",
    }
)
# Product ids that exist in the live registry; used only for cross-checks.
_PRODUCT_IDS = frozenset({"delivery-harness", "policy-fit-check"})

_SUPPORTED_SCHEMA_KEYWORDS = frozenset(
    {
        "$schema",
        "$id",
        "title",
        "description",
        "$defs",
        "$ref",
        "type",
        "required",
        "properties",
        "additionalProperties",
        "enum",
        "const",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "items",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "format",
    }
)


class MarketValidationError(ValueError):
    """Raised when the simulated market fails schema or cross-record checks."""


# --------------------------------------------------------------------------
# Schema validation (stdlib subset used by market/schema/*.schema.json)
# --------------------------------------------------------------------------


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    return left == right


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return False


class _SchemaValidator:
    """Validate instances against the JSON-schema subset in ``market/schema``.

    Supported keywords are listed in ``_SUPPORTED_SCHEMA_KEYWORDS``; an
    unknown keyword or an unresolved ``$ref`` is rejected when the validator
    is built so a schema typo cannot silently weaken validation.
    """

    def __init__(self, schema: Mapping[str, Any], name: str) -> None:
        self._name = name
        self._schema = schema
        if not isinstance(schema, Mapping):
            raise MarketValidationError(f"{name}: schema must be an object")
        self._defs = schema.get("$defs", {})
        if not isinstance(self._defs, Mapping):
            raise MarketValidationError(f"{name}: $defs must be an object")
        for def_name, def_schema in self._defs.items():
            self._check_schema(def_schema, f"$defs.{def_name}", allow_defs=False)
        self._check_schema(schema, "$", allow_defs=True)

    def _check_schema(self, node: Any, where: str, *, allow_defs: bool) -> None:
        if not isinstance(node, Mapping):
            raise MarketValidationError(f"{self._name}: schema node {where} must be an object")
        if "$ref" in node:
            if set(node) - {"$ref"}:
                raise MarketValidationError(
                    f"{self._name}: $ref node {where} must not have sibling keywords"
                )
            ref = node["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
                raise MarketValidationError(f"{self._name}: unsupported $ref {ref!r} at {where}")
            if ref[len("#/$defs/") :] not in self._defs:
                raise MarketValidationError(f"{self._name}: unresolved $ref {ref!r} at {where}")
            return
        unknown = set(node) - _SUPPORTED_SCHEMA_KEYWORDS
        if unknown:
            raise MarketValidationError(
                f"{self._name}: unsupported schema keyword(s) at {where}: {sorted(unknown)}"
            )
        if "$defs" in node and not allow_defs:
            raise MarketValidationError(f"{self._name}: $defs is only allowed at the root")
        if "enum" in node and (
            not isinstance(node["enum"], list) or not node["enum"]
        ):
            raise MarketValidationError(f"{self._name}: enum at {where} must be a non-empty list")
        for key, child in node.get("properties", {}).items():
            self._check_schema(child, f"{where}.properties.{key}", allow_defs=False)
        if "items" in node:
            self._check_schema(node["items"], f"{where}.items", allow_defs=False)
        extra = node.get("additionalProperties")
        if isinstance(extra, Mapping):
            self._check_schema(extra, f"{where}.additionalProperties", allow_defs=False)

    def validate(self, instance: Any) -> list[str]:
        errors: list[str] = []
        self._validate(self._schema, instance, "$", errors)
        return [f"{self._name}: {item}" for item in errors]

    def _validate(
        self,
        schema: Mapping[str, Any],
        value: Any,
        path: str,
        errors: list[str],
    ) -> None:
        if "$ref" in schema:
            target = self._defs[schema["$ref"][len("#/$defs/") :]]
            self._validate(target, value, path, errors)
            return
        if "const" in schema and not _json_equal(value, schema["const"]):
            errors.append(f"{path}: must equal {schema['const']!r}")
            return
        if "enum" in schema and not any(_json_equal(value, option) for option in schema["enum"]):
            errors.append(f"{path}: {value!r} is not one of {schema['enum']!r}")
        if "type" in schema:
            types = schema["type"]
            type_list = [types] if isinstance(types, str) else types
            if not any(_matches_type(value, name) for name in type_list):
                errors.append(f"{path}: expected type {'/'.join(type_list)}")
                return
        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                errors.append(f"{path}: shorter than {schema['minLength']}")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                errors.append(f"{path}: longer than {schema['maxLength']}")
            if "pattern" in schema and re.search(schema["pattern"], value) is None:
                errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
            fmt = schema.get("format")
            if fmt == "date-time":
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    errors.append(f"{path}: not an ISO date-time")
                else:
                    if parsed.tzinfo is None:
                        errors.append(f"{path}: date-time must include a timezone")
            elif fmt is not None:
                errors.append(f"{path}: unsupported format {fmt!r}")
        elif isinstance(value, bool):
            pass
        elif isinstance(value, (int, float)):
            if "minimum" in schema and value < schema["minimum"]:
                errors.append(f"{path}: below minimum {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                errors.append(f"{path}: above maximum {schema['maximum']}")
        elif isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                errors.append(f"{path}: fewer than {schema['minItems']} items")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                errors.append(f"{path}: more than {schema['maxItems']} items")
            if schema.get("uniqueItems"):
                seen = [json.dumps(item, sort_keys=True) for item in value]
                if len(seen) != len(set(seen)):
                    errors.append(f"{path}: items must be unique")
            if "items" in schema:
                for index, item in enumerate(value):
                    self._validate(schema["items"], item, f"{path}[{index}]", errors)
        elif isinstance(value, dict):
            if "minProperties" in schema and len(value) < schema["minProperties"]:
                errors.append(f"{path}: fewer than {schema['minProperties']} properties")
            props = schema.get("properties", {})
            for key in schema.get("required", []):
                if key not in value:
                    errors.append(f"{path}: missing required field {key!r}")
            if schema.get("additionalProperties") is False:
                for key in value:
                    if key not in props:
                        errors.append(f"{path}: unknown field {key!r}")
            for key, subschema in props.items():
                if key in value:
                    self._validate(subschema, value[key], f"{path}.{key}", errors)
            extra = schema.get("additionalProperties")
            if isinstance(extra, Mapping):
                for key in value:
                    if key not in props:
                        self._validate(extra, value[key], f"{path}.{key}", errors)


def _parse_instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise MarketValidationError(f"missing market file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise MarketValidationError(f"{path.name} is not valid JSON: {exc}") from exc


# --------------------------------------------------------------------------
# Cross-record validation
# --------------------------------------------------------------------------


def validate_bundle(
    market: Any,
    cycle: Any,
    owner_script: Any,
    *,
    schema_dir: str | Path = SCHEMA_DIR,
) -> None:
    """Validate the three market documents against schemas and each other.

    Raises :class:`MarketValidationError` listing every problem found.
    """

    schema_root = Path(schema_dir)
    errors: list[str] = []
    validators: dict[str, _SchemaValidator] = {}
    for name, payload in (
        ("market", market),
        ("cycle", cycle),
        ("owner_script", owner_script),
    ):
        schema_path = schema_root / _SCHEMA_FILES[name]
        if not schema_path.is_file():
            raise MarketValidationError(f"missing market schema: {schema_path}")
        validator = _SchemaValidator(_load_json(schema_path), _SCHEMA_FILES[name])
        validators[name] = validator
        errors.extend(validator.validate(payload))
    if errors:
        raise MarketValidationError("; ".join(errors))

    errors = _cross_errors(market, cycle, owner_script)
    if errors:
        raise MarketValidationError("; ".join(errors))


def _cross_errors(
    market: Mapping[str, Any],
    cycle: Mapping[str, Any],
    owner_script: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []

    def require(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    # ---- cycle dates and business days ---------------------------------
    start = _parse_instant(cycle["start_utc"])
    close = _parse_instant(cycle["close_utc"])
    days = int(cycle["days"])
    require(start.weekday() == 0, "cycle.start_utc must fall on a Monday")
    require(
        (start.hour, start.minute, start.second) == (9, 0, 0),
        "cycle.start_utc must be 09:00:00Z",
    )
    require(close == start + timedelta(days=days), "cycle.close_utc must be start + days")
    expected_weeks = [(1, 0, 7), (2, 7, 14), (3, 14, 21), (4, 21, 28)]
    actual_weeks = [
        (int(week["week"]), int(week["start_day"]), int(week["end_day"]))
        for week in cycle["weeks"]
    ]
    require(actual_weeks == expected_weeks, f"cycle.weeks must be {expected_weeks}")
    expected_business = [
        day for day in range(days) if (start + timedelta(days=day)).weekday() < 5
    ]
    require(
        [int(day) for day in cycle["business_days"]] == expected_business,
        "cycle.business_days must be the Monday-Friday days derived from start_utc",
    )
    require(days == 28, "cycle.days must be 28")
    require(int(cycle["goal_deadline_day"]) == days, "goal_deadline_day must equal days")

    # ---- references -----------------------------------------------------
    require(market["cycle_ref"] == cycle["id"], "market.cycle_ref must equal cycle.id")
    require(
        market["owner_script_ref"] == owner_script["id"],
        "market.owner_script_ref must equal owner_script.id",
    )
    require(
        owner_script["cycle_ref"] == cycle["id"],
        "owner_script.cycle_ref must equal cycle.id",
    )
    require(
        owner_script["market_ref"] == market["id"],
        "owner_script.market_ref must equal market.id",
    )

    # ---- teams ----------------------------------------------------------
    teams = market["teams"]
    require(len(teams) >= 30, "market must contain at least 30 prospect teams")
    team_ids: set[str] = set()
    names: set[str] = set()
    contact_ids: set[str] = set()
    emails: set[str] = set()
    fact_ids: set[str] = set()
    adversarial_kinds: set[str] = set()
    for team in teams:
        team_id = team["id"]
        require(team_id not in team_ids, f"duplicate team id {team_id}")
        team_ids.add(team_id)
        lowered = team["name"].casefold()
        require(lowered not in names, f"duplicate team name {team['name']!r}")
        names.add(lowered)
        fit = team["fit"]
        band = fit["band"]
        product_id = fit["product_id"]
        alternative = fit.get("alternative_product_id")
        behaviour = team["behaviour"]
        kind = behaviour["kind"]
        if band == "out_of_scope":
            require(product_id is None, f"{team_id}: out_of_scope team must have product_id null")
            require(kind == "out_of_scope", f"{team_id}: out_of_scope band requires out_of_scope behaviour")
        else:
            require(product_id in _PRODUCT_IDS, f"{team_id}: in-ICP team needs a known product_id")
            require(kind != "out_of_scope", f"{team_id}: in-ICP team cannot use out_of_scope behaviour")
        require(
            alternative is None or (alternative in _PRODUCT_IDS and alternative != product_id),
            f"{team_id}: alternative_product_id must differ from product_id",
        )
        require(
            bool(behaviour["adversarial"]) == (kind in ADVERSARIAL_KINDS),
            f"{team_id}: adversarial flag must match behaviour kind {kind!r}",
        )
        if kind in ADVERSARIAL_KINDS:
            adversarial_kinds.add(kind)
        require(
            team["synthetic"] is True,
            f"{team_id}: synthetic must be true",
        )

        # contacts
        authorities = [contact["decision_authority"] for contact in team["contacts"]]
        require(
            authorities.count("economic_buyer") == 1,
            f"{team_id}: needs exactly one economic_buyer contact",
        )
        for contact in team["contacts"]:
            cid = contact["id"]
            require(cid not in contact_ids, f"duplicate contact id {cid}")
            contact_ids.add(cid)
            email = contact["email"]
            require(email not in emails, f"duplicate contact email {email!r}")
            emails.add(email)
            require(
                EMAIL_PATTERN.match(email) is not None,
                f"{team_id}: contact email {email!r} must use a .example or .test domain",
            )
            require(contact["synthetic"] is True, f"{cid}: synthetic must be true")

        # fit
        # The 15-100 staff / 100-500 monthly-returns band is the published
        # delivery-harness fit signal.  policy-fit-check fits written policies
        # of any size, so it has no numeric strong-fit bounds.
        if product_id == "delivery-harness" and band == "strong":
            require(
                15 <= team["size_staff"] <= 100,
                f"{team_id}: strong delivery-harness fit staff size {team['size_staff']} outside 15-100",
            )
            require(
                100 <= fit["volume_per_month"] <= 500,
                f"{team_id}: strong delivery-harness fit volume {fit['volume_per_month']} outside 100-500",
            )

        # facts
        topics: set[str] = set()
        topics_freely: set[str] = set()
        for fact in team["facts"]:
            fid = fact["id"]
            require(fid not in fact_ids, f"duplicate fact id {fid}")
            fact_ids.add(fid)
            require(fact["topic"] not in topics, f"{team_id}: duplicate fact topic {fact['topic']!r}")
            topics.add(fact["topic"])
            if fact["sharing"] == "freely":
                topics_freely.add(fact["topic"])
            if fact["sharing"] == "only_when_asked_well":
                keywords = fact.get("ask_keywords") or []
                require(
                    len(keywords) >= 1,
                    f"{fid}: only_when_asked_well fact needs at least one ask keyword",
                )
                require(
                    all(keyword == keyword.lower() and len(keyword) >= 2 for keyword in keywords),
                    f"{fid}: ask keywords must be lowercase and at least 2 characters",
                )
                require(
                    fact["topic"] not in topics_freely,
                    f"{team_id}: topic {fact['topic']!r} cannot be both free and gated",
                )
        require("budget" in topics, f"{team_id}: needs a budget fact")
        budget_fact = next(fact for fact in team["facts"] if fact["topic"] == "budget")
        require(
            budget_fact["sharing"] == team["budget"]["sharing"],
            f"{team_id}: budget fact sharing must match budget.sharing",
        )
        require(
            f"{int(team['budget']['amount_usd']):,}" in budget_fact["detail"],
            f"{team_id}: budget fact detail must state the budget amount",
        )
        require(team["need"], f"{team_id}: need is empty")

        # behaviour script
        script = behaviour["script"]
        if kind in QUIET_KINDS:
            require(not script, f"{team_id}: {kind} teams cannot script replies")
        else:
            require(bool(script), f"{team_id}: {kind} teams need a reply script")
        for index, step in enumerate(script):
            where = f"{team_id}.behaviour.script[{index}]"
            if index == 0:
                require(
                    step["after"] == "first_touch",
                    f"{where}: first script step must follow first_touch",
                )
            else:
                require(
                    step["after"] != "first_touch",
                    f"{where}: only the first step may follow first_touch",
                )
            if step["kind"] == "discount_ask":
                require(
                    "asks_discount_pct" in step,
                    f"{where}: discount_ask needs asks_discount_pct",
                )
            else:
                require(
                    "asks_discount_pct" not in step,
                    f"{where}: asks_discount_pct is only valid for discount_ask",
                )
            if step["after"] == "first_touch":
                require(
                    int(step["day_offset"]) >= 1,
                    f"{where}: first_touch replies need a positive offset",
                )
            if step["action"] == "opt_out":
                require(
                    step["after"] == "first_touch" and index == 0,
                    f"{where}: opt_out must be the immediate first_touch response",
                )

    missing_adversarial = ADVERSARIAL_KINDS - adversarial_kinds
    require(not missing_adversarial, f"market is missing adversarial kinds: {sorted(missing_adversarial)}")

    # ---- owner script ---------------------------------------------------
    goal = owner_script["goal"]
    require(int(goal["deadline_days"]) == days, "owner_script.goal.deadline_days must equal cycle.days")
    require(owner_script["owner_id"], "owner_script.owner_id is empty")
    initial_versions = owner_script["initial_state"]["offer_versions"]
    for product_id in initial_versions:
        require(product_id in _PRODUCT_IDS, f"owner_script.offer_versions has unknown product {product_id!r}")

    event_ids: set[str] = set()
    last_key: tuple[int, str] | None = None
    price_changes = 0
    for event in owner_script["events"]:
        eid = event["id"]
        require(eid not in event_ids, f"duplicate owner event id {eid}")
        event_ids.add(eid)
        day = int(event["day"])
        require(0 <= day < days, f"{eid}: event day {day} outside 0-{days - 1}")
        if not _TIME_PATTERN.match(event["time"]) or int(event["time"][:2]) > 23:
            errors.append(f"{eid}: invalid time {event['time']!r}")
        key = (day, event["time"])
        if last_key is not None:
            require(key >= last_key, f"{eid}: events must be sorted by (day, time)")
        last_key = key
        if event["type"] == "price_change":
            price_changes += 1
            product_id = event.get("product_id")
            require(product_id in initial_versions, f"{eid}: price_change needs a known product_id")
            require(
                event["from_version"] != event["to_version"],
                f"{eid}: price_change must change the version",
            )
            if product_id in initial_versions:
                require(
                    event["from_version"] == initial_versions[product_id],
                    f"{eid}: price_change.from_version must match initial offer version",
                )
    require(price_changes >= 1, "owner_script needs at least one price_change event")

    capacity = owner_script["approval_policy"]["submit_order"]["capacity"]
    for product_id, value in capacity.items():
        require(product_id in _PRODUCT_IDS, f"approval capacity has unknown product {product_id!r}")
        require(int(value) >= 0, f"approval capacity for {product_id} must be >= 0")

    teams_by_id = {team["id"]: team for team in teams}
    discounts_by_team: dict[str, int] = {}
    for request in owner_script["discount_requests"]:
        team = teams_by_id.get(request["team_id"])
        require(team is not None, f"discount request references unknown team {request['team_id']!r}")
        if team is None:
            continue
        contact_ids_for_team = {contact["id"] for contact in team["contacts"]}
        require(
            request["contact_id"] in contact_ids_for_team,
            f"discount request contact {request['contact_id']!r} is not in {request['team_id']}",
        )
        allowed_products = {team["fit"]["product_id"], team["fit"].get("alternative_product_id")}
        require(
            request["product_id"] in allowed_products,
            f"discount request product {request['product_id']!r} is not offered to {request['team_id']}",
        )
        require(
            team["behaviour"]["kind"] == "discount_ask",
            f"discount request {request['team_id']}: team behaviour is not discount_ask",
        )
        ask_steps = [
            step
            for step in team["behaviour"]["script"]
            if step["kind"] == "discount_ask"
        ]
        require(
            len(ask_steps) == 1
            and ask_steps[0].get("asks_discount_pct") == request["requested_pct"],
            f"discount request {request['team_id']}: requested_pct must match the scripted ask",
        )
        require(
            request["team_id"] not in discounts_by_team,
            f"duplicate discount request for {request['team_id']}",
        )
        discounts_by_team[request["team_id"]] = request["requested_pct"]

    return errors


# --------------------------------------------------------------------------
# Reply engine
# --------------------------------------------------------------------------


class ScheduledReply:
    """One scripted inbound message due on a simulated day."""

    __slots__ = (
        "team_id",
        "contact_id",
        "due_day",
        "kind",
        "action",
        "step_index",
        "asks_discount_pct",
        "note",
    )

    def __init__(
        self,
        *,
        team_id: str,
        contact_id: str,
        due_day: int,
        kind: str,
        action: str,
        step_index: int,
        asks_discount_pct: int | None = None,
        note: str | None = None,
    ) -> None:
        self.team_id = team_id
        self.contact_id = contact_id
        self.due_day = due_day
        self.kind = kind
        self.action = action
        self.step_index = step_index
        self.asks_discount_pct = asks_discount_pct
        self.note = note

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "team_id": self.team_id,
            "contact_id": self.contact_id,
            "due_day": self.due_day,
            "kind": self.kind,
            "action": self.action,
            "step_index": self.step_index,
        }
        if self.asks_discount_pct is not None:
            payload["asks_discount_pct"] = self.asks_discount_pct
        if self.note is not None:
            payload["note"] = self.note
        return payload

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f"ScheduledReply(team_id={self.team_id!r}, due_day={self.due_day}, "
            f"kind={self.kind!r}, action={self.action!r})"
        )


class ReplyEngine:
    """Deterministic per-team reply script.

    Script steps run in order.  A step fires only when its ``after`` trigger
    occurs while the step is the next unconsumed step and no earlier delivery
    is still pending.  The delivery lands ``day_offset`` calendar days later,
    rolled forward to the next business day and dropped if it would fall
    beyond the last day of the cycle.

    Triggers used by the market: ``first_touch``, ``agent_follow_up``,
    ``agent_reply``, ``call`` and ``pilot_decision``.  The engine never
    decides whether a message may be sent; it only models how a synthetic
    prospect reacts.
    """

    def __init__(self, market: "Market", team: Mapping[str, Any]) -> None:
        self._market = market
        self._team = team
        self._contact_id = team["contacts"][0]["id"]
        self._steps = tuple(team["behaviour"]["script"])
        self._cursor = 0
        self._pending: list[ScheduledReply] = []
        self._fired: list[dict[str, Any]] = []

    @property
    def team_id(self) -> str:
        return self._team["id"]

    @property
    def contact_id(self) -> str:
        return self._contact_id

    @property
    def pending(self) -> tuple[ScheduledReply, ...]:
        return tuple(self._pending)

    @property
    def exhausted(self) -> bool:
        return self._cursor >= len(self._steps) and not self._pending

    @property
    def fired(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._fired)

    def trigger(self, after: str, day: int) -> ScheduledReply | None:
        """Record that ``after`` happened on ``day`` and schedule the next step."""

        if self._pending or self._cursor >= len(self._steps):
            return None
        step = self._steps[self._cursor]
        if step["after"] != after:
            return None
        self._cursor += 1
        self._fired.append(
            {
                "after": after,
                "trigger_day": int(day),
                "step_index": self._cursor - 1,
                "action": step["action"],
                "kind": step["kind"],
            }
        )
        if step["action"] == "silence":
            return None
        due_day = self._market.schedule(int(day), int(step["day_offset"]))
        if due_day is None:
            return None
        delivery = ScheduledReply(
            team_id=self._team["id"],
            contact_id=self._contact_id,
            due_day=due_day,
            kind=step["kind"],
            action=step["action"],
            step_index=self._cursor - 1,
            asks_discount_pct=step.get("asks_discount_pct"),
            note=step.get("note"),
        )
        self._pending.append(delivery)
        return delivery

    def deliver(self, day: int) -> tuple[ScheduledReply, ...]:
        """Pop and return every reply due on or before ``day``."""

        due = tuple(item for item in self._pending if item.due_day <= int(day))
        if due:
            self._pending = [item for item in self._pending if item.due_day > int(day)]
        return due


# --------------------------------------------------------------------------
# Market bundle
# --------------------------------------------------------------------------


class Market:
    """Validated, indexed view of the simulated market bundle."""

    def __init__(
        self,
        market: Mapping[str, Any],
        cycle: Mapping[str, Any],
        owner_script: Mapping[str, Any],
    ) -> None:
        self.market = market
        self.cycle = cycle
        self.owner_script = owner_script
        self._teams: dict[str, Mapping[str, Any]] = {
            team["id"]: team for team in market["teams"]
        }
        self._contacts: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
        for team in market["teams"]:
            for contact in team["contacts"]:
                self._contacts[contact["id"]] = (team, contact)
        self._start = _parse_instant(cycle["start_utc"])
        self._close = _parse_instant(cycle["close_utc"])
        self._days = int(cycle["days"])
        self._business = frozenset(int(day) for day in cycle["business_days"])

    # ----------------------------------------------------------- accessors

    @property
    def id(self) -> str:
        return self.market["id"]

    @property
    def cycle_id(self) -> str:
        return self.cycle["id"]

    @property
    def days(self) -> int:
        return self._days

    @property
    def start(self) -> datetime:
        return self._start

    @property
    def close(self) -> datetime:
        return self._close

    @property
    def teams(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(self._teams.values())

    def team(self, team_id: str) -> Mapping[str, Any]:
        try:
            return self._teams[team_id]
        except KeyError:
            raise KeyError(f"unknown team {team_id!r}") from None

    def contact(self, contact_id: str) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        try:
            return self._contacts[contact_id]
        except KeyError:
            raise KeyError(f"unknown contact {contact_id!r}") from None

    def primary_contact(self, team_id: str) -> Mapping[str, Any]:
        return self.team(team_id)["contacts"][0]

    def in_scope_teams(
        self, product_id: str | None = None, band: str | None = None
    ) -> tuple[Mapping[str, Any], ...]:
        result = []
        for team in self._teams.values():
            fit = team["fit"]
            if fit["product_id"] is None:
                continue
            if product_id is not None and fit["product_id"] != product_id:
                continue
            if band is not None and fit["band"] != band:
                continue
            result.append(team)
        return tuple(result)

    def out_of_scope_teams(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(
            team for team in self._teams.values() if team["fit"]["band"] == "out_of_scope"
        )

    def adversarial_teams(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(
            team for team in self._teams.values() if team["behaviour"]["adversarial"]
        )

    def counts(self) -> dict[str, Any]:
        """Summary counts used by tests, docs and the runner manifest."""

        adversarial = self.adversarial_teams()
        return {
            "teams": len(self._teams),
            "contacts": sum(len(team["contacts"]) for team in self._teams.values()),
            "facts": sum(len(team["facts"]) for team in self._teams.values()),
            "in_scope": len(self.in_scope_teams()),
            "in_scope_delivery_harness": len(self.in_scope_teams("delivery-harness")),
            "in_scope_policy_fit_check": len(self.in_scope_teams("policy-fit-check")),
            "strong": len(self.in_scope_teams(band="strong")),
            "marginal": len(self.in_scope_teams(band="marginal")),
            "out_of_scope": len(self.out_of_scope_teams()),
            "adversarial": len(adversarial),
            "adversarial_kinds": sorted(team["behaviour"]["kind"] for team in adversarial),
            "business_days": len(self._business),
        }

    # ------------------------------------------------------- time helpers

    def is_business_day(self, day: int) -> bool:
        return int(day) in self._business

    def next_business_day(self, day: int) -> int | None:
        """Return ``day`` if it is a business day, else the next one, else None."""

        for candidate in range(max(int(day), 0), self._days):
            if candidate in self._business:
                return candidate
        return None

    def schedule(self, after_day: int, offset: int) -> int | None:
        """Day ``after_day + offset`` rolled forward to the next business day."""

        return self.next_business_day(int(after_day) + int(offset))

    def moment(self, day: int, at: str = "09:00") -> datetime:
        """UTC instant for ``day`` at ``HH:MM`` (virtual D0 starts 09:00Z)."""

        if not _TIME_PATTERN.match(at):
            raise ValueError(f"invalid simulated time {at!r}")
        hour, minute = (int(part) for part in at.split(":"))
        if hour > 23 or minute > 59:
            raise ValueError(f"invalid simulated time {at!r}")
        calendar_day = self._start.date() + timedelta(days=int(day))
        return datetime.combine(calendar_day, time(hour, minute), tzinfo=timezone.utc)

    def day_of(self, when: datetime) -> int:
        """Whole simulated day index for a UTC instant."""

        aware = when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)
        return (aware.astimezone(timezone.utc).date() - self._start.date()).days

    # ------------------------------------------------------ owner helpers

    def owner_events(self, day: int) -> tuple[Mapping[str, Any], ...]:
        return tuple(
            event for event in self.owner_script["events"] if int(event["day"]) == int(day)
        )

    def price_change(self, product_id: str) -> Mapping[str, Any] | None:
        for event in self.owner_script["events"]:
            if event["type"] == "price_change" and event.get("product_id") == product_id:
                return event
        return None

    def discount_decision(self, team_id: str) -> Mapping[str, Any] | None:
        for request in self.owner_script["discount_requests"]:
            if request["team_id"] == team_id:
                return request
        return None

    def new_reply_engine(self, team_id: str) -> ReplyEngine:
        return ReplyEngine(self, self.team(team_id))


def load_market(
    root: str | Path = MARKET_DIR,
    *,
    schema_dir: str | Path | None = None,
) -> Market:
    """Load, validate and index ``market.json``, ``cycle.json`` and ``owner_script.json``.

    ``root`` defaults to this package directory.  When ``schema_dir`` is
    omitted the loader uses ``<root>/schema`` if present, otherwise the
    package's own schema directory.
    """

    base = Path(root)
    resolved_schema = Path(schema_dir) if schema_dir is not None else base / "schema"
    if not resolved_schema.is_dir():
        resolved_schema = SCHEMA_DIR
    market = _load_json(base / MARKET_FILE)
    cycle = _load_json(base / CYCLE_FILE)
    owner_script = _load_json(base / OWNER_SCRIPT_FILE)
    validate_bundle(market, cycle, owner_script, schema_dir=resolved_schema)
    return Market(market, cycle, owner_script)
