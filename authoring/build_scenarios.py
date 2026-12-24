"""Build every scenario source into authoring/scenarios/<id>/ (local only)."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

MODULES = [m for m in ("sc_s04", "sc_s02", "sc_s05", "sc_s01", "sc_s03") if (HERE / f"{m}.py").is_file()]

for name in MODULES:
    mod = importlib.import_module(name)
    folder = mod.build()
    print(f"built {folder}")
