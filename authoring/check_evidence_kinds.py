import yaml
from pathlib import Path
allowed = {"audit_row","dashboard","log","message","metric","table_sample"}
bad = []
for p in sorted(Path("scenarios").glob("*/scenario.yaml")):
    s = yaml.safe_load(p.read_text(encoding="utf-8"))
    for e in s["evidence"]:
        if e["kind"] not in allowed:
            bad.append((p.parent.name, e["id"], e["kind"]))
print("evidence kinds outside software@1.2.0:", bad or "none")
