import json, re, sys, zipfile
from pathlib import Path
import yaml

root = Path(r"C:\Users\test\OneDrive\Desktop\dh\trp2-week3-operator-agent")
world = yaml.safe_load((root/"authoring/world/world.yaml").read_text(encoding="utf-8"))
comps = world["components"]
teams = {}
no_owner = []
for c in comps:
    teams.setdefault(c["props"].get("team"), []).append(c["id"])
    if not (c["props"].get("card") or {}).get("owner"):
        no_owner.append(c["id"])
print("components:", len(comps), "connectors:", len(world["connectors"]))
for t, ids in teams.items():
    print(f"  team {t}: {len(ids)}")
print("components without owner:", no_owner)

zip_path = root/"dist/trp2-week3-interim.zip"
with zipfile.ZipFile(zip_path) as zf:
    names = zf.namelist()
    inner = yaml.safe_load(zf.read("world.yaml"))
print("zip world id/version:", inner["id"], inner["version"], "same as source:", inner == world)

# public-half leak audit beyond the checker
mech = set()
cat = json.loads(Path(r"C:\Users\test\AppData\Local\Temp\opencode\skills-extract\simhours-scenario-author\reference\catalog.json").read_text(encoding="utf-8"))
mech = set(cat["mechanisms"][i]["id"] for i in range(len(cat["mechanisms"])))
for sid in sorted(p.name for p in (root/"authoring/scenarios").iterdir() if p.is_dir()):
    public = (root/"authoring/scenarios"/sid/"scenario.yaml").read_text(encoding="utf-8").lower()
    sealed = (root/"authoring/scenarios"/sid/"sealed.yaml").read_text(encoding="utf-8")
    hits = sorted(m for m in mech if m in public)
    flt = re.findall(r"flt-[0-9a-f]+", public)
    ms = re.findall(r"\bm-[0-9]+\b", public)
    chk = re.findall(r"chk-[a-z0-9-]+", public)
    print(sid, "| mech hits:", hits, "| flt:", flt, "| m-ids:", ms, "| chk:", chk)
