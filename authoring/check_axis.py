import yaml
from pathlib import Path
for p in sorted(Path("scenarios").glob("*/scenario.yaml")):
    s = yaml.safe_load(p.read_text(encoding="utf-8"))
    pins = s["execution_pins"]
    print(p.parent.name, "| axis_set:", s["axis_set"]["id"], s["axis_set"]["domain"], "| pins:", len(pins),
          "| world:", s["world_ref"]["world_hash"][:23] + "...")
