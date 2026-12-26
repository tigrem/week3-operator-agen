import yaml
from pathlib import Path
w = yaml.safe_load(Path("authoring/world/world.yaml").read_text(encoding="utf-8"))
bad_kinds = {"feed","ledger_posting","json_rpc","handoff","case_system","outreach","email","file_transfer","protocol_step","amqp","document","data_sharing","reporting_line"}
for c in w["connectors"]:
    for field in ("kind","protocol"):
        if c[field] in bad_kinds:
            print("REMAINING", c["id"], field, c[field])
print("kinds used:", sorted({c["kind"] for c in w["connectors"]}))
print("protocols used:", sorted({str(c["protocol"]) for c in w["connectors"]}))
# component-level checks
byid = {c["id"]: c for c in w["components"]}
print("outreach-queue extra keys:", sorted(set(byid["outreach-queue"]["props"]) - {"team","label","card","ports"}))
print("conversation calls:", byid["conversation-agent"]["props"].get("calls"))
print("owner-reports sources:", byid["owner-reports"]["props"].get("sources"))
print("outreach source:", byid["outreach-agent"]["props"].get("source"))
