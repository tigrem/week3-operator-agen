"""Write the world.yaml source to authoring/world/ (local only)."""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import dump_yaml  # noqa: E402
from world_data import build_world  # noqa: E402

OUT = HERE / "world"
OUT.mkdir(exist_ok=True)
path = OUT / "world.yaml"
path.write_text(dump_yaml(build_world()), encoding="utf-8")
print(f"wrote {path}")
