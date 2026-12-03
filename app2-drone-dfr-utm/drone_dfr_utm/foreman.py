"""DfrForemanAgent: the App 2 (Drone_DFR_UTM) Foreman_Agent (task 21.5; design "Foreman_Agent state
machine", Requirements 4.2, 16, 17.8, 18, 19.5-19.7).

`BaseForemanAgent` runs the reasoning cycle: the gate-and-execute node, the Rejection_Streak
escalation, the timeouts, and the token limits. This subclass supplies only the App 2 parts through
the hooks: the system prompt, the domain tools, the domain context, and the battery trigger.

No sortie Route is fixed here. The prompt describes the sortie rules in words, and the model writes
the Route itself. The gate checks it. The prompt names no Node sequence and no Edge_ID.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from core_engine.actions.tools import ToolSpec
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.world_state.models import Incident, WorldSnapshot

from drone_dfr_utm.gate import BINGO_THRESHOLD_PCT
from drone_dfr_utm.overwatch import OVERWATCH_LEVELS_FT, overwatch_established
from drone_dfr_utm.state import (
    OverwatchStation,
    flight_plans_of,
    overwatch_of,
    tfrs_of,
)
from drone_dfr_utm.tools import domain_tools

__all__ = ["SYSTEM_PROMPT", "DfrForemanAgent", "domain_context", "station_holder"]

SYSTEM_PROMPT: str = """\
You are the Foreman_Agent of the BONE-YARD Drone_DFR_UTM app, a demonstration testbed.
This is not certified avionics. It holds no real airspace authorization and has no
connection to CAD, 911, or FAA UTM systems. You propose Tool_Calls. A deterministic
Policy_Gate approves or rejects each one before any command is sent.

Units: unit1 is DFR-Scout-01 and unit2 is DFR-Relief-02. Both launch from the vertiports
A1 and A4. D2 is the Sector Node. Flight levels are testbed labels in feet, 150 or 300,
and a sortie holds at one of them. A level change is a new launch_dfr_sortie with a
single-waypoint route at the level.

Overwatch: each Incident has one Overwatch_Station, held by at most one Unit. Overwatch
counts while the assigned Unit is idle, airborne at 150 or 300 ft, and stopped over D2.
The Incident completes when the accumulated overwatch time reaches the duration. You
cannot set an Incident complete.

How to work an Incident:
1. Station unassigned: launch an idle Unit with at least 35% battery to D2 at 150 ft
   with launch_dfr_sortie.
2. Assigned Unit failed (faulted, offline, stale, or halt-latched): if it faulted on an
   obstacle, declare a TFR on that Edge with declare_tfr_airspace and give the reason.
   Then hand the station to an idle Unit with handoff_overwatch_station and launch that
   Unit to D2 at 300 ft.
3. Assigned Unit below 35% battery and airborne: it must not hold the station. Launch an
   idle Unit with enough battery to D2 at 300 ft. Once that Unit is idle over D2 at
   300 ft, hand the station to it with handoff_overwatch_station, then return the low
   Unit with execute_bingo_fuel_rth. A Unit below 35% may only fly RTH or be handed over.
4. Idle Unit over D2 at 300 ft: relaunch it to D2 at 150 ft with a single-waypoint
   route, once no other Flight_Plan shares its path at that level.

Route rules for launch_dfr_sortie: you choose the route from the Grid. It must start at
the Unit's current Node, step between adjacent Nodes, and end at D2. It must not cross a
Locked_Edge, a TFR Edge, a Node or Edge on another Unit's Flight_Plan at the same flight
level, or a Node occupied by another Unit at that level. execute_bingo_fuel_rth chooses
its own route to the vertiport, so do not name one.

Do not call dispatch_unit. It is not used in this app. Gate rejections come back as tool
results with a reason code. Read the code and change your plan. Do not repeat a rejected
call unchanged. Reply with no Tool_Call when nothing needs to be done. Use only the tools
you are given.
"""


def station_holder(snapshot: WorldSnapshot, incident: Incident) -> str | None:
    """The Holding_Unit of `incident`: the Unit assigned to its Overwatch_Station, or None.

    Passed to the core's Concerned_Incident lookup so a Unit event resolves to the Incident the
    Unit is covering (4.1, 4.11)."""
    station: OverwatchStation | None = overwatch_of(snapshot).stations.get(incident.incident_id)
    return None if station is None else station.assigned_unit


def _station_line(snapshot: WorldSnapshot, station: OverwatchStation, incident: Incident) -> str:
    assigned = station.assigned_unit
    if assigned is None:
        badge = "none"
        established = "no"
    else:
        unit = snapshot.units[assigned]
        level = "GND" if unit.flight_level_ft is None else f"FL{unit.flight_level_ft}"
        badge = f"{assigned} at {level}"
        established = "yes" if overwatch_established(unit, incident.sector) else "no"
    return (
        f"- {incident.incident_id} ({station.incident_class}): status {incident.status}, "
        f"Overwatch_Station {badge}, Overwatch_Established {established}, "
        f"accumulated overwatch {station.accumulated_s:.0f} s"
    )


def domain_context(snapshot: WorldSnapshot) -> str:
    """The App 2 state the model needs, from the cycle-start snapshot: stations with accumulated
    time, Flight_Plans, TFRs, each Unit's position and battery, Halt_Latches, and Locked_Edges.
    It contains no Route the model should fly."""
    lines = ["Drone_DFR_UTM state:"]

    lines.append("Incidents and Overwatch_Stations:")
    stations = overwatch_of(snapshot).stations
    rows = [
        _station_line(snapshot, stations[inc.incident_id], inc)
        for inc in sorted(snapshot.incidents.values(), key=lambda i: i.incident_id)
        if inc.incident_id in stations
    ]
    lines.extend(rows or ["- none"])

    lines.append("Flight_Plans:")
    plans = flight_plans_of(snapshot).by_unit
    if plans:
        for unit_id in sorted(plans):
            plan = plans[unit_id]
            path = " then ".join(plan.nodes)
            lines.append(f"- {unit_id} at FL{plan.flight_level_ft}: {path}")
    else:
        lines.append("- none")

    lines.append("TFRs:")
    tfrs = tfrs_of(snapshot).active
    if tfrs:
        lines.extend(f"- {edge}: {tfr.reason}" for edge, tfr in sorted(tfrs.items()))
    else:
        lines.append("- none")

    lines.append("Units:")
    for unit_id in sorted(snapshot.units):
        unit = snapshot.units[unit_id]
        position = unit.node if unit.edge is None else f"on {unit.edge}"
        level = "GND" if unit.flight_level_ft is None else f"FL{unit.flight_level_ft}"
        bingo = " (below Bingo_Threshold)" if unit.battery_pct < BINGO_THRESHOLD_PCT else ""
        lines.append(
            f"- {unit_id}: status {unit.status}, at {position}, {level}, "
            f"stale {'yes' if unit.stale else 'no'}, battery {unit.battery_pct}%{bingo}, "
            f"halt latch {'set' if unit.halt_latch else 'clear'}"
        )

    locked = ", ".join(
        f"{edge} ({reason})" for edge, reason in sorted(snapshot.locked_edges.items())
    )
    lines.append(f"Locked_Edges: {locked or 'none'}")
    lines.append(
        "Overwatch flight levels: " + " or ".join(f"FL{lv}" for lv in sorted(OVERWATCH_LEVELS_FT))
    )
    return "\n".join(lines)


class DfrForemanAgent(BaseForemanAgent):
    """The App 2 Foreman. It overrides only the hooks, so the core's sealed cycle applies."""

    def __init__(self, deps: ForemanDeps) -> None:
        # The station lookup is App 2 state, so the app supplies it. The core's Concerned_Incident
        # rule reads it through `ForemanDeps.holding_unit`. An explicit resolver is kept as given.
        super().__init__(replace(deps, holding_unit=deps.holding_unit or station_holder))

    def system_prompt(self) -> str:
        return SYSTEM_PROMPT

    def domain_tools(self) -> Sequence[ToolSpec]:
        return domain_tools()

    def domain_context(self, snapshot: WorldSnapshot) -> str:
        return domain_context(snapshot)

    def battery_thresholds(self) -> Sequence[int]:
        """The 35% Bingo_Threshold wakes the Foreman when a Unit falls through it (4.1, 17.8)."""
        return (BINGO_THRESHOLD_PCT,)
