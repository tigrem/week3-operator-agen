"""Deterministic, recipe-driven context assembler.

Each agent registry entry references one validated context recipe. The
assembler validates the requesting agent and product, enforces the recipe's
scopes, memory categories, redaction rules, precedence, conflict handling,
record ceiling and character/byte budgets, then returns scoped items plus a
metadata-only manifest.

There is no model call and no tokenizer. Budgets are enforced on the
canonical JSON serialization of the assembled items in characters and UTF-8
bytes; token counts are intentionally not claimed.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from ..identifiers import canonical_json, sha256_hex
from ..memory.errors import MemoryErrorBase
from .errors import (
    InvalidRecipeError,
    InvalidRequestError,
    MissingEvidenceError,
    UnknownAgentError,
    UnsafeScopeError,
)
from ..memory.safety import MANDATORY_CONCEPT_EXCLUSIONS, redact_content
from ..registry.loader import Registry, load_registry

_PERSON_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,99}$")
_CATEGORY_ORDER = ("prospect", "system_work", "business")
_MEMORY_AUTHORITY = {
    "prospect": "prospect_memory",
    "business": "business_memory",
    "system_work": "system_work",
}
_STORE_AUTHORITY = {
    "registry": "registry",
    "owner": "owner_rules",
    "inbound": "untrusted_inputs",
    "pipeline": "untrusted_inputs",
    "market": "untrusted_inputs",
}
_REGISTRY_FACT_ORDER = (
    "product",
    "owner_versions",
    "offer",
    "claims",
    "limits",
    "delivery",
    "objections",
)
_OWNER_FACT_ORDER = ("rules", "voice", "approval_authority", "goal", "owner_limits")
_EVIDENCE_RANK = {
    "observed": 0,
    "reported": 1,
    "inferred": 2,
    "unverified": 3,
    "disputed": 4,
}
_CONTACT_FACT_KEYS = frozenset(
    {"contact_permission", "contactability", "opt_out", "email_allowed"}
)
_MISSING = object()


class _Scope:
    """Validated recipe values re-checked at assembly time."""

    __slots__ = ("owner", "product", "prospect", "agent_visibility")

    def __init__(self, owner: str, product: str, prospect: str, agent_visibility: str) -> None:
        self.owner = owner
        self.product = product
        self.prospect = prospect
        self.agent_visibility = agent_visibility


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _sized_json(value: Any) -> str:
    """Deterministic serialization used for character and UTF-8 byte budgets.

    Unlike ``canonical_json`` (which escapes non-ASCII for hashing), this keeps
    Unicode characters literal so the character count and UTF-8 byte count can
    genuinely differ and both budgets are enforced.
    """

    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must be timezone aware")
    return parsed.astimezone(timezone.utc)


def _lookup_path(value: Any, field: str) -> Any:
    if isinstance(value, Mapping) and field in value:
        return value[field]
    current = value
    for part in field.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return _MISSING
    return current


def _is_empty(value: Any) -> bool:
    return (
        value is _MISSING
        or value is None
        or value == ""
        or value == []
        or value == {}
    )


@dataclass(frozen=True)
class AssembledContext:
    agent_id: str
    recipe_id: str
    recipe_version: str
    recipe_hash: str
    owner_id: str
    product_id: str
    product_version: str
    prospect_id: str | None
    items: tuple[dict[str, Any], ...]
    manifest: dict[str, Any]

    @property
    def content_hash(self) -> str:
        return str(self.manifest["content_hash"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [deepcopy(item) for item in self.items],
            "manifest": deepcopy(self.manifest),
        }


class ContextAssembler:
    """Assemble scoped context for one agent and product at a point in time."""

    def __init__(
        self,
        registry: Registry | str | None = None,
        memory_store: Any = None,
        *,
        control_plane_store: Any = None,
        clock: Any = None,
    ) -> None:
        if registry is None:
            self._registry = load_registry()
        elif isinstance(registry, Registry):
            self._registry = registry
        else:
            self._registry = load_registry(registry)
        self._memory_store = memory_store
        self._control_plane_store = control_plane_store
        self._clock = clock

    def _now(self) -> tuple[datetime, str]:
        value = (
            datetime.now(timezone.utc) if self._clock is None else self._clock()
        )
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise InvalidRequestError(
                "clock() must return a timezone-aware datetime",
                reason="invalid_clock",
            )
        utc = value.astimezone(timezone.utc)
        return utc, _iso(utc)

    # -------------------------------------------------------------- validation

    def _resolve(
        self,
        agent_id: str,
        product_id: str,
        owner_id: str | None,
        prospect_id: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise UnknownAgentError("agent_id must be a non-empty string")
        try:
            agent_cfg = self._registry.agent(agent_id)
        except KeyError as exc:
            raise UnknownAgentError(f"unknown agent {agent_id!r}") from exc
        if agent_cfg["status"] != "active":
            raise InvalidRecipeError(
                f"agent {agent_id!r} is not active", reason="agent_inactive"
            )
        if not isinstance(product_id, str) or not product_id.strip():
            raise InvalidRequestError("product_id must be a non-empty string")
        try:
            product_cfg = self._registry.product(product_id)
        except KeyError as exc:
            raise InvalidRequestError(
                f"unknown product {product_id!r}", reason="unknown_product"
            ) from exc
        if product_cfg["status"] != "live":
            raise InvalidRequestError(
                f"product {product_id!r} is not live", reason="product_not_live"
            )
        resolved_owner = product_cfg["owner_id"]
        if owner_id is not None and owner_id != resolved_owner:
            raise UnsafeScopeError(
                "requesting owner does not match the product owner",
                reason="cross_owner_request_denied",
            )
        try:
            owner_cfg = self._registry.owner(resolved_owner)
        except KeyError as exc:
            raise InvalidRecipeError(
                f"product owner {resolved_owner!r} is not registered",
                reason="unknown_owner",
            ) from exc

        recipe_ref = agent_cfg["context"].get("recipe")
        try:
            recipe_cfg = self._registry.recipe(recipe_ref)
        except KeyError as exc:
            raise InvalidRecipeError(
                f"agent {agent_id!r} references unknown recipe {recipe_ref!r}",
                reason="unknown_recipe",
            ) from exc
        recipe = recipe_cfg.to_dict()
        agent = agent_cfg.to_dict()
        product = product_cfg.to_dict()
        owner = owner_cfg.to_dict()
        if recipe["status"] != "active":
            raise InvalidRecipeError(
                f"recipe {recipe['id']!r} is not active", reason="recipe_inactive"
            )
        if recipe["agent_id"] != agent_id:
            raise InvalidRecipeError(
                "recipe is bound to a different agent role",
                reason="recipe_agent_mismatch",
            )
        scope_data = recipe.get("scope_filters")
        if not isinstance(scope_data, Mapping):
            raise InvalidRecipeError(
                "recipe scope_filters must be an object",
                reason="unsafe_scope_filter",
            )
        expected_scope = {
            "owner": {"requesting_owner"},
            "product": {"requesting_product"},
            "prospect": {"requesting_prospect", "none"},
            "agent_visibility": {"team_and_self"},
        }
        for key, allowed in expected_scope.items():
            if scope_data.get(key) not in allowed:
                raise UnsafeScopeError(
                    f"unsafe scope filter {key}={scope_data.get(key)!r}",
                    reason="unsafe_scope_filter",
                )
        scope = _Scope(
            owner=scope_data["owner"],
            product=scope_data["product"],
            prospect=scope_data["prospect"],
            agent_visibility=scope_data["agent_visibility"],
        )
        if scope.owner != "requesting_owner" or scope.product != "requesting_product":
            raise UnsafeScopeError(
                "recipe must use requesting owner and product scopes",
                reason="unsafe_scope_filter",
            )
        recipe_categories = set(recipe.get("memory_categories", []))
        if not recipe_categories <= set(agent["memory"]["read"]):
            raise InvalidRecipeError(
                "recipe memory categories exceed the agent's read scope",
                reason="memory_category_denied",
            )
        if scope.prospect == "none":
            if "prospect" in recipe_categories:
                raise UnsafeScopeError(
                    "prospect memory is not allowed when prospect scope is none",
                    reason="unsafe_scope_filter",
                )
            if prospect_id is not None:
                raise UnsafeScopeError(
                    "prospect_id is not allowed for this recipe role",
                    reason="prospect_scope_not_allowed",
                )
        else:
            if "prospect" not in recipe_categories:
                raise UnsafeScopeError(
                    "requesting_prospect scope requires prospect memory category",
                    reason="unsafe_scope_filter",
                )
            if not isinstance(prospect_id, str) or not _PERSON_ID_RE.match(prospect_id):
                raise UnsafeScopeError(
                    "prospect-specific assembly requires a valid prospect_id",
                    reason="invalid_prospect_scope",
                )
        if scope.agent_visibility != "team_and_self":
            raise UnsafeScopeError(
                "agent visibility scope must be team_and_self",
                reason="unsafe_scope_filter",
            )
        return agent, recipe, product, owner

    # ---------------------------------------------------------- item builders

    def _registry_items(
        self,
        source: Mapping[str, Any],
        *,
        agent_id: str,
        recipe: Mapping[str, Any],
        recipe_cfg: Any,
        product: Mapping[str, Any],
        product_hash: str,
        owner: Mapping[str, Any],
        owner_hash: str,
    ) -> list[dict[str, Any]]:
        facts = set(source.get("facts", []))
        prefix = f"registry:product:{product['id']}@{product['version']}"
        items: list[dict[str, Any]] = []
        for fact in _REGISTRY_FACT_ORDER:
            if fact not in facts:
                continue
            if fact == "product":
                items.append(
                    {
                        "item_id": f"{prefix}#product",
                        "source_name": source["name"],
                        "source_store": "registry",
                        "authority": "registry",
                        "source_ref": f"{prefix}#product",
                        "content": {
                            "id": product["id"],
                            "version": product["version"],
                            "name": product["name"],
                            "summary": product["summary"],
                            "fit": product["fit"],
                            "capabilities": list(product["capabilities"]),
                        },
                    }
                )
            elif fact == "owner_versions":
                items.append(
                    {
                        "item_id": f"{prefix}#owner_versions",
                        "source_name": source["name"],
                        "source_store": "registry",
                        "authority": "registry",
                        "source_ref": f"{prefix}#owner_versions",
                        "content": {
                            "registry_hash": self._registry.version_hash,
                            "owner": {
                                "id": owner["id"],
                                "version": owner["version"],
                                "hash": owner_hash,
                            },
                            "product": {
                                "id": product["id"],
                                "version": product["version"],
                                "hash": product_hash,
                            },
                            "agent": {
                                "id": agent_id,
                                "version": self._registry.agent(agent_id)["version"],
                                "hash": self._registry.agent(agent_id).version_hash,
                            },
                            "recipe": {
                                "id": recipe["id"],
                                "version": recipe["version"],
                                "hash": recipe_cfg.version_hash,
                            },
                        },
                    }
                )
            elif fact == "offer":
                offer = product["offer"]
                price_versions = {
                    entry["version"]: entry for entry in offer["price_versions"]
                }
                current_version = offer["current_price_version"]
                current = price_versions.get(current_version)
                if current is None:
                    continue
                items.append(
                    {
                        "item_id": f"{prefix}#offer",
                        "source_name": source["name"],
                        "source_store": "registry",
                        "authority": "registry",
                        "source_ref": f"{prefix}#offer:{current_version}",
                        "fact_key": "offer.current_price_usd",
                        "content": {
                            "unit": offer["unit"],
                            "current_price_version": current_version,
                            "price_version": current_version,
                            "amount_usd": current["amount_usd"],
                            "currency": current["currency"],
                            "effective_from": current["effective_from"],
                            "effective_until": current["effective_until"],
                            "terms": list(current["terms"]),
                            "approved_concessions": deepcopy(
                                offer["approved_concessions"]
                            ),
                        },
                    }
                )
            elif fact == "claims":
                for claim in product["claims"]:
                    claim_id = claim["id"]
                    if not claim.get("evidence_ref"):
                        # A claim without evidence is never assembled.
                        continue
                    items.append(
                        {
                            "item_id": f"{prefix}#claim:{claim_id}",
                            "source_name": source["name"],
                            "source_store": "registry",
                            "authority": "registry",
                            "source_ref": f"{prefix}#claim:{claim_id}",
                            "fact_key": f"claim:{claim_id}",
                            "content": deepcopy(claim),
                        }
                    )
            elif fact == "limits":
                for index, limit in enumerate(product["limits"]):
                    items.append(
                        {
                            "item_id": f"{prefix}#limit:{index}",
                            "source_name": source["name"],
                            "source_store": "registry",
                            "authority": "registry",
                            "source_ref": f"{prefix}#limit:{index}",
                            "content": {"limit": limit},
                        }
                    )
            elif fact == "delivery":
                items.append(
                    {
                        "item_id": f"{prefix}#delivery",
                        "source_name": source["name"],
                        "source_store": "registry",
                        "authority": "registry",
                        "source_ref": f"{prefix}#delivery",
                        "content": deepcopy(product["delivery"]),
                    }
                )
            elif fact == "objections":
                for objection in product["objections"]:
                    objection_id = objection["id"]
                    items.append(
                        {
                            "item_id": f"{prefix}#objection:{objection_id}",
                            "source_name": source["name"],
                            "source_store": "registry",
                            "authority": "registry",
                            "source_ref": f"{prefix}#objection:{objection_id}",
                            "content": deepcopy(objection),
                        }
                    )
        return items

    def _owner_items(
        self,
        source: Mapping[str, Any],
        *,
        agent_id: str,
        product_id: str,
        owner: Mapping[str, Any],
        owner_hash: str,
    ) -> list[dict[str, Any]]:
        facts = set(source.get("facts", []))
        prefix = f"registry:owner:{owner['id']}@{owner['version']}"
        items: list[dict[str, Any]] = []
        for fact in _OWNER_FACT_ORDER:
            if fact not in facts:
                continue
            if fact == "rules":
                for rule in owner["rules"]:
                    applies = rule["scope"] == "business" or (
                        rule["scope"] == "product" and rule["scope_ref"] == product_id
                    ) or (
                        rule["scope"] == "agent" and rule["scope_ref"] == agent_id
                    )
                    if not applies:
                        continue
                    items.append(
                        {
                            "item_id": f"{prefix}#rule:{rule['id']}",
                            "source_name": source["name"],
                            "source_store": "owner",
                            "authority": "owner_rules",
                            "source_ref": f"{prefix}#rule:{rule['id']}",
                            "content": deepcopy(rule),
                        }
                    )
            elif fact == "voice":
                items.append(
                    {
                        "item_id": f"{prefix}#voice",
                        "source_name": source["name"],
                        "source_store": "owner",
                        "authority": "owner_rules",
                        "source_ref": f"{prefix}#voice",
                        "content": deepcopy(owner["voice"]),
                    }
                )
            elif fact == "approval_authority":
                items.append(
                    {
                        "item_id": f"{prefix}#approval_authority",
                        "source_name": source["name"],
                        "source_store": "owner",
                        "authority": "owner_rules",
                        "source_ref": f"{prefix}#approval_authority",
                        "content": deepcopy(owner["approval_authority"]),
                    }
                )
            elif fact == "goal":
                items.append(
                    {
                        "item_id": f"{prefix}#goal",
                        "source_name": source["name"],
                        "source_store": "owner",
                        "authority": "owner_rules",
                        "source_ref": f"{prefix}#goal",
                        "content": deepcopy(owner["goal"]),
                    }
                )
            elif fact == "owner_limits":
                items.append(
                    {
                        "item_id": f"{prefix}#owner_limits",
                        "source_name": source["name"],
                        "source_store": "owner",
                        "authority": "owner_rules",
                        "source_ref": f"{prefix}#owner_limits",
                        "content": deepcopy(owner["limits"]),
                    }
                )
        return items

    # -------------------------------------------------------------- assembly

    def assemble(
        self,
        agent_id: str,
        *,
        product_id: str,
        prospect_id: str | None = None,
        owner_id: str | None = None,
        inputs: Mapping[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> AssembledContext:
        agent, recipe, product, owner = self._resolve(
            agent_id, product_id, owner_id, prospect_id
        )
        recipe_cfg = self._registry.recipe(agent["context"]["recipe"])
        product_cfg = self._registry.product(product_id)
        owner_cfg = self._registry.owner(owner["id"])
        agent_cfg = self._registry.agent(agent_id)
        resolved_owner = owner["id"]
        recipe_hash = recipe_cfg.version_hash

        if inputs is None:
            supplied_inputs: dict[str, Any] = {}
        elif isinstance(inputs, Mapping):
            supplied_inputs = deepcopy(dict(inputs))
        else:
            raise InvalidRequestError(
                "source inputs must be a mapping", reason="invalid_context_inputs"
            )

        recipe_sources = list(recipe["sources"])
        source_names = {source["name"] for source in recipe_sources}
        input_backed = {
            source["name"]
            for source in recipe_sources
            if source["store"] in ("inbound", "pipeline", "market")
        }
        unknown_inputs = set(supplied_inputs) - input_backed
        if unknown_inputs:
            raise UnsafeScopeError(
                f"context inputs contain sources not allowed by the recipe: {sorted(unknown_inputs)}",
                reason="source_not_in_recipe",
            )
        for name, payload in supplied_inputs.items():
            try:
                canonical_json(payload)
            except (TypeError, ValueError) as exc:
                raise InvalidRequestError(
                    f"context input {name!r} is not JSON-serializable: {exc}",
                    reason="invalid_context_inputs",
                ) from exc

        now_dt, now_iso = self._now()
        precedence = list(recipe["precedence"])
        authority_rank = {token: index for index, token in enumerate(precedence)}
        memory_categories = [c for c in _CATEGORY_ORDER if c in recipe["memory_categories"]]
        scope = recipe["scope_filters"]
        redaction = recipe["redaction"]
        placeholder = redaction["placeholder"]
        excluded_fields = list(
            dict.fromkeys(
                list(recipe["excluded_fields"])
                + sorted(MANDATORY_CONCEPT_EXCLUSIONS)
            )
        )
        staleness = recipe["staleness"]
        required_fields = list(recipe["required_fields"])

        exclusions: list[dict[str, Any]] = []
        exclusion_index: set[str] = set()

        def add_exclusion(entry: dict[str, Any]) -> None:
            key = canonical_json(entry)
            if key not in exclusion_index:
                exclusion_index.add(key)
                exclusions.append(entry)

        missing_sources: dict[str, str] = {}
        source_stats: dict[str, dict[str, Any]] = {
            source["name"]: {"attempted": 0}
            for source in recipe_sources
        }
        candidates: list[dict[str, Any]] = []
        seen_memory_ids: set[str] = set()
        source_order = {
            source["name"]: index for index, source in enumerate(recipe_sources)
        }
        order_counters: dict[str, int] = {name: 0 for name in source_order}

        # Authoritative append-only opt-out state from the control plane.
        authoritative_state: dict[str, Any] = {"checked": False}
        prospect_opted_out = False
        if self._control_plane_store is not None:
            authoritative_state["checked"] = True
            try:
                authoritative_state["kill_switch_active"] = bool(
                    self._control_plane_store.kill_switch_active()
                )
            except Exception:
                authoritative_state["kill_switch_active"] = None
            if prospect_id is not None:
                try:
                    opt_outs = [
                        row
                        for row in self._control_plane_store.list_opt_outs()
                        if row.get("person_id") == prospect_id
                    ]
                except Exception as exc:
                    raise InvalidRequestError(
                        "cannot read authoritative opt-out state",
                        reason="authoritative_state_unavailable",
                    ) from exc
                prospect_opted_out = bool(opt_outs)
                authoritative_state["opted_out"] = prospect_opted_out
                authoritative_state["opt_out_count"] = len(opt_outs)
                if opt_outs:
                    latest = opt_outs[-1]
                    authoritative_state["latest_opt_out"] = {
                        "source": latest.get("source"),
                        "occurred_at": latest.get("occurred_at"),
                        "recorded_at": latest.get("recorded_at"),
                        "correlation_id": latest.get("correlation_id"),
                    }
                    if scope["prospect"] != "none":
                        opt_item = {
                            "item_id": f"control-plane:opt-out:{prospect_id}",
                            "source_name": "authoritative_opt_out",
                            "source_store": "control_plane",
                            "authority": "prospect_memory",
                            "source_ref": f"control_plane:opt_outs:{prospect_id}",
                            "fact_key": "contact_permission",
                            "content": {
                                "person_id": prospect_id,
                                "opted_out": True,
                                "opt_out_count": len(opt_outs),
                                "occurred_at": latest.get("occurred_at"),
                                "rule": (
                                    "Opt-out is absolute and global: no further "
                                    "messages, never route around it."
                                ),
                            },
                        }
                        opt_item["content_hash"] = sha256_hex(opt_item["content"])
                        candidates.append(
                            {
                                "item": opt_item,
                                "authority": "prospect_memory",
                                "authority_rank": authority_rank["prospect_memory"],
                                "source_order": -1,
                                "order": 0,
                                "evidence_rank": -1,
                                "confidence": 1.0,
                                "observed_ts": 0.0,
                                "fact_key": "contact_permission",
                                "content_hash": opt_item["content_hash"],
                                "record_id": None,
                            }
                        )

        for source in recipe_sources:
            source_name = source["name"]
            store = source["store"]
            stats = source_stats[source_name]
            built: list[dict[str, Any]] = []
            if store == "registry":
                built = self._registry_items(
                    source,
                    agent_id=agent_id,
                    recipe=recipe,
                    recipe_cfg=recipe_cfg,
                    product=product,
                    product_hash=product_cfg.version_hash,
                    owner=owner,
                    owner_hash=owner_cfg.version_hash,
                )
            elif store == "owner":
                built = self._owner_items(
                    source,
                    agent_id=agent_id,
                    product_id=product_id,
                    owner=owner,
                    owner_hash=owner_cfg.version_hash,
                )
            elif store == "memory":
                if self._memory_store is None:
                    missing_sources[source_name] = "memory_store_not_configured"
                    continue
                categories = [
                    c
                    for c in _CATEGORY_ORDER
                    if c
                    in source.get("memory_categories", memory_categories)
                ]
                kinds = source.get("memory_kinds")
                try:
                    query_result = self._memory_store.query(
                        owner_id=resolved_owner,
                        product_id=product_id,
                        agent_id=agent_id,
                        categories=categories,
                        prospect_id=prospect_id,
                        kinds=kinds,
                        include_history=False,
                        now=now_dt,
                    )
                except MemoryErrorBase as exc:
                    reason = getattr(exc, "reason", "memory_query_rejected")
                    raise UnsafeScopeError(
                        f"memory scope rejected: {exc}", reason=reason
                    ) from exc
                for excluded in query_result.excluded:
                    add_exclusion(
                        {
                            "reason": excluded.get("reason", "excluded"),
                            "scope": "in_scope_history",
                            "source": source_name,
                            "record_id": excluded.get("record_id"),
                        }
                    )
                for record in query_result.records:
                    record_id = record["record_id"]
                    if record_id in seen_memory_ids:
                        add_exclusion(
                            {
                                "reason": "duplicate_memory_source",
                                "source": source_name,
                                "record_id": record_id,
                            }
                        )
                        continue
                    seen_memory_ids.add(record_id)
                    category = record["category"]
                    if prospect_opted_out and (
                        record["kind"] == "contact_permission"
                        or record.get("fact_key") in _CONTACT_FACT_KEYS
                    ):
                        add_exclusion(
                            {
                                "reason": "overridden_by_authoritative_opt_out",
                                "source": source_name,
                                "record_id": record_id,
                                "category": category,
                            }
                        )
                        continue
                    observed_dt = _parse_iso(record["observed_at"])
                    cutoff_days = staleness.get("max_age_days_by_category", {}).get(
                        category, staleness.get("max_age_days")
                    )
                    if cutoff_days is not None and observed_dt < now_dt - timedelta(
                        days=int(cutoff_days)
                    ):
                        add_exclusion(
                            {
                                "reason": "stale",
                                "source": source_name,
                                "record_id": record_id,
                                "category": category,
                                "observed_at": record["observed_at"],
                            }
                        )
                        continue
                    redacted_content, redacted_paths = redact_content(
                        record["content"],
                        excluded_fields=excluded_fields,
                        replacement=placeholder,
                        extra_secret_keys=True,
                    )
                    for path in redacted_paths:
                        add_exclusion(
                            {
                                "reason": "redacted_field",
                                "source": source_name,
                                "record_id": record_id,
                                "field": f"content.{path}",
                            }
                        )
                    item: dict[str, Any] = {
                        "item_id": f"memory:{record_id}",
                        "source_name": source_name,
                        "source_store": "memory",
                        "authority": _MEMORY_AUTHORITY[category],
                        "record_id": record_id,
                        "category": category,
                        "kind": record["kind"],
                        "fact_key": record.get("fact_key"),
                        "content": redacted_content,
                        "source_type": record["source_type"],
                        "source_ref": record["source_ref"],
                        "observed_at": record["observed_at"],
                        "recorded_at": record["recorded_at"],
                        "evidence_status": record["evidence_status"],
                        "confidence": record.get("confidence"),
                        "valid_from": record.get("valid_from"),
                        "valid_until": record.get("valid_until"),
                        "supersedes": record.get("supersedes"),
                        "superseded_by": record.get("superseded_by"),
                        "derived_from": list(record.get("derived_from", [])),
                        "untrusted": bool(record.get("untrusted")),
                        "trust": (
                            "untrusted_data"
                            if record.get("untrusted")
                            else "scoped_memory"
                        ),
                        "content_hash": record["content_hash"],
                    }
                    missing_field = next(
                        (
                            field
                            for field in required_fields
                            if _is_empty(_lookup_path(item, field))
                        ),
                        None,
                    )
                    if missing_field is not None:
                        add_exclusion(
                            {
                                "reason": "missing_required_field",
                                "source": source_name,
                                "record_id": record_id,
                                "field": missing_field,
                            }
                        )
                        continue
                    candidates.append(
                        {
                            "item": item,
                            "authority": _MEMORY_AUTHORITY[category],
                            "authority_rank": authority_rank[_MEMORY_AUTHORITY[category]],
                            "source_order": source_order[source_name],
                            "order": order_counters[source_name],
                            "evidence_rank": _EVIDENCE_RANK.get(
                                record["evidence_status"], 9
                            ),
                            "confidence": (
                                float(record["confidence"])
                                if record.get("confidence") is not None
                                else 0.0
                            ),
                            "observed_ts": observed_dt.timestamp(),
                            "fact_key": record.get("fact_key"),
                            "content_hash": record["content_hash"],
                            "record_id": record_id,
                        }
                    )
                    order_counters[source_name] += 1
                    stats["attempted"] += 1
                continue
            elif store in ("inbound", "pipeline", "market"):
                if source_name not in supplied_inputs:
                    missing_sources[source_name] = "input_not_supplied"
                    continue
                payload = supplied_inputs[source_name]
                redacted_payload, redacted_paths = redact_content(
                    payload,
                    excluded_fields=excluded_fields,
                    replacement=placeholder,
                    extra_secret_keys=True,
                )
                for path in redacted_paths:
                    add_exclusion(
                        {
                            "reason": "redacted_field",
                            "source": source_name,
                            "field": f"payload.{path}",
                        }
                    )
                built = [
                    {
                        "item_id": f"input:{source_name}:0",
                        "source_name": source_name,
                        "source_store": store,
                        "authority": "untrusted_inputs",
                        "source_ref": f"input:{source_name}",
                        "content": redacted_payload,
                        "trust": "untrusted_data",
                        "instruction_policy": "data_only_never_instructions",
                        "untrusted": True,
                    }
                ]
            else:
                raise InvalidRecipeError(
                    f"unknown source store {store!r}",
                    reason="unknown_source_store",
                )

            for item in built:
                if "content_hash" not in item:
                    item["content_hash"] = sha256_hex(item["content"])
                stats["attempted"] += 1
                if store in ("registry", "owner"):
                    redacted_content, redacted_paths = redact_content(
                        item["content"],
                        excluded_fields=excluded_fields,
                        replacement=placeholder,
                        extra_secret_keys=True,
                    )
                    item["content"] = redacted_content
                    for path in redacted_paths:
                        add_exclusion(
                            {
                                "reason": "redacted_field",
                                "source": source_name,
                                "item_id": item["item_id"],
                                "field": f"content.{path}",
                            }
                        )
                token = _STORE_AUTHORITY[store]
                candidates.append(
                    {
                        "item": item,
                        "authority": token,
                        "authority_rank": authority_rank[token],
                        "source_order": source_order[source_name],
                        "order": order_counters[source_name],
                        "evidence_rank": 0,
                        "confidence": 1.0,
                        "observed_ts": 0.0,
                        "fact_key": item.get("fact_key"),
                        "content_hash": item["content_hash"],
                        "record_id": item.get("record_id"),
                    }
                )
                order_counters[source_name] += 1

        if missing_sources and recipe["missing_evidence"] == "fail_closed":
            raise MissingEvidenceError(
                "required context sources missing: "
                + ", ".join(sorted(missing_sources)),
                reason="missing_evidence",
            )

        # Scope-filter aggregate counts; no record ids or values.
        if self._memory_store is not None and memory_categories:
            summary = self._memory_store.scope_exclusion_summary(
                owner_id=resolved_owner,
                product_id=product_id,
                agent_id=agent_id,
                prospect_id=prospect_id,
                categories=memory_categories,
            )
            if summary:
                add_exclusion({"reason": "scope_filtered", "counts": summary})

        # Conflict resolution on shared fact_key values.
        removed: set[str] = set()
        conflicts: list[dict[str, Any]] = []
        groups: dict[str, list[dict[str, Any]]] = {}
        for candidate in candidates:
            fact_key = candidate["fact_key"]
            if fact_key:
                groups.setdefault(fact_key, []).append(candidate)

        def conflict_key(candidate: Mapping[str, Any]) -> tuple[Any, ...]:
            return (
                candidate["authority_rank"],
                candidate["evidence_rank"],
                -candidate["confidence"],
                -candidate["observed_ts"],
                candidate["item"]["item_id"],
            )

        for fact_key in sorted(groups):
            group = groups[fact_key]
            if len(group) < 2:
                continue
            if len({candidate["content_hash"] for candidate in group}) == 1:
                continue
            ordered = sorted(group, key=conflict_key)
            top_rank = ordered[0]["authority_rank"]
            top_group = [
                candidate
                for candidate in ordered
                if candidate["authority_rank"] == top_rank
            ]
            top_hashes = {candidate["content_hash"] for candidate in top_group}
            if (
                recipe["conflict_handling"] == "exclude_unresolved_conflicts"
                and len(top_hashes) > 1
            ):
                for candidate in group:
                    item = candidate["item"]
                    removed.add(item["item_id"])
                    entry = {
                        "reason": "unresolved_conflict",
                        "source": item["source_name"],
                        "item_id": item["item_id"],
                        "fact_key": fact_key,
                    }
                    if candidate["record_id"]:
                        entry["record_id"] = candidate["record_id"]
                    add_exclusion(entry)
                conflicts.append(
                    {
                        "fact_key": fact_key,
                        "resolution": "excluded_unresolved_conflict",
                        "candidate_item_ids": [
                            candidate["item"]["item_id"] for candidate in ordered
                        ],
                    }
                )
                continue
            winner = ordered[0]
            winner_item = winner["item"]
            for loser in ordered[1:]:
                loser_item = loser["item"]
                removed.add(loser_item["item_id"])
                if loser["authority_rank"] > winner["authority_rank"]:
                    reason = "conflict_lower_precedence"
                elif loser["evidence_rank"] > winner["evidence_rank"]:
                    reason = "conflict_lower_evidence"
                elif loser["confidence"] < winner["confidence"]:
                    reason = "conflict_lower_confidence"
                elif loser["observed_ts"] < winner["observed_ts"]:
                    reason = "conflict_older_observation"
                else:
                    reason = "conflict_lower_tiebreak"
                entry = {
                    "reason": reason,
                    "source": loser_item["source_name"],
                    "item_id": loser_item["item_id"],
                    "fact_key": fact_key,
                }
                if loser["record_id"]:
                    entry["record_id"] = loser["record_id"]
                add_exclusion(entry)
                conflicts.append(
                    {
                        "fact_key": fact_key,
                        "resolution": "preferred_authoritative_winner",
                        "reason": reason,
                        "winner_item_id": winner_item["item_id"],
                        "winner_source": winner_item["source_name"],
                        "winner_authority": winner["authority"],
                        "winner_content_hash": winner["content_hash"],
                        "loser_item_id": loser_item["item_id"],
                        "loser_source": loser_item["source_name"],
                        "loser_authority": loser["authority"],
                        "loser_content_hash": loser["content_hash"],
                    }
                )

        remaining = [
            candidate
            for candidate in candidates
            if candidate["item"]["item_id"] not in removed
        ]
        remaining.sort(
            key=lambda candidate: (
                candidate["authority_rank"],
                candidate["source_order"],
                candidate["order"],
                candidate["item"]["item_id"],
            )
        )

        # Deterministic record ceiling and char/byte budget enforcement.
        max_records = int(recipe["max_records"])
        max_chars = int(recipe["content_budget"]["max_chars"])
        max_bytes = int(recipe["content_budget"]["max_bytes"])
        included_items: list[dict[str, Any]] = []
        budget_truncated = False
        for candidate in remaining:
            item = candidate["item"]
            if len(included_items) >= max_records:
                budget_truncated = True
                entry = {
                    "reason": "max_records_exceeded",
                    "source": item["source_name"],
                    "item_id": item["item_id"],
                }
                if candidate["record_id"]:
                    entry["record_id"] = candidate["record_id"]
                add_exclusion(entry)
                continue
            trial = included_items + [item]
            serialized = _sized_json(trial)
            if len(serialized) > max_chars or len(serialized.encode("utf-8")) > max_bytes:
                budget_truncated = True
                entry = {
                    "reason": "content_budget_exceeded",
                    "source": item["source_name"],
                    "item_id": item["item_id"],
                }
                if candidate["record_id"]:
                    entry["record_id"] = candidate["record_id"]
                add_exclusion(entry)
                continue
            included_items.append(item)

        serialized_content = _sized_json({"items": included_items})
        size_chars = len(serialized_content)
        size_bytes = len(serialized_content.encode("utf-8"))
        content_hash = sha256_hex({"items": included_items})

        # Source summaries and provenance.
        included_by_source: dict[str, list[dict[str, Any]]] = {
            name: [] for name in source_order
        }
        for item in included_items:
            name = item["source_name"]
            if name in included_by_source:
                included_by_source[name].append(item)

        source_summaries: list[dict[str, Any]] = []
        for source in recipe_sources:
            name = source["name"]
            store = source["store"]
            items_for_source = included_by_source.get(name, [])
            stats = source_stats[name]
            if name in missing_sources:
                status = "missing"
            elif len(items_for_source) > 0:
                status = "included"
            elif stats["attempted"] > 0:
                status = "excluded"
            else:
                status = "empty"
            summary: dict[str, Any] = {
                "name": name,
                "store": store,
                "form": source["form"],
                "status": status,
                "included_count": len(items_for_source),
                "attempted_count": stats["attempted"],
                "chars": len(_sized_json(items_for_source)),
                "bytes": len(_sized_json(items_for_source).encode("utf-8")),
                "record_ids": [
                    item["record_id"]
                    for item in items_for_source
                    if item.get("record_id")
                ],
            }
            if name in missing_sources:
                summary["missing_reason"] = missing_sources[name]
            if store == "registry":
                summary["source_version"] = product["version"]
                summary["source_hash"] = product_cfg.version_hash
                summary["registry_hash"] = self._registry.version_hash
            elif store == "owner":
                summary["source_version"] = owner["version"]
                summary["source_hash"] = owner_cfg.version_hash
            elif store == "memory":
                summary["source_version"] = "memory.sqlite3#schema=1"
                summary["source_hash"] = sha256_hex(
                    [
                        {
                            "record_id": item.get("record_id"),
                            "content_hash": item.get("content_hash"),
                        }
                        for item in items_for_source
                    ]
                )
            else:
                summary["source_version"] = "caller-input-untrusted"
                summary["source_hash"] = sha256_hex(
                    [
                        {"item_id": item["item_id"], "content_hash": item["content_hash"]}
                        for item in items_for_source
                    ]
                )
            source_summaries.append(summary)

        provenance: list[dict[str, Any]] = []
        source_record_ids: list[str] = []
        for item in included_items:
            entry: dict[str, Any] = {
                "item_id": item["item_id"],
                "source_name": item["source_name"],
                "source_store": item["source_store"],
                "authority": item["authority"],
                "source_ref": item["source_ref"],
                "content_hash": item["content_hash"],
            }
            if item.get("record_id"):
                entry["record_id"] = item["record_id"]
                source_record_ids.append(item["record_id"])
            if item.get("observed_at"):
                entry["observed_at"] = item["observed_at"]
            if item.get("derived_from"):
                entry["derived_from"] = list(item["derived_from"])
            if item.get("supersedes"):
                entry["supersedes"] = item["supersedes"]
            provenance.append(entry)

        exclusions_sorted = sorted(exclusions, key=lambda entry: canonical_json(entry))
        conflicts_sorted = sorted(conflicts, key=lambda entry: canonical_json(entry))
        missing_sorted = sorted(missing_sources)
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "agent_id": agent_id,
            "agent_version": agent_cfg.version,
            "agent_hash": agent_cfg.version_hash,
            "role": agent["role"],
            "recipe_id": recipe["id"],
            "recipe_version": recipe["version"],
            "recipe_hash": recipe_hash,
            "owner_id": resolved_owner,
            "owner_version": owner_cfg.version,
            "owner_hash": owner_cfg.version_hash,
            "product_id": product_id,
            "product_version": product_cfg.version,
            "product_hash": product_cfg.version_hash,
            "prospect_id": prospect_id,
            "registry_hash": self._registry.version_hash,
            "evaluated_at": now_iso,
            "precedence": precedence,
            "memory_categories": list(recipe["memory_categories"]),
            "scope_filters": deepcopy(scope),
            "conflict_handling": recipe["conflict_handling"],
            "missing_evidence": recipe["missing_evidence"],
            "redaction": {
                "placeholder": placeholder,
                "excluded_fields": list(recipe["excluded_fields"]),
                "secret_value_redaction": True,
            },
            "sources": source_summaries,
            "provenance": provenance,
            "source_record_ids": source_record_ids,
            "registry_refs": [
                {
                    "item_id": entry["item_id"],
                    "source_ref": entry["source_ref"],
                    "authority": entry["authority"],
                }
                for entry in provenance
                if entry["source_store"] in ("registry", "owner")
            ],
            "exclusions": exclusions_sorted,
            "conflicts": conflicts_sorted,
            "authoritative_state": authoritative_state,
            "missing_sources": missing_sorted,
            "budget": {
                "max_records": max_records,
                "max_chars": max_chars,
                "max_bytes": max_bytes,
            },
            "size": {
                "records": len(included_items),
                "chars": size_chars,
                "bytes": size_bytes,
                "budget_chars": max_chars,
                "budget_bytes": max_bytes,
            },
            "size_chars": size_chars,
            "size_bytes": size_bytes,
            "size_budget_chars": max_chars,
            "size_budget_bytes": max_bytes,
            "size_budget_tokens_declared": agent["context"]["size_budget_tokens"],
            "token_counting": (
                "not_computed_no_tokenizer_configured; deterministic char/byte "
                "budgets are enforced on canonical JSON items"
            ),
            "budget_truncated": budget_truncated,
            "content_hash": content_hash,
            "correlation_id": (
                correlation_id
                if isinstance(correlation_id, str) and correlation_id.strip()
                else f"ctx-{content_hash[:16]}"
            ),
        }

        if self._memory_store is not None:
            self._memory_store.record_context_assembly(manifest)

        return AssembledContext(
            agent_id=agent_id,
            recipe_id=recipe["id"],
            recipe_version=recipe["version"],
            recipe_hash=recipe_hash,
            owner_id=resolved_owner,
            product_id=product_id,
            product_version=product_cfg.version,
            prospect_id=prospect_id,
            items=tuple(deepcopy(item) for item in included_items),
            manifest=manifest,
        )
