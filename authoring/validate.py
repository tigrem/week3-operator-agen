"""Stage each scenario with world.yaml and run the official scenario check.py.

Local/offline only. Exit code is non-zero if any scenario reports an error.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECK = Path(r"C:\Users\test\AppData\Local\Temp\opencode\skills-extract\simhours-scenario-author\scripts\check.py")
WORLD = HERE / "world" / "world.yaml"
SCEN = HERE / "scenarios"

only = sys.argv[1:]
status = 0
for folder in sorted(p for p in SCEN.iterdir() if p.is_dir()):
    if only and folder.name not in only:
        continue
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        for name in ("scenario.yaml", "sealed.yaml", "rubric.yaml"):
            src = folder / name
            if src.is_file():
                shutil.copy2(src, stage / name)
        shutil.copy2(WORLD, stage / "world.yaml")
        print(f"\n===== {folder.name} =====")
        result = subprocess.run([sys.executable, str(CHECK), str(stage)], capture_output=True, text=True)
        print(result.stdout)
        if result.stderr:
            print(result.stderr)
        status = status or result.returncode
sys.exit(1 if status else 0)
