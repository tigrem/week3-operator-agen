import re, yaml
from pathlib import Path
for sid in ("s04-forwarded-instruction","s05-pilot-unsupported-scope"):
    s = yaml.safe_load((Path("scenarios")/sid/"scenario.yaml").read_text(encoding="utf-8"))
    print("=====", sid, "| brief now:", s["brief"]["fields"].get("now"), "when:", s["brief"]["fields"].get("when"),
          "| beats:", [(b["id"], b["at"]["t_virtual_ms"]) for b in s["beats"]])
    text = (Path("scenarios")/sid/"scenario.yaml").read_text(encoding="utf-8")
    times = sorted(set(re.findall(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", text)))
    print("times mentioned:", times)
