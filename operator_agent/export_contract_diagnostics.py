"""Read-only export of the two contract diagnostic branches.

Prints one line per row of ``operator_contract_diagnostics`` with branch
``world_shape`` (a rejected ``start_session`` world object) or
``unknown_kind`` (a rejected ``deliver`` kind). Nothing else is read and
nothing is written: the database is opened in read-only mode, so no schema
is created and no row can change.

Usage::

    python -m operator_agent.export_contract_diagnostics --state-dir <dir>
    python -m operator_agent.export_contract_diagnostics --db <path>

``--state-dir`` defaults to the ``OPERATOR_STATE_DIR`` environment variable.
The store file inside it is ``operator_contract_store.db``.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

DB_NAME = "operator_contract_store.db"
BRANCHES = ("world_shape", "unknown_kind")

_QUERY = (
    "SELECT recorded_at, tool, branch, detail "
    "FROM operator_contract_diagnostics "
    "WHERE branch IN (?, ?) ORDER BY id"
)


def _database_path(state_dir: str | None, db: str | None) -> Path | None:
    if db:
        return Path(db).expanduser()
    raw = (state_dir or os.environ.get("OPERATOR_STATE_DIR", "")).strip()
    if not raw:
        return None
    return Path(raw).expanduser() / DB_NAME


def export(path: Path) -> list[tuple[str, str, str, str]]:
    """Return the diagnostic rows, oldest first, from a read-only connection."""
    uri = f"file:{quote(str(path), safe='/:')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        rows = connection.execute(_QUERY, BRANCHES).fetchall()
    finally:
        connection.close()
    return [tuple(str(value) for value in row) for row in rows]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m operator_agent.export_contract_diagnostics",
        description="Print the world_shape and unknown_kind contract diagnostics.",
    )
    parser.add_argument(
        "--state-dir",
        help="worker state directory (default: OPERATOR_STATE_DIR)",
    )
    parser.add_argument("--db", help=f"exact path to {DB_NAME}")
    args = parser.parse_args(argv)

    path = _database_path(args.state_dir, args.db)
    if path is None:
        print(
            "error: pass --state-dir or --db, or set OPERATOR_STATE_DIR",
            file=sys.stderr,
        )
        return 2
    if not path.is_file():
        print(f"error: database not found: {path}", file=sys.stderr)
        return 2
    try:
        rows = export(path)
    except sqlite3.Error as exc:
        print(f"error: cannot read diagnostics: {exc}", file=sys.stderr)
        return 2
    if not rows:
        print("no diagnostic rows found", file=sys.stderr)
        return 0
    for recorded_at, tool, branch, detail in rows:
        print(f"{recorded_at} {tool} {branch} {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
