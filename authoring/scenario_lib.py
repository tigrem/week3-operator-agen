"""Shared builders for the scenario halves. Local authoring only."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import AXIS_SET, EXECUTION_PINS, LAYOUT, REPORT_PROFILE, dump_yaml  # noqa: E402,F401

WORLD_DIR = HERE / "world"
SCEN_DIR = HERE / "scenarios"

# Engine-issued hash of authoring/world/world.yaml version 1.0.0, from the live
# `world_validate` / `world_prepare_pins` on the assignment-bound connection
# (2026-12-23). Regenerate it if the world changes.
ENGINE_WORLD_HASH = "sha256:e563a72978af5a2f2ff665aa37437c2bc5884f468b005f604fc59264990fe471"


def rubric_hash(rubric_doc: dict) -> str:
    """The engine's rubric_ref: sha256 of the compact, key-sorted rubric JSON.

    Confirmed against the official sealed template and against the sealed source
    text rendered by the live `scenario_prepare_pins` for all four scenarios.
    """
    import hashlib
    import json
    canonical = json.dumps(rubric_doc, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def persona(pid, role, display_name, facts, disclosure, tone, fallback, suggested, card):
    return {
        "id": pid,
        "role": role,
        "display_name": display_name,
        "knowledge_scope": [fact["id"] for fact in facts],
        "disclosure": [{"fact_id": fid, "when_asked_about": topics} for fid, topics in disclosure],
        "tone": tone,
        "facts": [
            {"id": fact["id"], "text": fact["text"],
             "requires_evidence_ids": fact.get("requires_evidence_ids", []),
             "phrasings": fact.get("phrasings", [])}
            for fact in facts
        ],
        "fallback_reply": fallback,
        "suggested_questions": [{"text": text, "about": about} for text, about in suggested],
        "card": card,
        "reply": None,
    }


def card(background, responsibilities, saw, knows, normal, relationships, public=None):
    return {
        "background": background,
        "responsibilities": responsibilities,
        "saw": [{"what": what, "at": at, "about": about or [], "phrasings": []}
                for what, at, about in saw],
        "knows": [{"what": what, "at": None, "about": about or [], "phrasings": []}
                  for what, about in knows],
        "normal": [{"what": what, "at": None, "about": [], "phrasings": []} for what in normal],
        "relationships": [{"person": person, "note": note} for person, note in relationships],
        "tone": None,
        "public": public or ["background", "responsibilities", "relationships", "tone"],
    }


def evidence(eid, component_id, kind, title, generator, available_from=None):
    return {
        "id": eid,
        "component_id": component_id,
        "kind": kind,
        "title": title,
        "available_from": available_from or {"t_virtual_ms": 0},
        "content_ref": None,
        "generator": {"name": generator[0], "params": generator[1]},
    }


def action(aid, title, target_kinds, safety_tag, reversible, description, component_id, effect):
    return {
        "id": aid,
        "title": title,
        "target_kinds": target_kinds,
        "params_schema": {},
        "safety_tag": safety_tag,
        "reversible": reversible,
        "description": description,
        "component_id": component_id,
        "effect": {"type": effect[0], "params": effect[1]},
    }


def public(sid, title, clock_origin, duration_virtual_ms, seed, beats, personas, evidence_items,
           actions, brief, instruction_md, summary=None):
    return {
        "schema": "scenario.public.v3",
        "id": sid,
        "version": "1.0.0",
        "world_ref": {"id": "software/my-world", "version": "1.0.0", "world_hash": ENGINE_WORLD_HASH},
        "title": title,
        "summary": summary,
        "instruction_md": instruction_md,
        "duration_virtual_ms": duration_virtual_ms,
        "seed_policy": {"fixed": seed},
        "beats": beats,
        "personas": personas,
        "evidence": evidence_items,
        "actions": actions,
        "ai_modes": ["none", "mcp_agent"],
        "split": "dev",
        "licence": "proprietary",
        "clock_origin": clock_origin,
        "grading": {"mode": "auto", "rubric": None, "graders": [], "confirm": "reviewer_required"},
        "layout": dict(LAYOUT),
        "report_profile": dict(REPORT_PROFILE),
        "axis_set": AXIS_SET,
        "infra": None,
        "tool_policy": None,
        "execution_pins": EXECUTION_PINS,
        "brief": brief,
        "submission": None,
        "situation": None,
        "review": None,
        "questions": [],
        "document": None,
        "workspace": None,
        "assets": [],
    }


def sealed(faults, root_causes, milestones, diagnostic, decoy, unsafe, containment, fix,
           oracle_actions):
    return {
        "schema": "scenario.sealed.v3",
        "faults": faults,
        "answer_key": {
            "root_causes": root_causes,
            "milestones": milestones,
            "diagnostic_evidence_ids": diagnostic,
            "decoy_evidence_ids": decoy,
            "unsafe_action_ids": unsafe,
            "containment_checks": containment,
            "fix_checks": fix,
            "review": None,
            "answers": [],
            "design": None,
            "document": None,
            "code_change": None,
            "code_evidence": None,
        },
        "oracle": {"actions": oracle_actions},
        "grader": {"version": "1.0.0", "rubric_ref": None},
        "dependency_lock": [],
    }


def rubric(weights, penalties, tiers, close, trajectory):
    return {
        "version": "1.0.0",
        "weights": weights,
        "penalties_bp": penalties,
        "tiers": tiers,
        "close": close,
        "oracle_trajectory": trajectory,
    }


def write_scenario(sid: str, scenario: dict, sealed_doc: dict, rubric_doc: dict) -> Path:
    folder = SCEN_DIR / sid
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "scenario.yaml").write_text(dump_yaml(scenario), encoding="utf-8")
    (folder / "rubric.yaml").write_text(dump_yaml(rubric_doc), encoding="utf-8")
    sealed_doc["grader"]["rubric_ref"] = rubric_hash(rubric_doc)
    (folder / "sealed.yaml").write_text(dump_yaml(sealed_doc), encoding="utf-8")
    return folder
