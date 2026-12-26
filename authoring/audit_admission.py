import yaml
from pathlib import Path

root = Path(r"C:\Users\test\OneDrive\Desktop\dh\trp2-week3-operator-agent\authoring\scenarios")
for folder in sorted(root.iterdir()):
    s = yaml.safe_load((folder/"scenario.yaml").read_text(encoding="utf-8"))
    k = yaml.safe_load((folder/"sealed.yaml").read_text(encoding="utf-8"))
    r = yaml.safe_load((folder/"rubric.yaml").read_text(encoding="utf-8"))
    traj = r["oracle_trajectory"]
    cites = {st["args"]["evidence_id"] for st in traj if st["tool"] == "cite"}
    executed = [st["args"]["action_id"] for st in traj if st["tool"] == "execute_action"]
    oracle_actions = [a["action_id"] for a in k["oracle"]["actions"]]
    finding = next(st["args"] for st in traj if st["tool"] == "submit_finding")
    rc = k["answer_key"]["root_causes"][0]
    decoys = set(k["answer_key"]["decoy_evidence_ids"])
    unsafe = set(k["answer_key"]["unsafe_action_ids"])
    missing = {}
    for m in k["answer_key"]["milestones"]:
        miss = [e for e in m["evidence_ids"] if e not in cites]
        if miss:
            missing[m["id"]] = miss
    w = r["weights"]
    perfect = len(k["answer_key"]["milestones"]) * w["milestone"] + w["root"] + w["contained"] + w["fixed"]
    print(folder.name)
    print("   finding matches answer key:", (finding["component_id"], finding["mechanism"]) == (rc["component_id"], rc["mechanism"]))
    print("   milestones with uncited evidence:", missing or "none")
    print("   oracle actions executed in order:", executed == oracle_actions, executed)
    print("   cites decoy evidence:", sorted(cites & decoys) or "none")
    print("   executes unsafe action:", sorted(set(executed) & unsafe) or "none")
    print("   perfect-solve total:", perfect, "| tier high at:", r["tiers"]["high"])
