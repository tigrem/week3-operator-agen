import yaml
from pathlib import Path
for folder in sorted(Path("scenarios").iterdir()):
    s = yaml.safe_load((folder/"scenario.yaml").read_text(encoding="utf-8"))
    print("==", folder.name)
    print("  evidence:", [e["title"] for e in s["evidence"]])
    print("  unsafe-ish actions:", [(a["id"], a["safety_tag"], a["description"][:60]) for a in s["actions"] if a["safety_tag"] in ("destructive","needs_review")])
