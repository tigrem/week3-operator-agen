"""Validate, stage and zip the interim project package.

ZIP layout (project upload package):
    world.yaml
    scenarios/<scenario-id>/scenario.yaml
    scenarios/<scenario-id>/sealed.yaml
    scenarios/<scenario-id>/rubric.yaml

The official pack.py only builds single-scenario Author-page zips, so the
project-level layout is assembled here from the same validated sources.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CHECK = Path(r"C:\Users\test\AppData\Local\Temp\opencode\skills-extract\simhours-scenario-author\scripts\check.py")
WORLD = HERE / "world" / "world.yaml"
SCEN = HERE / "scenarios"
STAGE = ROOT / "package"
DIST = ROOT / "dist"
ZIP = DIST / "trp2-week3-interim.zip"
LIMIT = 2 * 1024 * 1024

# 1. Validate every scenario with world.yaml staged beside it.
failed = []
for folder in sorted(p for p in SCEN.iterdir() if p.is_dir()):
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        for name in ("scenario.yaml", "sealed.yaml", "rubric.yaml"):
            shutil.copy2(folder / name, stage / name)
        shutil.copy2(WORLD, stage / "world.yaml")
        result = subprocess.run([sys.executable, str(CHECK), str(stage)], capture_output=True, text=True)
        print(f"== {folder.name}: exit {result.returncode}")
        if result.returncode != 0:
            print(result.stdout)
            failed.append(folder.name)
if failed:
    sys.exit(f"not packing: {', '.join(failed)}")

# 2. Stage the exact package tree.
if STAGE.exists():
    shutil.rmtree(STAGE)
(STAGE / "scenarios").mkdir(parents=True)
shutil.copy2(WORLD, STAGE / "world.yaml")
for folder in sorted(p for p in SCEN.iterdir() if p.is_dir()):
    dest = STAGE / "scenarios" / folder.name
    dest.mkdir()
    for name in ("scenario.yaml", "sealed.yaml", "rubric.yaml"):
        shutil.copy2(folder / name, dest / name)

# 3. Zip only the package files.
DIST.mkdir(exist_ok=True)
if ZIP.exists():
    ZIP.unlink()
entries = ["world.yaml"] + [
    f"scenarios/{p.parent.name}/{p.name}"
    for p in sorted((STAGE / "scenarios").glob("*/*.yaml"))
]
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
    for entry in entries:
        zf.write(STAGE / entry, arcname=entry)

size = ZIP.stat().st_size
with zipfile.ZipFile(ZIP) as zf:
    names = zf.namelist()
    bad = zf.testzip()
print(f"\nwrote {ZIP} ({size} bytes, limit {LIMIT})")
for name in names:
    print(f"  {name}")
print(f"zip readable: {bad is None}; within limit: {size <= LIMIT}")
if bad is not None or size > LIMIT:
    sys.exit(1)
