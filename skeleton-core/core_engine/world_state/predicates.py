"""Derived predicates over World_State_Graph state (design "Units and occupancy").

The Policy_Gate, the Path_Planner, the RecoveryCoordinator, and the view models all use these
functions, so the gate's occupancy rule (5.3) and the planner's exclusions (3.2) cannot drift.
"""

from __future__ import annotations

from typing import Iterable

from core_engine.grid import EdgeId, NodeName, UnitId, edge_id, is_adjacent
from core_engine.world_state.models import (
    TERMINAL,
    Incident,
    UnitState,
    UnitStatus,
    WorldSnapshot,
)

__all__ = [
    "airborne",
    "available",
    "edge_conflict",
    "is_open",
    "occupied",
    "route_elements",
    "vertical_conflict",
]

_AVAILABLE_STATUSES = frozenset({UnitStatus.IDLE, UnitStatus.MOVING})


def available(u: UnitState) -> bool:
    """Available_Unit: `IDLE` or `MOVING`, not Stale, and no Halt_Latch set."""
    return u.status in _AVAILABLE_STATUSES and not u.stale and not u.halt_latch


def airborne(u: UnitState) -> bool:
    """Airborne: the Unit's Flight_Level is not null."""
    return u.flight_level_ft is not None


def occupied(u: UnitState) -> frozenset[NodeName | EdgeId]:
    """The element a Unit Occupies: its current Edge, else its last Node.

    Applies to every Unit_Status: a `FAULTED`, `OFFLINE`, `AWAITING_RESTORE`, or Stale Unit
    occupies its last known Node or Edge (5.3). A Unit on an Edge does not occupy the endpoints.
    """
    return frozenset({u.edge}) if u.edge is not None else frozenset({u.node})


def vertical_conflict(a: int | None, b: int | None, band: int) -> bool:
    """Vertical_Conflict: either level is null, or they differ by at most `band` ft."""
    return a is None or b is None or abs(a - b) <= band


def route_elements(route: Iterable[str]) -> frozenset[str]:
    """The Nodes of a Route plus the Edges joining consecutive Nodes.

    Non-adjacent consecutive pairs contribute no Edge; such Routes are rejected separately by
    the `INVALID_ACTION` rule (5.6).
    """
    nodes = tuple(route)
    edges = {edge_id(x, y) for x, y in zip(nodes, nodes[1:]) if is_adjacent(x, y)}  # type: ignore[arg-type]
    return frozenset(nodes) | frozenset(edges)


def edge_conflict(
    cmd_unit: UnitId,
    route: Iterable[str],
    fl: int | None,
    snapshot: WorldSnapshot,
    band: int,
) -> bool:
    """True when the Route shares a Node or Edge with an element Occupied by another Unit in
    Vertical_Conflict with the commanded Flight_Level `fl` (core rule `EDGE_CONFLICT`, 5.3)."""
    elements = route_elements(route)
    return any(
        bool(elements & occupied(o)) and vertical_conflict(fl, o.flight_level_ft, band)
        for o in snapshot.units.values()
        if o.unit_id != cmd_unit
    )


def is_open(i: Incident) -> bool:
    """Open_Incident: status neither `COMPLETE` nor `CANCELLED`."""
    return i.status not in TERMINAL
