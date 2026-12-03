"""DfrScriptedFallbackPolicy: the deterministic, LLM-free Foreman policy of App 2 (task 21.5;
design "Scripted_Fallback_Policy versus ScriptedChatModel", "Expected agent behavior per preset",
Requirements 26.6, 26.9, 26.14, 17.7, 18.4).

The Foreman calls `propose(trigger, snapshot, results)` in place of the LLM in `SCRIPTED_FALLBACK`
mode. The proposals go through the same gate and publisher as LLM Tool_Calls. The policy is a pure
function of the cycle-start snapshot and the results of the current cycle, so identical inputs give
identical proposals (26.9). It reads the trigger but does not use it.

The policy proposes only the four App 2 tools: `launch_dfr_sortie`, `execute_bingo_fuel_rth`,
`declare_tfr_airspace`, and `handoff_overwatch_station`. It never proposes `dispatch_unit` (the gate
refuses it with `FLIGHT_PLAN_REQUIRED`) and never a system action.

The policy checks the same eligibility and failure rules as `UTMAirspacePolicyGate`:

- The handoff cause and its failed/relief rules come from `tools.handoff_cause`.
- The Bingo_Threshold (35%, exact passes) comes from `gate.BINGO_THRESHOLD_PCT`.
- Route checks use the gate's ALTITUDE_CONFLICT, TFR, and lock rules. A route is proposed only if
  it avoids every Node and Edge that the gate would refuse at the commanded Flight_Level.
- The RTH destination uses the same Path_Planner route the resolver computes, so the gate checks the
  route the policy checked.

The policy does not write routes into this module. A sortie route is the lexicographically first
shortest route that avoids the blocked elements, computed from the Grid at proposal time.

Decision rules, in the order checked (the first that applies gives the cycle's batch):

1. Failover: the station's assigned Unit has failed (its handoff cause is not `PLANNED_RELIEF`, and
   it is not waiting in `AWAITING_RESTORE`). If it faulted on an obstacle and that Edge has no TFR,
   declare the TFR. Hand the station to an idle relief Unit and launch it at 300 ft. The relief need
   not be on station, because a failover is permitted without it (18.4).
2. Bingo: an airborne, idle Unit below 35% battery. If it holds the station, plan the relief. An
   idle relief over D2 at 300 ft gets the handoff and the RTH in one batch. A relief that is not yet
   on station is launched at 300 ft. A relief already in flight is awaited. With no relief, the
   Unit flies RTH and the station is vacated (16.8). A Unit off the station flies RTH.
3. First sortie: an open Incident with no assigned Unit. The first idle Unit with at least 35%
   battery is launched to D2 at 150 ft.
4. Descent: an idle Unit over D2 at 300 ft with at least 35% battery is launched to D2 at
   150 ft once that level is free of other Flight_Plans and Units.

One batch per cycle (see the design). When `results` is not empty the policy returns nothing, which
ends the cycle. Rejected calls count toward the Rejection_Streak (4.5).

The policy works only on Incidents in `OPEN`, `IN_PROGRESS`, or `WAITING_FOR_UNIT`. Incidents in
`NEEDS_OPERATOR` or `AGENT_TIMEOUT` are left to the Operator (4.11).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from core_engine.agent.fallback import ToolCallSpec
from core_engine.grid import NodeName, is_edge
from core_engine.planning.path_planner import exclusions as planner_exclusions
from core_engine.planning.path_planner import plan as plan_route
from core_engine.world_state.models import (
    TERMINAL,
    Incident,
    IncidentStatus,
    UnitState,
    UnitStatus,
    WorldSnapshot,
)
from core_engine.world_state.predicates import occupied, vertical_conflict

from drone_dfr_utm.gate import BINGO_THRESHOLD_PCT
from drone_dfr_utm.state import flight_plans_of, overwatch_of, route_edges, tfrs_of
from drone_dfr_utm.tools import (
    DECLARE_TFR_AIRSPACE,
    EXECUTE_BINGO_FUEL_RTH,
    HANDOFF_OVERWATCH_STATION,
    LAUNCH_DFR_SORTIE,
    RTH_FLIGHT_LEVEL_FT,
    handoff_cause,
)

if TYPE_CHECKING:
    from core_engine.agent.graph import ToolResult
    from core_engine.world_state.reducer import Trigger

__all__ = [
    "DESCENT_FLIGHT_LEVEL_FT",
    "FIRST_SORTIE_FLIGHT_LEVEL_FT",
    "RELIEF_FLIGHT_LEVEL_FT",
    "SECTOR",
    "UNIT_ORDER",
    "VERTIPORTS",
    "DfrScriptedFallbackPolicy",
    "plan",
]

SECTOR: Final = "D2"
"""The Sector Node of the App 2 demo (D1, D2 Sector)."""

VERTIPORTS: Final = ("A1", "A4")
"""RTH destinations (16.6, 16.7). The nearest is chosen."""

UNIT_ORDER: Final = ("unit1", "unit2")
"""Preference order when two Units qualify. unit1 is DFR-Scout-01."""

FIRST_SORTIE_FLIGHT_LEVEL_FT: Final = 150
RELIEF_FLIGHT_LEVEL_FT: Final = 300
DESCENT_FLIGHT_LEVEL_FT: Final = 150

_ACTIVE: Final = frozenset(
    {IncidentStatus.OPEN, IncidentStatus.IN_PROGRESS, IncidentStatus.WAITING_FOR_UNIT}
)


# --- eligibility (the gate's rules, read from the snapshot) ---------------------------------


def _ready(unit: UnitState) -> bool:
    """A Unit that `launch_dfr_sortie` or `handoff_overwatch_station` (as relief) may use. It is
    idle and fresh, not halt-latched, and at or above the Bingo_Threshold (17.7, 18.3)."""
    return (
        unit.status is UnitStatus.IDLE
        and not unit.stale
        and not unit.halt_latch
        and unit.battery_pct >= BINGO_THRESHOLD_PCT
    )


def _relief_inbound(unit: UnitState) -> bool:
    """A relief that is already flying and may reach the station. The policy waits for it."""
    return (
        unit.status is UnitStatus.MOVING
        and not unit.stale
        and not unit.halt_latch
        and unit.battery_pct >= BINGO_THRESHOLD_PCT
    )


def _bingo(unit: UnitState) -> bool:
    """An airborne idle Unit below the Bingo_Threshold, which must RTH (17.7, D13)."""
    return (
        unit.flight_level_ft is not None
        and unit.status is UnitStatus.IDLE
        and not unit.stale
        and not unit.halt_latch
        and unit.battery_pct < BINGO_THRESHOLD_PCT
    )


def _failed(unit: UnitState) -> bool:
    """True when the gate allows the Unit to be handed over as the failed party (18.2). A Unit
    that is only waiting in `AWAITING_RESTORE` is refused, so the policy waits for the Operator."""
    if handoff_cause(unit) == "PLANNED_RELIEF":
        return False
    waiting = unit.status is UnitStatus.AWAITING_RESTORE and not unit.stale and not unit.halt_latch
    return not waiting


def _on_station(relief: UnitState, outgoing: UnitState, band: int) -> bool:
    """The gate's RELIEF_NOT_ON_STATION test for a planned relief (18.4)."""
    return (
        relief.status is UnitStatus.IDLE
        and relief.edge is None
        and relief.node == SECTOR
        and relief.flight_level_ft is not None
        and not vertical_conflict(relief.flight_level_ft, outgoing.flight_level_ft, band)
    )


# --- the elements the gate would refuse ------------------------------------------------------


@dataclass(frozen=True)
class _Blocked:
    """Nodes and Edges that the gate refuses for one Unit at one Flight_Level. They are the
    union of the Locked_Edges, the occupancy of Units in Vertical_Conflict (including a start Node,
    which the Path_Planner exempts but the gate does not), and the Flight_Plans of other Units in
    Vertical_Conflict (ALTITUDE_CONFLICT, 17.1)."""

    nodes: frozenset[str]
    edges: frozenset[str]

    def hits(self, route: Iterable[str]) -> bool:
        elements = set(route) | set(route_edges(list(route)))
        return bool(elements & (self.nodes | self.edges))


def _blocked(snapshot: WorldSnapshot, unit_id: str, flight_level: int, band: int) -> _Blocked:
    nodes: set[str] = set()
    edges: set[str] = set(snapshot.locked_edges)
    for other in snapshot.units.values():
        if other.unit_id == unit_id:
            continue
        if not vertical_conflict(flight_level, other.flight_level_ft, band):
            continue
        for element in occupied(other):
            (edges if is_edge(element) else nodes).add(element)
    for other_id, plan_ in flight_plans_of(snapshot).by_unit.items():
        if other_id == unit_id:
            continue
        if not vertical_conflict(flight_level, plan_.flight_level_ft, band):
            continue
        nodes.update(plan_.nodes)
        edges.update(plan_.edges)
    return _Blocked(frozenset(nodes), frozenset(edges))


def _route(
    snapshot: WorldSnapshot, unit: UnitState, flight_level: int, dest: str, band: int
) -> tuple[str, ...] | None:
    """The lexicographically first shortest route from the Unit's Node to `dest` that avoids
    every element the gate would refuse. None when no such route exists."""
    blocked = _blocked(snapshot, unit.unit_id, flight_level, band)
    if unit.node in blocked.nodes:
        return None  # the start Node is refused, so no route from it can pass the gate
    found = plan_route(
        cast(NodeName, unit.node),
        cast(NodeName, dest),
        cast(frozenset[NodeName], blocked.nodes),
        cast(frozenset[str], blocked.edges),
    )
    return None if found is None else tuple(found)


def _rth(snapshot: WorldSnapshot, unit: UnitState, band: int) -> ToolCallSpec | None:
    """The RTH to the nearest vertiport (16.6).

    The candidate routes are the resolver's own: the Path_Planner at the RTH Flight_Level with the
    resolver's exclusions. A candidate is used only if it avoids the gate's other refusals. Ties go
    to A1, the first vertiport. The RTH's Flight_Level is the Unit's current level, or 300 when that
    is null."""
    level = unit.flight_level_ft if unit.flight_level_ft is not None else RTH_FLIGHT_LEVEL_FT
    resolver_view = planner_exclusions(snapshot, unit.unit_id, level, band)
    blocked = _blocked(snapshot, unit.unit_id, level, band)
    best: tuple[str, tuple[NodeName, ...]] | None = None
    for vertiport in VERTIPORTS:
        route = plan_route(
            unit.node, cast(NodeName, vertiport), resolver_view.nodes, resolver_view.edges
        )
        if route is None or blocked.hits(route):
            continue
        if best is None or len(route) < len(best[1]):
            best = (vertiport, route)
    if best is None:
        return None
    return ToolCallSpec(EXECUTE_BINGO_FUEL_RTH, {"unit_id": unit.unit_id, "vertiport_id": best[0]})


# --- ToolCallSpec builders -------------------------------------------------------------------


def _launch(unit: UnitState, flight_level: int, route: Sequence[str]) -> ToolCallSpec:
    return ToolCallSpec(
        LAUNCH_DFR_SORTIE,
        {"unit_id": unit.unit_id, "flight_level_ft": flight_level, "route": list(route)},
    )


def _handoff(outgoing: UnitState, relief: UnitState) -> ToolCallSpec:
    return ToolCallSpec(
        HANDOFF_OVERWATCH_STATION,
        {"sector_id": SECTOR, "outgoing_unit": outgoing.unit_id, "relief_unit": relief.unit_id},
    )


def _declare_tfr(edge: str) -> ToolCallSpec:
    return ToolCallSpec(
        DECLARE_TFR_AIRSPACE,
        {"edge_id": edge, "reason": f"DAA obstruction on {edge}"},
    )


# --- the decision rules ------------------------------------------------------------------------


def _sector_incident(snapshot: WorldSnapshot) -> Incident | None:
    """The one non-terminal Incident of the Sector (1.7, 1.8)."""
    for incident in snapshot.incidents.values():
        if incident.sector == SECTOR and incident.status not in TERMINAL:
            return incident
    return None


def _station_unit(snapshot: WorldSnapshot, incident: Incident) -> str | None:
    station = overwatch_of(snapshot).stations.get(incident.incident_id)
    return None if station is None else station.assigned_unit


def _failover(snapshot: WorldSnapshot, outgoing: UnitState, band: int) -> list[ToolCallSpec]:
    relief = next(
        (
            snapshot.units[uid]
            for uid in UNIT_ORDER
            if uid != outgoing.unit_id and _ready(snapshot.units[uid])
        ),
        None,
    )
    if relief is None:
        return []
    route = _route(snapshot, relief, RELIEF_FLIGHT_LEVEL_FT, SECTOR, band)
    if route is None:
        return []
    specs: list[ToolCallSpec] = []
    # Only an obstacle fault gets a TFR (D12). A latched Unit has no Locked_Edge (D18 B).
    edge = outgoing.halted_edge
    if (
        handoff_cause(outgoing) == "FAULT_OBSTACLE"
        and edge is not None
        and edge not in tfrs_of(snapshot).active
    ):
        specs.append(_declare_tfr(edge))
    specs.append(_handoff(outgoing, relief))
    specs.append(_launch(relief, RELIEF_FLIGHT_LEVEL_FT, route))
    return specs


def _bingo_on_station(snapshot: WorldSnapshot, low: UnitState, band: int) -> list[ToolCallSpec]:
    for uid in UNIT_ORDER:
        if uid == low.unit_id:
            continue
        relief = snapshot.units[uid]
        if _ready(relief):
            if _on_station(relief, low, band):
                rth = _rth(snapshot, low, band)
                return [] if rth is None else [_handoff(low, relief), rth]
            route = _route(snapshot, relief, RELIEF_FLIGHT_LEVEL_FT, SECTOR, band)
            return [] if route is None else [_launch(relief, RELIEF_FLIGHT_LEVEL_FT, route)]
        if _relief_inbound(relief):
            return []  # the relief is already on its way; the next cycle hands over
    rth = _rth(snapshot, low, band)  # no relief can take the station: the low Unit returns
    return [] if rth is None else [rth]


def _first_sortie(snapshot: WorldSnapshot, band: int) -> list[ToolCallSpec]:
    for uid in UNIT_ORDER:
        unit = snapshot.units[uid]
        if not _ready(unit):
            continue
        route = _route(snapshot, unit, FIRST_SORTIE_FLIGHT_LEVEL_FT, SECTOR, band)
        if route is not None:
            return [_launch(unit, FIRST_SORTIE_FLIGHT_LEVEL_FT, route)]
    return []


def _descent(snapshot: WorldSnapshot, band: int) -> list[ToolCallSpec]:
    for uid in UNIT_ORDER:
        unit = snapshot.units[uid]
        if not (
            _ready(unit)
            and unit.edge is None
            and unit.node == SECTOR
            and unit.flight_level_ft == RELIEF_FLIGHT_LEVEL_FT
        ):
            continue
        route = _route(snapshot, unit, DESCENT_FLIGHT_LEVEL_FT, SECTOR, band)
        if route is not None:
            return [_launch(unit, DESCENT_FLIGHT_LEVEL_FT, route)]
    return []


def plan(
    snapshot: WorldSnapshot, results: Sequence[ToolResult] = (), band: int = 0
) -> list[ToolCallSpec]:
    """The proposals for one cycle round. Pure: a function of the snapshot, the results, and the
    configured Vertical_Conflict_Band (which must match the gate's, for the checks to agree)."""
    if results:
        return []  # one batch per cycle (see the module docstring)

    incident = _sector_incident(snapshot)
    active = incident is not None and incident.status in _ACTIVE
    station = _station_unit(snapshot, incident) if incident is not None and active else None
    # Only an active Incident holds a station for planning. Its assigned Unit, if any, is the
    # station unit. A Unit on an inactive Incident's station is treated as off station.

    if station is not None and _failed(snapshot.units[station]):
        return _failover(snapshot, snapshot.units[station], band)

    for uid in UNIT_ORDER:
        unit = snapshot.units[uid]
        if _bingo(unit):
            if uid == station:
                return _bingo_on_station(snapshot, unit, band)
            rth = _rth(snapshot, unit, band)
            return [] if rth is None else [rth]

    if active and station is None:
        first = _first_sortie(snapshot, band)
        if first:
            return first

    return _descent(snapshot, band)


class DfrScriptedFallbackPolicy:
    """The App 2 Scripted_Fallback_Policy. Register it through
    `AppPlugin.scripted_fallback_policy()`.

    `vertical_conflict_band_ft` must equal the gate's band (`BoneyardSettings.
    VERTICAL_CONFLICT_BAND_FT`). The default is 0 in both places.
    """

    def __init__(self, vertical_conflict_band_ft: int = 0) -> None:
        if isinstance(vertical_conflict_band_ft, bool) or not isinstance(
            vertical_conflict_band_ft, int
        ):
            raise TypeError("vertical_conflict_band_ft must be an integer")
        if not 0 <= vertical_conflict_band_ft <= 1_000:
            raise ValueError("vertical_conflict_band_ft must be 0..1000")
        self.vertical_conflict_band_ft = vertical_conflict_band_ft

    def propose(
        self, trigger: Trigger, snapshot: WorldSnapshot, results: tuple[ToolResult, ...]
    ) -> list[ToolCallSpec]:
        return plan(snapshot, results, self.vertical_conflict_band_ft)
