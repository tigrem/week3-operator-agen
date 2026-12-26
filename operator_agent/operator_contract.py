"""Operator contract boundary (``operator@1.0.0``).

The Sim Hours operator contract names five tools -- ``describe``,
``start_session``, ``deliver``, ``status`` and ``stop`` -- but this
repository has no authoritative copy of their input/output schemas or
session semantics.  This module therefore deliberately contains no
request/response field mapping.  Production code uses the fail-closed
default; a future adapter may only be installed once the exact contract
schemas are available and its verified tool set is explicit.
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable

OPERATOR_CONTRACT_ID = "operator"
OPERATOR_CONTRACT_VERSION = "1.0.0"
OPERATOR_CONTRACT_TOOLS = frozenset(
    {"describe", "start_session", "deliver", "status", "stop"}
)


class OperatorContractUnavailable(RuntimeError):
    """The operator contract schema or adapter is not available."""


@runtime_checkable
class OperatorContractAdapter(Protocol):
    """Port for a schema-verified operator contract implementation.

    ``verified_tools`` and ``verified_health_tools`` must list only tools
    whose exact input and output schemas have been verified against the
    live contract.  ``invoke`` must validate both sides and return a JSON
    object that matches the verified output schema.
    """

    verified_tools: frozenset[str]
    verified_health_tools: frozenset[str]

    def invoke(
        self,
        *,
        kind: str,
        tool: str,
        args: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Handle one verified call or health item."""


class UnavailableOperatorContract:
    """Fail-closed adapter used until authoritative schemas are supplied."""

    verified_tools: frozenset[str] = frozenset()
    verified_health_tools: frozenset[str] = frozenset()

    def invoke(
        self,
        *,
        kind: str,
        tool: str,
        args: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        raise OperatorContractUnavailable(
            f"operator contract schema is unavailable for tool {tool!r}"
        )
