"""App 2 (Drone_DFR_UTM) domain tools (design "Tool catalog", Requirements 16, 17.2-17.4, 18).

Four tools, registered by the plugin through `domain_tools()` (wired in task 21.7):

- `launch_dfr_sortie(unit_id, flight_level_ft, route)`: supplied-route `ROUTE` at 150 or 300 ft,
  `HOLD` (16.2, 16.4). The first sortie to an unassigned Overwatch_Station assigns it and sets the
  Incident to `IN_PROGRESS` (16.5). A station that already has a Unit keeps its assignment.
- `execute_bingo_fuel_rth(unit_id, vertiport_id)`: Path_Planner-routed `ROUTE` to A1 or A4 with
  `LAND`, flown at the Unit's current Flight_Level or 300 ft when that is null (16.6, 16.7). A
  Unit that holds an Overwatch_Station vacates it, and the accumulated overwatch time is kept
  (16.8).
- `declare_tfr_airspace(edge_id, reason)`: records a TFR and locks the Edge with reason `TFR`
  unless it is already locked (17.2). It is idempotent (17.3) and unlocks nothing (3.9).
- `handoff_overwatch_station(sector_id, outgoing_unit, relief_unit)`: moves the station to the
  relief Unit and sets the Incident to `IN_PROGRESS` in one update. It publishes no command
  (18.5). The handoff cause is logged (18.10).

Where each effect lives:

- The Flight_Plan of an approved ROUTE is set by `FlightPlansExtension.on_route_approved`
  (task 21.1). The tools never set it, so it is not written twice.
- The approval record for rollback (`ApprovalEffect`) is written by
  `ApprovalEffectsExtension.on_route_approved` from the draft's change to the station and the
  Incident status, which the tools below make.
- The rollback on publish failure, `HALT_LATCHED` refusal, or `CMD_REJECTED` restores the
  Flight_Plan, assignment, and Incident status through the extension hooks of task 21.1, which
  check the approval record. These tools therefore have no `compensate` hook. A second rollback
  here would run unguarded and could undo a newer approval.

Argument ranges are enforced by the argument schemas, so a bad `flight_level_ft` or
`vertiport_id` is rejected with `INVALID_ACTION` (core rule 1). The gate checks the rest (task
21.3). Effects run in the approval transaction, after the gate has validated against the same
snapshot, so an Open_Incident or station they need exists. If one is missing, they raise, the
transaction aborts, and the result is `GATE_ERROR` (5.11).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core_engine.actions.models import Command, ProposedAction
from core_engine.actions.tools import RouteBuilder, RoutingKind, ToolSpec, UnresolvableArgs
from core_engine.grid import EdgeId, NodeName, UnitId
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.models import (
    TERMINAL,
    Incident,
    IncidentStatus,
    LockReason,
    UnitState,
    UnitStatus,
    WorldSnapshot,
)

from drone_dfr_utm.state import (
    OVERWATCH_KEY,
    TFRS_KEY,
    OverwatchState,
    OverwatchStation,
    TfrState,
    with_station,
    with_tfr,
)

__all__ = [
    "DECLARE_TFR_AIRSPACE",
    "EXECUTE_BINGO_FUEL_RTH",
    "HANDOFF_OVERWATCH_STATION",
    "LAUNCH_DFR_SORTIE",
    "RTH_FLIGHT_LEVEL_FT",
    "DeclareTfrArgs",
    "ExecuteBingoFuelRthArgs",
    "HandoffCause",
    "HandoffOverwatchStationArgs",
    "LaunchDfrSortieArgs",
    "domain_tools",
    "handoff_cause",
]

LAUNCH_DFR_SORTIE: Final = "launch_dfr_sortie"
EXECUTE_BINGO_FUEL_RTH: Final = "execute_bingo_fuel_rth"
DECLARE_TFR_AIRSPACE: Final = "declare_tfr_airspace"
HANDOFF_OVERWATCH_STATION: Final = "handoff_overwatch_station"

#: Flight_Level of an RTH whose Unit reports no Flight_Level (16.6).
RTH_FLIGHT_LEVEL_FT: Final = 300

HandoffCause = Literal["STATUS_OFFLINE", "HALT_LATCHED", "FAULT_OBSTACLE", "STALE", "PLANNED_RELIEF"]


class _Args(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LaunchDfrSortieArgs(_Args):
    unit_id: UnitId
    flight_level_ft: Literal[150, 300]  # any other level is INVALID_ACTION (16.2)
    route: tuple[NodeName, ...] = Field(min_length=1, max_length=16)


class ExecuteBingoFuelRthArgs(_Args):
    unit_id: UnitId
    vertiport_id: Literal["A1", "A4"]  # any other vertiport is INVALID_ACTION (16.7)


class DeclareTfrArgs(_Args):
    edge_id: EdgeId
    reason: str = Field(min_length=1, max_length=200)

    @field_validator("reason", mode="before")
    @classmethod
    def _strip_reason(cls, value: object) -> object:
        # Strip first, so a whitespace-only reason fails the length check (17.4).
        return value.strip() if isinstance(value, str) else value


class HandoffOverwatchStationArgs(_Args):
    sector_id: Literal["D2"]
    outgoing_unit: UnitId
    relief_unit: UnitId


# --- helpers --------------------------------------------------------------------------


def _open_incident_for_sector(incidents: Mapping[str, Incident], sector: str) -> Incident | None:
    """The one Open_Incident of the Sector (1.7, 1.8 keep at most one per Sector)."""
    for incident in incidents.values():
        if incident.sector == sector and incident.status not in TERMINAL:
            return incident
    return None


def _overwatch(draft: WorldDraft) -> OverwatchState:
    return cast(OverwatchState, draft.ext(OVERWATCH_KEY))


def _station(draft: WorldDraft, incident_id: str) -> OverwatchStation:
    station = _overwatch(draft).stations.get(incident_id)
    if station is None:
        raise ValueError(f"Incident {incident_id} has no Overwatch_Station")
    return station


def _set_station_unit(draft: WorldDraft, incident_id: str, unit_id: str | None) -> None:
    """Change the assigned Unit of one station. Accumulated overwatch time is not touched."""
    state = _overwatch(draft)
    station = _station(draft, incident_id)
    draft.set_ext(
        OVERWATCH_KEY,
        with_station(state, station.model_copy(update={"assigned_unit": unit_id})),
    )


def handoff_cause(unit: UnitState) -> HandoffCause:
    """The cause logged for a handoff, from the outgoing Unit's state (18.10).

    The checks run in the order of 18.10: offline, then Halt_Latch, then FAULTED, then Stale.
    A Unit that matches none of them is an Available_Unit doing a planned relief.
    """
    if unit.status is UnitStatus.OFFLINE:
        return "STATUS_OFFLINE"
    if unit.halt_latch:
        return "HALT_LATCHED"
    if unit.status is UnitStatus.FAULTED:
        return "FAULT_OBSTACLE"
    if unit.stale:
        return "STALE"
    return "PLANNED_RELIEF"


# --- launch_dfr_sortie (16.2, 16.4, 16.5) ----------------------------------------------


def _launch_commands(
    args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder
) -> list[Command]:
    assert isinstance(args, LaunchDfrSortieArgs)
    # The supplied route is copied verbatim (16.4); the gate checks start, adjacency, locks,
    # and occupancy.
    return [routes.supplied(args.unit_id, args.route, args.flight_level_ft, "HOLD")]


def _launch_effects(draft: WorldDraft, action: ProposedAction) -> None:
    args = action.parsed_args
    assert isinstance(args, LaunchDfrSortieArgs)
    # The Incident is the Open_Incident whose Sector Node is the route's final Node (16.5).
    incident = _open_incident_for_sector(draft.incidents, args.route[-1])
    if incident is None:
        raise ValueError(f"no Open_Incident for sortie destination {args.route[-1]}")
    if _station(draft, incident.incident_id).assigned_unit is not None:
        return  # an assigned station keeps its Unit and status (16.5)
    _set_station_unit(draft, incident.incident_id, args.unit_id)
    draft.update_incident(incident.incident_id, status=IncidentStatus.IN_PROGRESS)
    draft.log(
        "STATION_ASSIGNED",
        incident_id=incident.incident_id,
        unit_id=args.unit_id,
        at=draft.now,
    )


# --- execute_bingo_fuel_rth (16.6, 16.8) -----------------------------------------------


def _rth_commands(
    args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder
) -> list[Command]:
    assert isinstance(args, ExecuteBingoFuelRthArgs)
    unit = snapshot.units.get(args.unit_id)  # type: ignore[call-overload]
    if unit is None:
        raise UnresolvableArgs(f"unit {args.unit_id!r} is not in the snapshot")
    # The RTH Flight_Level is the current one, or 300 when it is null (16.6). The Path_Planner
    # excludes the Nodes and Edges of Units in Vertical_Conflict at that level (3.2).
    level = unit.flight_level_ft if unit.flight_level_ft is not None else RTH_FLIGHT_LEVEL_FT
    return [routes.planned(args.unit_id, args.vertiport_id, level, "LAND")]


def _rth_effects(draft: WorldDraft, action: ProposedAction) -> None:
    args = action.parsed_args
    assert isinstance(args, ExecuteBingoFuelRthArgs)
    # Vacate every station this Unit holds (16.8). Accumulated time stays as it is.
    for incident_id, station in sorted(_overwatch(draft).stations.items()):
        if station.assigned_unit != args.unit_id:
            continue
        _set_station_unit(draft, incident_id, None)
        draft.log(
            "STATION_VACATED",
            sector=station.sector,
            unit_id=args.unit_id,
            at=draft.now,
        )


# --- declare_tfr_airspace (17.2, 17.3, 17.4) ---------------------------------------------


def _declare_tfr_effects(draft: WorldDraft, action: ProposedAction) -> None:
    args = action.parsed_args
    assert isinstance(args, DeclareTfrArgs)
    # Lock first, so the TFR is in place even when the Edge was already locked for another
    # reason. lock_edge keeps the first reason (17.2). Nothing here unlocks an Edge (3.9).
    newly_locked = draft.lock_edge(args.edge_id, LockReason.TFR)
    state = cast(TfrState, draft.ext(TFRS_KEY))
    updated = with_tfr(state, args.edge_id, args.reason, draft.now)  # keeps the old TFR (17.3)
    if updated is not state:
        draft.set_ext(TFRS_KEY, updated)
        draft.log("TFR_DECLARED", edge_id=args.edge_id, locked=newly_locked, at=draft.now)


# --- handoff_overwatch_station (18.1-18.5, 18.10) ----------------------------------------


def _handoff_effects(draft: WorldDraft, action: ProposedAction) -> None:
    args = action.parsed_args
    assert isinstance(args, HandoffOverwatchStationArgs)
    incident = _open_incident_for_sector(draft.incidents, args.sector_id)
    if incident is None:
        raise ValueError(f"no Open_Incident for sector {args.sector_id}")
    cause = handoff_cause(draft.units[args.outgoing_unit])
    # Station and status change in one update, with no command (18.5).
    _set_station_unit(draft, incident.incident_id, args.relief_unit)
    draft.update_incident(incident.incident_id, status=IncidentStatus.IN_PROGRESS)
    draft.log(
        "OVERWATCH_HANDOFF",
        sector=args.sector_id,
        outgoing_unit=args.outgoing_unit,
        relief_unit=args.relief_unit,
        cause=cause,
        at=draft.now,
    )


# --- registration ------------------------------------------------------------------------


def domain_tools() -> tuple[ToolSpec, ...]:
    """The App 2 domain tools, in registration order (4.2). None of them unlocks an Edge (3.9)."""
    return (
        ToolSpec(
            name=LAUNCH_DFR_SORTIE,
            args_model=LaunchDfrSortieArgs,
            routing=RoutingKind.SUPPLIED,
            description=(
                "Launch a drone sortie along a supplied route at flight level 150 or 300 ft, "
                "ending in HOLD at the final Node. The route must end at an Open Incident's "
                "Sector Node. The first sortie to a Sector takes its Overwatch_Station."
            ),
            derive_commands=_launch_commands,
            apply_effects=_launch_effects,
        ),
        ToolSpec(
            name=EXECUTE_BINGO_FUEL_RTH,
            args_model=ExecuteBingoFuelRthArgs,
            routing=RoutingKind.PATH_PLANNER,
            description=(
                "Return a Unit to vertiport A1 or A4 and land it. Use this for a Unit below "
                "35% battery. The Unit is flown at its current flight level, or 300 ft when "
                "that is unknown. Vacates the Unit's Overwatch_Station."
            ),
            derive_commands=_rth_commands,
            apply_effects=_rth_effects,
        ),
        ToolSpec(
            name=DECLARE_TFR_AIRSPACE,
            args_model=DeclareTfrArgs,
            description=(
                "Declare a temporary flight restriction on an Edge, with a reason. The Edge "
                "is locked for every Route. Idempotent. Only an Operator can lift it."
            ),
            apply_effects=_declare_tfr_effects,
        ),
        ToolSpec(
            name=HANDOFF_OVERWATCH_STATION,
            args_model=HandoffOverwatchStationArgs,
            description=(
                "Move a Sector's overwatch station from the outgoing Unit to the relief Unit. "
                "No command is sent. The Incident goes IN_PROGRESS."
            ),
            apply_effects=_handoff_effects,
        ),
    )
