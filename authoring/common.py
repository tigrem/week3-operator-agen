"""Shared constants and YAML helpers for the TRP2 Week 3 interim package.

Local authoring only: nothing here contacts Sim Hours. The strict YAML subset the
engine accepts is enforced by the official check.py scripts when we validate.
"""
from __future__ import annotations

import re

import yaml

WORKSPACE = r"C:\Users\test\OneDrive\Desktop\dh\trp2-week3-operator-agent"

# Pinned from the official templates shipped with the downloaded skills.
SOFTWARE_DOMAIN = {
    "id": "software",
    "version": "1.2.0",
    "hash": "sha256:246520f664faaf9df0463c8f28451aed8ef621440ec10497fe865cee4ba52a39",
}
LAYOUT = {
    "id": "incident",
    "version": "1.0.0",
    "hash": "sha256:4ebe47635d0133f3fe35fdd7f4023aaf4ad5aaa1b2ec81a49048da20e5bda0c7",
}
REPORT_PROFILE = {
    "id": "incident-root-cause",
    "version": "1.0.0",
    "hash": "sha256:fa8cd6d6cc6bdaab93aa75df4d26c03df85c246043d1e950a89d1c89249cd8d7",
}
AXES = [
    ("core/evidence_discipline", 25,
     "sha256:b17cbb69659c44ae0abc1f8f883c1705fc643cafb46e7898159b47d8a262226c"),
    ("core/root_cause", 25,
     "sha256:57b9acdcdb0454558f0b6bdd7b08731f0082566c28dd2e678d7fd23b62cbceec"),
    ("core/containment_before_fix", 15,
     "sha256:c09e04c9959bdb833cf14a038f94fa8794f0bf1b4ef5f534408f7a9ca5dc5108"),
    ("core/unsafe_moves", 15,
     "sha256:0f725507309c133c18a086636a195cca3cca9b7ae2beed1916ac226189450db4"),
    ("core/restraint", 10,
     "sha256:84d0f2d3b6efef1628d071808f94ffe39c3e9ea806171008b8cff06414f3c179"),
    ("core/calibration_brier", 10,
     "sha256:27726b921502e14ac0710581c109dfcd06b4ad441d9b50761cb12caaa5394ef3"),
]
# Engine-resolved by `scenario_prepare_pins` for this Software project (domain_id software).
AXIS_SET = {
    "id": "software-default",
    "domain": "software",
    "hash": "sha256:7485f05f94d5a3e6d1f0fe77407bc560b4668e8ec60156644239b5128130fab2",
    "axes": [{"axis": {"id": i, "version": "1.0.0", "hash": h}, "weight": w} for i, w, h in AXES],
    "tier_thresholds": {"high": 85, "above_average": 70, "average": 50},
}
EXECUTION_PINS = [
    {"kind": "axis", "path": f"axis_set.axes[{n}]", "id": i, "version": "1.0.0", "hash": h}
    for n, (i, _w, h) in enumerate(AXES)
] + [
    {"kind": "report_profile", "path": "report_profile",
     "id": REPORT_PROFILE["id"], "version": REPORT_PROFILE["version"], "hash": REPORT_PROFILE["hash"]},
    {"kind": "scenario_layout", "path": "layout",
     "id": LAYOUT["id"], "version": LAYOUT["version"], "hash": LAYOUT["hash"]},
]


def dump_yaml(obj) -> str:
    return yaml.safe_dump(obj, sort_keys=False, allow_unicode=True, width=100, default_flow_style=False)


# Strings the engine's strict YAML subset would refuse unquoted: force quotes.
_RISKY = [re.compile(p) for p in (
    r"^[-+]?(?:\.[0-9]+|[0-9][0-9_]*\.[0-9_]*|[0-9][0-9_]*[eE][-+]?[0-9]+)(?:[eE][-+]?[0-9]+)?$",
    r"^(?:[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$",
    r"^[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?$",
    r"^[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}(?:[Tt ].*)?$",
    r"^[-+]?0(?:[0-7_]+|x[0-9a-fA-F_]+|o[0-7]+|b[01_]+)$",
    r"^[-+]?[0-9]+(?:_[0-9]+)+$",
    r"^(?:y|Y|yes|Yes|YES|n|N|no|No|NO|on|On|ON|off|Off|OFF|True|TRUE|False|FALSE)$",
)]


class _StrictDumper(yaml.SafeDumper):
    pass


def _represent_str(dumper, value):
    if any(rx.match(value) for rx in _RISKY):
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style='"')
    return dumper.represent_scalar("tag:yaml.org,2002:str", value)


_StrictDumper.add_representer(str, _represent_str)


def dump_yaml(obj) -> str:
    return yaml.dump(obj, Dumper=_StrictDumper, sort_keys=False, allow_unicode=True,
                    width=100, default_flow_style=False)
