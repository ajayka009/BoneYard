"""App 1 (Yard_Dispatcher) view model (design "View models and app UI registration", Requirements
13.5, 15.6, 15.7).

`app_viewmodel(snapshot, now)` is the `AppViewModel` the core passes to `build_view` under the
`app` key. It is a pure function of the snapshot and the Core Clock value, so the browser only
renders values it is given. It returns:

- `blocks`: one entry per Grid Edge (Edge_ID -> {color, locked, reserved}). The color comes
  from the shared `block_color` (locked red over reserved cyan over free emerald, 15.6).
- `reserved`: each Unit's Reserved_Edges as a sorted list of Edge_IDs (15.2, 15.3).
- `custody`: each Unit's undelivered Manifest, or `none` (14.2).
- `sla_rows`: one row per undelivered, uncancelled Manifest with its id, class, Custody_Unit
  (or none), and elapsed time against the 120 s SLA target (15.7, Property 35).
- `handoffs`: the custody handoff log, oldest first (14.5).

Unit identifiers are sent as IDs. Aliases come from `UNIT_ALIASES`, the same mapping the
plugin reports to the core.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from core_engine.grid import EDGES, UnitId
from core_engine.world_state.models import WorldSnapshot
from ui_components.formatting import block_color, mmss

from yard_dispatcher.state import Manifest, custody_manifest, manifests_of, reserved_of

__all__ = [
    "NONE_LABEL",
    "SLA_TARGET_S",
    "UNIT_ALIASES",
    "app_viewmodel",
    "block_states",
    "custody_rows",
    "handoff_rows",
    "reserved_rows",
    "sla_rows",
]

#: Display names for the two Units (D10). The plugin reports these to the core.
UNIT_ALIASES: Final[Mapping[str, str]] = {"unit1": "Loco-01", "unit2": "Loco-02"}

#: SLA target for a Manifest delivery, in seconds (14.1).
SLA_TARGET_S: Final = 120

#: Label shown where a Manifest or Custody_Unit is absent (15.7).
NONE_LABEL: Final = "none"

_UNITS: Final[tuple[UnitId, ...]] = ("unit1", "unit2")


def _alias(unit_id: str | None) -> str:
    if unit_id is None:
        return NONE_LABEL
    return UNIT_ALIASES.get(unit_id, unit_id)


def block_states(snapshot: WorldSnapshot) -> dict[str, dict[str, Any]]:
    """Block state of every Grid Edge (15.6). An Edge is reserved when any Unit's
    Reserved_Edges contain it, whichever Unit that is."""
    reserved_edges: set[str] = set()
    for edges in reserved_of(snapshot).by_unit.values():
        reserved_edges.update(edges)
    out: dict[str, dict[str, Any]] = {}
    for edge in sorted(EDGES):
        locked = edge in snapshot.locked_edges
        reserved = edge in reserved_edges
        out[edge] = {
            "color": block_color(locked, reserved),
            "locked": locked,
            "reserved": reserved,
        }
    return out


def reserved_rows(snapshot: WorldSnapshot) -> dict[str, dict[str, Any]]:
    """Reserved_Edges per Unit, keyed by Unit ID (15.2, 15.3)."""
    state = reserved_of(snapshot)
    return {
        unit: {
            "alias": _alias(unit),
            "edges": sorted(state.by_unit.get(unit, frozenset())),
        }
        for unit in _UNITS
    }


def custody_rows(snapshot: WorldSnapshot) -> dict[str, dict[str, Any]]:
    """The Manifest each Unit holds in custody, or none (14.2). Keyed by Unit ID."""
    state = manifests_of(snapshot)
    out: dict[str, dict[str, Any]] = {}
    for unit in _UNITS:
        held: Manifest | None = custody_manifest(state, unit)
        out[unit] = {
            "alias": _alias(unit),
            "manifest_id": held.manifest_id if held is not None else None,
            "label": held.manifest_id if held is not None else NONE_LABEL,
        }
    return out


def _manifest_seq(manifest: Manifest) -> int:
    return int(manifest.manifest_id.split("-", 1)[1])


def sla_rows(snapshot: WorldSnapshot, now: float) -> list[dict[str, Any]]:
    """One row per undelivered, uncancelled Manifest (15.7). Elapsed time runs from the linked
    Incident's creation to the Core Clock `now`, and is compared with the 120 s target."""
    rows: list[dict[str, Any]] = []
    manifests = sorted(manifests_of(snapshot).manifests.values(), key=_manifest_seq)
    for m in manifests:
        if m.delivered or m.cancelled:
            continue
        incident = snapshot.incidents.get(m.incident_id)
        created_at = incident.created_at if incident is not None else now
        elapsed = max(0.0, now - created_at)
        rows.append(
            {
                "manifest_id": m.manifest_id,
                "incident_id": m.incident_id,
                "cls": m.cls,
                "custody_unit": m.custody_unit,
                "custody_label": _alias(m.custody_unit),
                "elapsed_s": int(elapsed),
                "elapsed": mmss(elapsed),
                "target_s": SLA_TARGET_S,
                "target": mmss(SLA_TARGET_S),
                "over_target": elapsed > SLA_TARGET_S,
            }
        )
    return rows


def handoff_rows(snapshot: WorldSnapshot) -> list[dict[str, Any]]:
    """The custody handoff log, oldest first (14.5)."""
    return [
        {
            "manifest_id": h.manifest_id,
            "from_unit": h.from_unit,
            "from_label": _alias(h.from_unit),
            "to_unit": h.to_unit,
            "to_label": _alias(h.to_unit),
            "cause": h.cause,
            "at": h.at,
        }
        for h in manifests_of(snapshot).handoffs
    ]


def app_viewmodel(snapshot: WorldSnapshot, now: float) -> Mapping[str, Any]:
    """The App 1 view model for `build_view` (the core's `AppViewModel`)."""
    return {
        "blocks": block_states(snapshot),
        "reserved": reserved_rows(snapshot),
        "custody": custody_rows(snapshot),
        "sla_rows": sla_rows(snapshot, now),
        "handoffs": handoff_rows(snapshot),
    }
