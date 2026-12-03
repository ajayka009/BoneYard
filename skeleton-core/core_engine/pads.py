"""Vertiport_Pad state derivation (Requirement 8.9, design "Wayside_Firmware").

`pad_state(snapshot, node)` is a pure function of the snapshot:

- `OCCUPIED` while some Unit with a null Flight_Level is stopped at the pad Node;
- otherwise `INBOUND` while some approved, incomplete `ROUTE` (a Unit's `active_route`) has
  `end_action` `LAND` and final Node equal to the pad Node;
- otherwise `CLEAR`.

A Unit is stopped at a Node when it is not on an Edge and not `MOVING`. A `MOVING` Unit passing
through the Node, or one that has just left it, does not occupy the pad.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Final, Literal

from core_engine.world_state.models import UnitStatus, WorldSnapshot

__all__ = ["PAD_NODES", "PadNode", "PadState", "pad_state", "pad_states"]

PadNode = Literal["A1", "A4"]
PadState = Literal["CLEAR", "INBOUND", "OCCUPIED"]

PAD_NODES: Final[frozenset[str]] = frozenset({"A1", "A4"})


def pad_state(snapshot: WorldSnapshot, node: str) -> PadState:
    """The derived `PAD_STATE` of the pad at `node` (A1 or A4) for `snapshot` (8.9)."""
    if node not in PAD_NODES:
        raise ValueError(f"{node!r} is not a Vertiport_Pad Node (A1 or A4)")
    units = list(snapshot.units.values())
    for u in units:
        if (
            u.flight_level_ft is None
            and u.edge is None
            and u.node == node
            and u.status != UnitStatus.MOVING
        ):
            return "OCCUPIED"
    for u in units:
        r = u.active_route
        if r is not None and r.end_action == "LAND" and r.waypoints[-1] == node:
            return "INBOUND"
    return "CLEAR"


def pad_states(snapshot: WorldSnapshot, pads: Iterable[str]) -> Mapping[str, PadState]:
    """`pad_state` for every pad in `pads`, in sorted order."""
    return {p: pad_state(snapshot, p) for p in sorted(set(pads))}
