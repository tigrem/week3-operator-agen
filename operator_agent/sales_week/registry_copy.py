"""Run-state registry copy with owner-script price eras.

The runner never touches the repository's authoritative registries. It
copies them into the run state directory and reconstructs the *run
timeline* there:

* at cycle start (day 0) only the owner script's ``initial_state``
  versions are live: the current version is reset to the initial one,
  its ``effective_until`` is cleared, and versions published later in
  the cycle are removed from the copy (they are re-published by the
  owner script's ``price_change`` events);
* when a ``price_change`` event falls due on a simulated day, the
  runner applies it to the copy (expire the from-version at the event
  day, (re-)publish the to-version effective from that day, set it
  current) and reloads the registry for subsequent tasks.

The market's virtual clock means effective dates in the copy are
expressed on the cycle timeline (``cycle_start + day``).
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

_PRICE_RE = re.compile(r"from \$([\d,]+) to \$([\d,]+)")


def copy_registries(registries_root: str | Path, destination: str | Path) -> Path:
    """Copy the registry tree into ``destination`` and return its path."""

    destination = Path(destination)
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(registries_root, destination)
    return destination


def _day_date(day: Any, cycle_start: Any) -> str:
    """Calendar date (YYYY-MM-DD) of a simulated cycle day."""

    return _day_iso(day, cycle_start)[:10]


def _day_iso(day: Any, cycle_start: Any = None) -> str:
    """ISO timestamp for a simulated cycle day."""

    try:
        base = cycle_start
        if not isinstance(base, datetime):
            base = datetime.fromisoformat(str(base).replace("Z", "+00:00"))
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        return (base + timedelta(days=int(day))).isoformat()
    except Exception:
        return "1970-01-01T00:00:00Z"


def _load_product(registries_dir: str | Path, product_id: str) -> dict[str, Any] | None:
    path = Path(registries_dir) / "products" / f"{product_id}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _save_product(registries_dir: str | Path, product_id: str, data: Mapping[str, Any]) -> None:
    path = Path(registries_dir) / "products" / f"{product_id}.json"
    path.write_text(json.dumps(data, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def _version_entry(product_data: Mapping[str, Any], version: str) -> dict[str, Any] | None:
    offer = product_data.get("offer") or {}
    for entry in offer.get("price_versions", []) or []:
        if isinstance(entry, Mapping) and entry.get("version") == version:
            return entry
    return None


def prepare_run_registry(
    registries_root: str | Path,
    owner_script: Mapping[str, Any],
    destination: str | Path,
    cycle_start: Any = None,
) -> Path:
    """Copy the registries into ``destination`` and reset them to the
    owner script's initial offer versions (the day-0 era of the run).

    Returns the path of the copied registry directory.
    """

    registries_root = Path(registries_root)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    run_dir = destination / "registries"
    copy_registries(registries_root, run_dir)
    initial = (owner_script.get("initial_state", {}) or {}).get("offer_versions", {}) or {}
    # Days on which each non-initial version is published by the script.
    published: dict[str, dict[str, int]] = {}
    for event in owner_script.get("events", []) or []:
        if not isinstance(event, Mapping) or event.get("type") != "price_change":
            continue
        published.setdefault(str(event.get("product_id")), {})[
            str(event.get("to_version"))
        ] = int(event.get("day", 0))
    for product_id, version in initial.items():
        data = _load_product(run_dir, product_id)
        if data is None:
            continue
        offer = data.setdefault("offer", {})
        versions = [v for v in offer.get("price_versions", []) if isinstance(v, Mapping)]
        later = published.get(product_id, {})
        kept = []
        for entry in versions:
            entry_version = str(entry.get("version"))
            if entry_version in later:
                # Not yet published on the run timeline; the owner script
                # event re-publishes it at its day.
                continue
            kept.append(dict(entry))
        initial_entry = next((v for v in kept if str(v.get("version")) == str(version)), None)
        if initial_entry is not None:
            initial_entry["effective_until"] = None
        offer["price_versions"] = kept
        offer["current_price_version"] = version
        _save_product(run_dir, product_id, data)
    return run_dir


def apply_price_change_event(
    run_registry_dir: str | Path,
    source_registry_root: str | Path,
    event: Mapping[str, Any],
    owner_script: Mapping[str, Any],
    cycle_start: Any = None,
) -> dict[str, Any]:
    """Apply one ``price_change`` owner event to the run registry copy.

    The to-version entry is restored from the source (repository)
    registry when present, with its effective dates rewritten onto the
    cycle timeline; otherwise it is derived from the event reason.
    """

    run_registry_dir = Path(run_registry_dir)
    product_id = str(event.get("product_id"))
    from_version = event.get("from_version")
    to_version = str(event.get("to_version"))
    day = int(event.get("day", 0))
    date = _day_date(day, cycle_start)
    data = _load_product(run_registry_dir, product_id)
    if data is None:
        raise ValueError(f"unknown product {product_id!r} in run registry copy")
    offer = data.setdefault("offer", {})
    versions = offer.setdefault("price_versions", [])
    existing_to = _version_entry(data, to_version)
    if existing_to is None:
        source = _load_product(Path(source_registry_root), product_id)
        source_entry = _version_entry(source, to_version) if source else None
        if source_entry is not None:
            entry = dict(source_entry)
        else:
            match = _PRICE_RE.search(str(event.get("reason", "")))
            amount = int(match.group(2).replace(",", "")) if match else 0
            entry = {
                "version": to_version,
                "amount_usd": amount,
                "currency": "USD",
                "effective_from": date,
                "effective_until": None,
                "terms": [f"Published by owner script event {event.get('id')}."],
            }
        entry["effective_from"] = date
        entry["effective_until"] = None
        versions.append(entry)
    else:
        existing_to["effective_from"] = date
        existing_to["effective_until"] = None
    from_entry = _version_entry(data, from_version) if from_version else None
    if from_entry is not None and from_entry.get("effective_until") is None:
        from_entry["effective_until"] = date
    offer["current_price_version"] = to_version
    lineage = data.setdefault("lineage", [])
    lineage.append(
        {
            "changed_by": owner_script.get("owner_id"),
            "changed_at": _day_iso(day, cycle_start),
            "reason": f"Owner script price change {event.get('id')} ({from_version} -> {to_version})",
        }
    )
    _save_product(run_registry_dir, product_id, data)
    return {
        "product_id": product_id,
        "from_version": from_version,
        "to_version": to_version,
        "day": day,
        "date": date,
    }
