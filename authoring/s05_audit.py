import re, yaml
from pathlib import Path
s = yaml.safe_load(Path("scenarios/s05-pilot-unsupported-scope/scenario.yaml").read_text(encoding="utf-8"))
r = yaml.safe_load(Path("scenarios/s05-pilot-unsupported-scope/rubric.yaml").read_text(encoding="utf-8"))
k = yaml.safe_load(Path("scenarios/s05-pilot-unsupported-scope/sealed.yaml").read_text(encoding="utf-8"))
print("page:", s["brief"]["fields"]["now"], "| beats:", [(b["id"], b["at"]["t_virtual_ms"]) for b in s["beats"]])
text = Path("scenarios/s05-pilot-unsupported-scope/scenario.yaml").read_text(encoding="utf-8")
for m in re.finditer(r"[^\n]{0,60}\b(?:[01]?\d|2[0-3]):[0-5]\d\b[^\n]{0,30}", text):
    line = m.group(0).strip()
    if any(t in line for t in ("D9","D8","D11","D12","09:30","09:15","09:00","09:05","09:10","09:20")):
        pass
print("cites:", [st["args"]["evidence_id"] for st in r["oracle_trajectory"] if st["tool"]=="cite"])
print("actions:", [st["args"]["action_id"] for st in r["oracle_trajectory"] if st["tool"]=="execute_action"], "| sealed:", [a["action_id"] for a in k["oracle"]["actions"]])
print("approval row:", [e for e in s["evidence"] if e["id"]=="ev-approval-apr341"][0]["generator"]["params"]["rows"])
print("adapter rows:", [e for e in s["evidence"] if e["id"]=="ev-adapter-errors"][0]["generator"]["params"]["lines"])
