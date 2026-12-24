"""Load and cross-validate owner, product and agent registry entries."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from ..identifiers import sha256_hex
from .errors import (
    DuplicateIdentifierError,
    InvalidReferenceError,
    RegistryError,
    SchemaValidationError,
    UnsafeConfigurationError,
)
from .schema import SchemaValidator, _validate_schema_definition

DEFAULT_REGISTRY_DIR = Path(__file__).resolve().parents[2] / "registries"

_KINDS = ("owner", "product", "agent", "recipe")
_SCHEMA_FILES = {
    "owner": "owner.schema.json",
    "product": "product.schema.json",
    "agent": "agent.schema.json",
    "recipe": "context_recipe.schema.json",
}
_CANONICAL_PRECEDENCE = (
    "registry",
    "prospect_memory",
    "owner_rules",
    "business_memory",
    "system_work",
    "untrusted_inputs",
)
_REGISTRY_FACTS = frozenset(
    {"product", "offer", "claims", "limits", "delivery", "objections", "owner_versions"}
)
_OWNER_FACTS = frozenset(
    {"rules", "voice", "approval_authority", "goal", "owner_limits"}
)
_RECIPE_REQUIRED_EXCLUSIONS = frozenset(
    {"secrets", "raw_traces", "model_hidden_reasoning"}
)
_RECIPE_SCOPE_VALUES = {
    "owner": frozenset({"requesting_owner"}),
    "product": frozenset({"requesting_product"}),
    "prospect": frozenset({"requesting_prospect", "none"}),
    "agent_visibility": frozenset({"team_and_self"}),
}
_FORBIDDEN_DIRECT_TOOLS = frozenset(
    {
        "send_mail",
        "send_email",
        "send_message",
        "submit_order",
        "order_status",
        "calendar_invite",
        "charge_card",
        "raw_http",
        "shell",
    }
)
_FORBIDDEN_KEYS = frozenset(
    {
        "secret",
        "secrets",
        "password",
        "api_key",
        "access_token",
        "refresh_token",
        "private_key",
        "credentials",
        "client_secret",
    }
)
_SECRET_VALUE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)
_SAFE_TOOL_TIERS = frozenset({"act", "act_and_tell", "wait_for_approval", "never"})
_MEMORY_SCOPES = frozenset({"prospect", "system_work", "business"})
_SANDBOX_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.(example|test)$")
_REQUIRED_FACTORY_OPERATIONS = frozenset({"describe", "submit_order", "order_status"})


class ValidatedRecord(Mapping[str, Any]):
    """Read-only mapping wrapper for one validated registry entry."""

    entry_type = "record"

    def __init__(self, data: Mapping[str, Any], *, version_hash: str, source: str) -> None:
        self._data = deepcopy(dict(data))
        self.version_hash = version_hash
        self.source = source

    def __getitem__(self, key: str) -> Any:
        return deepcopy(self._data[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        return deepcopy(self._data.get(key, default))

    def to_dict(self) -> dict[str, Any]:
        return deepcopy(self._data)

    @property
    def id(self) -> str:
        return self._data["id"]

    @property
    def version(self) -> str:
        return self._data["version"]

    def __repr__(self) -> str:
        return f"{type(self).__name__}(id={self.id!r}, version={self.version!r})"


class OwnerConfig(ValidatedRecord):
    entry_type = "owner"


class ProductConfig(ValidatedRecord):
    entry_type = "product"


class AgentConfig(ValidatedRecord):
    entry_type = "agent"


class RecipeConfig(ValidatedRecord):
    entry_type = "recipe"


_RECORD_CLASSES = {
    "owner": OwnerConfig,
    "product": ProductConfig,
    "agent": AgentConfig,
    "recipe": RecipeConfig,
}


def _check_no_credentials(value: Any, path: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in _FORBIDDEN_KEYS:
                raise UnsafeConfigurationError(
                    f"{path}.{key}: credentials or secret fields are not allowed in registries"
                )
            _check_no_credentials(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_no_credentials(item, f"{path}[{index}]")
    elif isinstance(value, str):
        for pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(value):
                raise UnsafeConfigurationError(
                    f"{path}: value looks like a credential; registries are test-mode only"
                )


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RegistryError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RegistryError(f"invalid JSON in {path}: {exc}") from exc


class Registry:
    """Validated, version-hashed owner/product/agent registry bundle."""

    def __init__(
        self,
        owners: Mapping[str, OwnerConfig],
        products: Mapping[str, ProductConfig],
        agents: Mapping[str, AgentConfig],
        recipes: Mapping[str, RecipeConfig] | None = None,
    ) -> None:
        self._owners = dict(owners)
        self._products = dict(products)
        self._agents = dict(agents)
        self._recipes = dict(recipes or {})
        self.version_hash = sha256_hex(
            {
                "owners": {k: v.version_hash for k, v in sorted(self._owners.items())},
                "products": {k: v.version_hash for k, v in sorted(self._products.items())},
                "agents": {k: v.version_hash for k, v in sorted(self._agents.items())},
                "recipes": {k: v.version_hash for k, v in sorted(self._recipes.items())},
            }
        )

    @property
    def owners(self) -> dict[str, OwnerConfig]:
        return dict(self._owners)

    @property
    def products(self) -> dict[str, ProductConfig]:
        return dict(self._products)

    @property
    def agents(self) -> dict[str, AgentConfig]:
        return dict(self._agents)

    @property
    def recipes(self) -> dict[str, RecipeConfig]:
        return dict(self._recipes)

    def owner(self, owner_id: str) -> OwnerConfig:
        try:
            return self._owners[owner_id]
        except KeyError as exc:
            raise KeyError(f"unknown owner id {owner_id!r}") from exc

    def product(self, product_id: str) -> ProductConfig:
        try:
            return self._products[product_id]
        except KeyError as exc:
            raise KeyError(f"unknown product id {product_id!r}") from exc

    def agent(self, agent_id: str) -> AgentConfig:
        try:
            return self._agents[agent_id]
        except KeyError as exc:
            raise KeyError(f"unknown agent id {agent_id!r}") from exc

    def recipe(self, recipe_id: str) -> RecipeConfig:
        try:
            return self._recipes[recipe_id]
        except KeyError as exc:
            raise KeyError(f"unknown recipe id {recipe_id!r}") from exc

    def snapshot(self) -> dict[str, Any]:
        return {
            "version_hash": self.version_hash,
            "owners": {k: v.to_dict() for k, v in self._owners.items()},
            "products": {k: v.to_dict() for k, v in self._products.items()},
            "agents": {k: v.to_dict() for k, v in self._agents.items()},
            "recipes": {k: v.to_dict() for k, v in self._recipes.items()},
        }


def _compile_schemas(schema_dir: Path) -> SchemaValidator:
    if not schema_dir.is_dir():
        raise RegistryError(f"registry schema directory not found: {schema_dir}")
    schemas: dict[str, dict[str, Any]] = {}
    for kind, filename in _SCHEMA_FILES.items():
        schema = _load_json(schema_dir / filename)
        _validate_schema_definition(schema, filename)
        schemas[kind] = schema
    return SchemaValidator(schemas)


def _load_entries(
    directory: Path,
    *,
    kind: str,
    validator: SchemaValidator,
) -> dict[str, ValidatedRecord]:
    if not directory.is_dir():
        raise RegistryError(f"registry directory not found: {directory}")
    files = sorted(directory.glob("*.json"))
    if not files:
        raise RegistryError(f"registry directory has no entries: {directory}")
    loaded: dict[str, ValidatedRecord] = {}
    record_class = _RECORD_CLASSES[kind]
    for path in files:
        try:
            relative = path.relative_to(directory.parent)
        except ValueError:
            relative = path
        data = _load_json(path)
        if not isinstance(data, dict):
            raise SchemaValidationError(f"{relative}: registry entry must be a JSON object")
        _check_no_credentials(data, str(relative))
        try:
            validator.validate(kind, data)
        except SchemaValidationError as exc:
            raise SchemaValidationError(f"{relative}: {exc}") from exc
        identifier = data["id"]
        if identifier in loaded:
            raise DuplicateIdentifierError(
                f"duplicate {kind} id {identifier!r} in {loaded[identifier].source} and {relative}"
            )
        loaded[identifier] = record_class(
            data, version_hash=sha256_hex(data), source=str(relative)
        )
    return loaded


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise UnsafeConfigurationError(message)


def _validate_owner(owner: OwnerConfig) -> None:
    data = owner.to_dict()
    _require(data["runtime_mode"] == "test", f"{owner.id}: runtime_mode must be test")
    _require(
        bool(_SANDBOX_EMAIL.match(data["contact"]["email"])),
        f"{owner.id}: owner contact must use a .example or .test address",
    )
    rule_ids: set[str] = set()
    for rule in data["rules"]:
        if rule["id"] in rule_ids:
            raise DuplicateIdentifierError(f"{owner.id}: duplicate rule id {rule['id']!r}")
        rule_ids.add(rule["id"])
        if rule["owner_id"] != owner.id:
            raise InvalidReferenceError(
                f"{owner.id}: rule {rule['id']} names different owner {rule['owner_id']!r}"
            )
    stand_in = data["stand_in"]
    if stand_in["allowed"] and not stand_in["person_ids"]:
        raise UnsafeConfigurationError(f"{owner.id}: stand-in allowed without named people")
    if len(set(stand_in["person_ids"])) != len(stand_in["person_ids"]):
        raise DuplicateIdentifierError(f"{owner.id}: duplicate stand-in person id")


def _validate_product(
    product: ProductConfig,
    *,
    owners: Mapping[str, OwnerConfig],
    agents: Mapping[str, AgentConfig],
) -> None:
    data = product.to_dict()
    owner_id = data["owner_id"]
    if owner_id not in owners:
        raise InvalidReferenceError(f"{product.id}: unknown owner_id {owner_id!r}")
    owner = owners[owner_id].to_dict()

    caps = data["capabilities"]
    if len(set(caps)) != len(caps):
        raise DuplicateIdentifierError(f"{product.id}: duplicate capability id")
    claims = data["claims"]
    claim_ids = [claim["id"] for claim in claims]
    if len(set(claim_ids)) != len(claim_ids):
        raise DuplicateIdentifierError(f"{product.id}: duplicate claim id")
    price_versions = [item["version"] for item in data["offer"]["price_versions"]]
    if len(set(price_versions)) != len(price_versions):
        raise DuplicateIdentifierError(f"{product.id}: duplicate price version")
    if data["offer"]["current_price_version"] not in price_versions:
        raise InvalidReferenceError(
            f"{product.id}: current_price_version is not in price_versions"
        )
    for concession in data["offer"]["approved_concessions"]:
        if concession["approved_by"] not in owners:
            raise InvalidReferenceError(
                f"{product.id}: concession approved_by {concession['approved_by']!r} is unknown"
            )
    operations = data["delivery"]["operations"]
    if len(set(operations)) != len(operations):
        raise DuplicateIdentifierError(f"{product.id}: duplicate delivery operation")
    if data["delivery"]["channel"] == "factory_contract_v1":
        _require(
            data["delivery"]["contract_version"] == "1",
            f"{product.id}: factory_contract_v1 requires contract_version '1'",
        )
        missing = _REQUIRED_FACTORY_OPERATIONS - set(operations)
        _require(
            not missing,
            f"{product.id}: factory_contract_v1 missing operations {sorted(missing)}",
        )
    for objection in data["objections"]:
        for claim_id in objection["claim_ids"]:
            if claim_id not in claim_ids:
                raise InvalidReferenceError(
                    f"{product.id}: objection {objection['id']} cites unknown claim {claim_id!r}"
                )
    capacity = data["capacity"]["max_concurrent"]
    owner_limit = owner["limits"]["max_active_engagements"]
    _require(
        capacity <= owner_limit,
        f"{product.id}: capacity {capacity} exceeds owner limit {owner_limit}",
    )


def _agent_tool_names(agent: AgentConfig) -> frozenset[str]:
    return frozenset(tool["name"] for tool in agent.to_dict()["tools"])


def _agent_source_names(agent: AgentConfig) -> frozenset[str]:
    return frozenset(source["name"] for source in agent.to_dict()["context"]["sources"])


def _validate_agent(
    agent: AgentConfig,
    *,
    agents: Mapping[str, AgentConfig],
    owners: Mapping[str, OwnerConfig],
) -> None:
    data = agent.to_dict()
    if data["status"] != "active":
        return
    owner_caps = [
        owner.to_dict()["approval_authority"]["max_agent_daily_cost_usd"]
        for owner in owners.values()
    ]
    budget = data["budget"]
    _require(
        budget["daily_cost_cap_usd"] <= min(owner_caps),
        f"{agent.id}: daily cost cap exceeds owner maximum",
    )
    _require(
        data["evals"]["version_gate"] is True,
        f"{agent.id}: eval version_gate must be true",
    )
    tool_names: set[str] = set()
    for tool in data["tools"]:
        _require(
            tool["name"] not in _FORBIDDEN_DIRECT_TOOLS,
            f"{agent.id}: tool {tool['name']!r} bypasses the control plane",
        )
        _require(
            tool["policy_tier"] in _SAFE_TOOL_TIERS,
            f"{agent.id}: unknown policy tier {tool['policy_tier']!r}",
        )
        if tool["name"] in tool_names:
            raise DuplicateIdentifierError(f"{agent.id}: duplicate tool {tool['name']!r}")
        tool_names.add(tool["name"])
    context = data["context"]
    exclusions = set(context["exclusions"])
    _require("secrets" in exclusions, f"{agent.id}: context must exclude secrets")
    _require(
        "raw_traces" in exclusions,
        f"{agent.id}: context must exclude raw traces",
    )
    if data["role"] == "specialist":
        _require(
            "other_prospects" in exclusions,
            f"{agent.id}: specialist context must exclude other prospects",
        )
    source_names: set[str] = set()
    for source in context["sources"]:
        if source["name"] in source_names:
            raise DuplicateIdentifierError(
                f"{agent.id}: duplicate context source {source['name']!r}"
            )
        source_names.add(source["name"])
        _require(
            source["max_tokens"] <= context["size_budget_tokens"],
            f"{agent.id}: source {source['name']} exceeds context size budget",
        )
    for scope in data["memory"]["read"] + data["memory"]["write"]:
        _require(scope in _MEMORY_SCOPES, f"{agent.id}: unknown memory scope {scope!r}")
    template = data["instructions"]["template"]
    for slot in data["instructions"]["slots"]:
        _require(
            "{{" + slot + "}}" in template,
            f"{agent.id}: instruction template missing slot {{{{{slot}}}}}",
        )


def _validate_recipe(
    recipe: RecipeConfig,
    *,
    agents: Mapping[str, AgentConfig],
) -> str:
    data = recipe.to_dict()
    agent_id = data["agent_id"]
    if agent_id not in agents:
        raise InvalidReferenceError(
            f"{recipe.id}: unknown agent_id {agent_id!r}"
        )
    agent = agents[agent_id].to_dict()
    if agent["context"].get("recipe") != recipe.id:
        raise InvalidReferenceError(
            f"{recipe.id}: agent {agent_id} does not reference this recipe "
            f"(references {agent['context'].get('recipe')!r})"
        )
    if agent["status"] == "active":
        _require(
            data["status"] == "active",
            f"{recipe.id}: active agent {agent_id} requires an active recipe",
        )
    _require(
        list(data["precedence"]) == list(_CANONICAL_PRECEDENCE),
        f"{recipe.id}: precedence must match the contract source-of-truth order "
        f"{list(_CANONICAL_PRECEDENCE)}",
    )
    agent_sources = {source["name"]: source for source in agent["context"]["sources"]}
    recipe_sources = {source["name"]: source for source in data["sources"]}
    _require(
        set(recipe_sources) == set(agent_sources),
        f"{recipe.id}: recipe sources must match the agent context sources",
    )
    size_budget_tokens = agent["context"]["size_budget_tokens"]
    for name, recipe_source in recipe_sources.items():
        for field in ("store", "form", "max_tokens"):
            _require(
                recipe_source[field] == agent_sources[name][field],
                f"{recipe.id}: source {name!r} {field} differs from agent context",
            )
        _require(
            recipe_source["max_tokens"] <= size_budget_tokens,
            f"{recipe.id}: source {name!r} max_tokens exceeds the agent context budget",
        )
    memory_categories = set(data["memory_categories"])
    _require(
        memory_categories <= set(agent["memory"]["read"]),
        f"{recipe.id}: recipe memory categories exceed agent read scope",
    )
    scope = data["scope_filters"]
    for key, allowed in _RECIPE_SCOPE_VALUES.items():
        _require(
            scope.get(key) in allowed,
            f"{recipe.id}: unsafe scope filter {key}={scope.get(key)!r}",
        )
    has_prospect = "prospect" in memory_categories
    if scope["prospect"] == "none":
        _require(
            not has_prospect,
            f"{recipe.id}: prospect scope 'none' cannot include prospect memory",
        )
    else:
        _require(
            has_prospect,
            f"{recipe.id}: prospect scope 'requesting_prospect' requires prospect memory",
        )
    covered_categories: set[str] = set()
    for source in data["sources"]:
        store = source["store"]
        has_facts = "facts" in source
        has_categories = "memory_categories" in source
        has_kinds = "memory_kinds" in source
        if store == "registry":
            _require(
                has_facts and not has_categories and not has_kinds,
                f"{recipe.id}: registry source {source['name']!r} requires facts only",
            )
            _require(
                set(source["facts"]) <= _REGISTRY_FACTS,
                f"{recipe.id}: registry source {source['name']!r} has unknown facts",
            )
        elif store == "owner":
            _require(
                has_facts and not has_categories and not has_kinds,
                f"{recipe.id}: owner source {source['name']!r} requires facts only",
            )
            _require(
                set(source["facts"]) <= _OWNER_FACTS,
                f"{recipe.id}: owner source {source['name']!r} has unknown facts",
            )
        elif store == "memory":
            _require(
                not has_facts,
                f"{recipe.id}: memory source {source['name']!r} cannot declare facts",
            )
            categories = set(source.get("memory_categories", memory_categories))
            _require(
                categories <= memory_categories,
                f"{recipe.id}: memory source {source['name']!r} categories exceed recipe categories",
            )
            covered_categories |= categories
        else:
            _require(
                not has_facts and not has_categories and not has_kinds,
                f"{recipe.id}: source {source['name']!r} cannot declare registry/owner/memory selectors",
            )
    _require(
        covered_categories == memory_categories,
        f"{recipe.id}: memory sources must cover every recipe memory category",
    )
    required_exclusions = set(_RECIPE_REQUIRED_EXCLUSIONS)
    if agent["role"] == "specialist":
        required_exclusions.add("other_prospects")
    excluded_fields = set(data["excluded_fields"])
    _require(
        required_exclusions <= excluded_fields,
        f"{recipe.id}: excluded_fields missing {sorted(required_exclusions - excluded_fields)}",
    )
    _require(
        set(agent["context"]["exclusions"]) <= excluded_fields,
        f"{recipe.id}: excluded_fields must cover agent context exclusions",
    )
    _require(
        data["staleness"]["reject_expired"] is True,
        f"{recipe.id}: staleness.reject_expired must be true",
    )
    budget = data["content_budget"]
    _require(
        budget["max_chars"] <= size_budget_tokens * 8,
        f"{recipe.id}: content_budget.max_chars exceeds the agent context budget envelope",
    )
    _require(
        budget["max_bytes"] <= size_budget_tokens * 12,
        f"{recipe.id}: content_budget.max_bytes exceeds the agent context budget envelope",
    )
    redaction = data["redaction"]
    _require(
        redaction["redact_secret_like_values"] is True
        and redaction["redact_contact_fields"] is True,
        f"{recipe.id}: redaction flags must be enabled",
    )
    return agent_id


def _validate_cross(
    owners: Mapping[str, OwnerConfig],
    products: Mapping[str, ProductConfig],
    agents: Mapping[str, AgentConfig],
    recipes: Mapping[str, RecipeConfig],
) -> None:
    if not owners:
        raise RegistryError("owner registry must contain at least one entry")
    if not products:
        raise RegistryError("product registry must contain at least one entry")
    if not agents:
        raise RegistryError("agent registry must contain at least one entry")

    for owner in owners.values():
        _validate_owner(owner)
        for rule in owner.to_dict()["rules"]:
            scope = rule["scope"]
            ref = rule["scope_ref"]
            if scope == "business":
                _require(ref is None, f"{owner.id}: business rule {rule['id']} must have null scope_ref")
            elif scope == "product":
                if ref not in products:
                    raise InvalidReferenceError(
                        f"{owner.id}: rule {rule['id']} names unknown product {ref!r}"
                    )
            elif scope == "agent":
                if ref not in agents:
                    raise InvalidReferenceError(
                        f"{owner.id}: rule {rule['id']} names unknown agent {ref!r}"
                    )

    for product in products.values():
        _validate_product(product, owners=owners, agents=agents)

    for agent in agents.values():
        base = agent.get("base")
        if base is not None:
            if base == agent.id:
                raise InvalidReferenceError(f"{agent.id}: base cannot reference itself")
            if base not in agents:
                raise InvalidReferenceError(f"{agent.id}: unknown base agent {base!r}")
        # base chains must not cycle
        seen = {agent.id}
        cursor: str | None = base
        while cursor is not None:
            if cursor in seen:
                raise UnsafeConfigurationError(f"{agent.id}: base agent cycle detected")
            seen.add(cursor)
            cursor = agents[cursor].get("base")

    for agent in agents.values():
        _validate_agent(agent, agents=agents, owners=owners)

    recipe_by_agent: dict[str, str] = {}
    for recipe in recipes.values():
        recipe_agent_id = _validate_recipe(recipe, agents=agents)
        if recipe_agent_id in recipe_by_agent:
            raise DuplicateIdentifierError(
                f"agent {recipe_agent_id!r} is referenced by multiple recipes: "
                f"{recipe_by_agent[recipe_agent_id]!r} and {recipe.id!r}"
            )
        recipe_by_agent[recipe_agent_id] = recipe.id
    for agent in agents.values():
        reference = agent.get("context", {}).get("recipe")
        if reference not in recipes:
            raise InvalidReferenceError(
                f"{agent.id}: unknown context recipe {reference!r}"
            )

    active = [a for a in agents.values() if a.get("status") == "active"]
    leads = [a for a in active if a.get("role") == "lead"]
    specialists = [a for a in active if a.get("role") == "specialist"]
    _require(len(leads) == 1, "agent registry must contain exactly one active lead agent")
    _require(
        len(specialists) >= 3,
        "agent registry must contain at least three active specialist agents",
    )
    _require(len(active) >= 4, "agent registry must contain a lead and at least three specialists")
    templates = [a.get("instructions")["template"] for a in active]
    _require(len(set(templates)) == len(templates), "agents must have distinct instruction templates")
    specialist_tools = [_agent_tool_names(a) for a in specialists]
    _require(
        len(set(specialist_tools)) == len(specialist_tools),
        "specialist agents must have distinct tool sets",
    )
    specialist_sources = [_agent_source_names(a) for a in specialists]
    _require(
        len(set(specialist_sources)) == len(specialist_sources),
        "specialist agents must have distinct context source sets",
    )


def load_registry(root: str | Path | None = None) -> Registry:
    """Load, schema-validate and cross-validate a registry directory.

    Any failure raises a ``RegistryError`` subclass; callers must not fall
    back to defaults or partial entries.
    """

    registry_root = Path(root) if root is not None else DEFAULT_REGISTRY_DIR
    if not registry_root.is_dir():
        raise RegistryError(f"registry root not found: {registry_root}")
    validator = _compile_schemas(registry_root / "schemas")
    owners_raw = _load_entries(registry_root / "owners", kind="owner", validator=validator)
    products_raw = _load_entries(registry_root / "products", kind="product", validator=validator)
    agents_raw = _load_entries(registry_root / "agents", kind="agent", validator=validator)
    recipes_raw = _load_entries(registry_root / "recipes", kind="recipe", validator=validator)
    owners = {key: value for key, value in owners_raw.items()}
    products = {key: value for key, value in products_raw.items()}
    agents = {key: value for key, value in agents_raw.items()}
    recipes = {key: value for key, value in recipes_raw.items()}
    assert all(isinstance(v, OwnerConfig) for v in owners.values())
    assert all(isinstance(v, ProductConfig) for v in products.values())
    assert all(isinstance(v, AgentConfig) for v in agents.values())
    assert all(isinstance(v, RecipeConfig) for v in recipes.values())
    _validate_cross(owners, products, agents, recipes)  # type: ignore[arg-type]
    return Registry(owners, products, agents, recipes)  # type: ignore[arg-type]


def registry_snapshot_hash(registry: Registry) -> str:
    return registry.version_hash
