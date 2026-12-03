"""UTMAirspacePolicyGate: the App 2 Policy_Gate (Requirements 16.3, 16.9, 17.1, 17.6, 17.7, 17.10,
18.1-18.4).

The gate subclasses `BasePolicyGate` and overrides only `check_domain_rules` (steering Rule 4).
The core rules of Requirement 5 run first, so these UTM rules only add rejections (5.7).

The UTM rules run in the order of the design's UTM_Gate table. The first failing rule gives the
reason code:

1. `FLIGHT_PLAN_REQUIRED` (16.9): `dispatch_unit` is never valid in App 2.
2. `INVALID_ACTION` (18.1): a handoff names a Sector with no Open_Incident, or relief equal to
   outgoing.
3. `ROUTE_INVALID` (16.3): a sortie's final Node is not the Sector Node of an Open_Incident.
4. `HANDOFF_NOT_PERMITTED` (18.2): a handoff's outgoing Unit is not the station's assigned Unit
   (including none), or is `AWAITING_RESTORE` while not Stale and not halt-latched.
5. `UNIT_UNAVAILABLE` (18.3): a handoff's relief Unit is not an Available_Unit.
6. `BINGO_FUEL` (17.7): a Tool_Call other than the RTH names a Unit below 35% as `unit_id` or
   `relief_unit`. Exactly 35% passes. An outgoing Unit is exempt.
7. `TFR_ACTIVE` (17.6): a sortie or RTH Route crosses an Edge with an active TFR.
8. `ALTITUDE_CONFLICT` (17.1): a sortie or RTH Route shares a Node or Edge with another Unit's
   Flight_Plan, and the two Flight_Levels are in Vertical_Conflict. The commanded Unit's own plan
   is excluded.
9. `RELIEF_NOT_ON_STATION` (18.4): a planned relief (an Available_Unit as outgoing) whose relief
   is not `IDLE` and stopped at the Sector Node, or is not airborne at a level outside Vertical
   Conflict with the outgoing Unit. A failover handoff skips this rule.

The rules read the snapshot only. A missing App 2 extension raises inside a rule, and the base
gate reports that as `GATE_ERROR` (5.11), so nothing is committed.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from core_engine.actions.builtins import DISPATCH_UNIT
from core_engine.actions.models import ProposedAction, ReasonCode, RouteCommand
from core_engine.gate.base_policy_gate import APPROVE, BasePolicyGate, Reject, RuleOutcome
from core_engine.world_state.models import TERMINAL, Incident, UnitStatus, WorldSnapshot
from core_engine.world_state.predicates import available, vertical_conflict

from drone_dfr_utm.state import (
    flight_plans_of,
    overwatch_of,
    route_edges,
    tfrs_of,
)
from drone_dfr_utm.tools import (
    EXECUTE_BINGO_FUEL_RTH,
    HANDOFF_OVERWATCH_STATION,
    LAUNCH_DFR_SORTIE,
    HandoffOverwatchStationArgs,
    LaunchDfrSortieArgs,
    handoff_cause,
)

__all__ = ["BINGO_THRESHOLD_PCT", "ROUTED_TOOLS", "UTMAirspacePolicyGate"]

BINGO_THRESHOLD_PCT: Final = 35
"""Bingo_Threshold (D13): a Unit below this battery level may only fly RTH or be handed over.
Exactly this level passes (17.7)."""

ROUTED_TOOLS: Final = frozenset({LAUNCH_DFR_SORTIE, EXECUTE_BINGO_FUEL_RTH})
"""Tools whose Routes the airspace rules check (16.3, 17.1, 17.6)."""

DomainRule = Callable[[ProposedAction, WorldSnapshot, int], RuleOutcome]


# --- argument and state access --------------------------------------------------------------


def _parsed[T](action: ProposedAction, model: type[T]) -> T:
    """The action's parsed arguments as `model`. The core rules have already rejected actions
    whose arguments fail their schema, so a mismatch here is a bug and raises (GATE_ERROR)."""
    args = action.parsed_args
    if not isinstance(args, model):
        raise TypeError(f"{action.tool}: parsed arguments are not {model.__name__}")
    return args


def _open_incident_for_sector(s: WorldSnapshot, sector: str) -> Incident | None:
    """The Open_Incident of a Sector, if any. At most one exists per Sector (1.7, 1.8)."""
    for incident in s.incidents.values():
        if incident.sector == sector and incident.status not in TERMINAL:
            return incident
    return None


def _open_station(s: WorldSnapshot, sector: str) -> tuple[Incident, str | None]:
    """The Open_Incident of `sector` and its station's assigned Unit. Callers run the
    `INVALID_ACTION` rule first, so a missing Incident or station is a bug and raises."""
    incident = _open_incident_for_sector(s, sector)
    if incident is None:
        raise LookupError(f"no Open_Incident for {sector} (checked by an earlier rule)")
    station = overwatch_of(s).stations.get(incident.incident_id)
    if station is None:
        raise LookupError(f"Incident {incident.incident_id} has no Overwatch_Station")
    return incident, station.assigned_unit


# --- UTM rules, in table order ----------------------------------------------------------------


def _rule_flight_plan_required(action: ProposedAction, s: WorldSnapshot, band: int) -> RuleOutcome:
    """16.9: App 2 flies only at a Flight_Level, so the App 1 `dispatch_unit` is refused."""
    if action.tool == DISPATCH_UNIT:
        return Reject(
            ReasonCode.FLIGHT_PLAN_REQUIRED,
            "dispatch_unit has no Flight_Plan in App 2; use launch_dfr_sortie or "
            "execute_bingo_fuel_rth",
        )
    return APPROVE


def _rule_handoff_names_open_sector(
    action: ProposedAction, s: WorldSnapshot, band: int
) -> RuleOutcome:
    """18.1: a handoff needs an Open_Incident for its Sector and two different Units."""
    if action.tool != HANDOFF_OVERWATCH_STATION:
        return APPROVE
    args = _parsed(action, HandoffOverwatchStationArgs)
    if _open_incident_for_sector(s, args.sector_id) is None:
        return Reject(ReasonCode.INVALID_ACTION, f"no Open_Incident for sector {args.sector_id}")
    if args.relief_unit == args.outgoing_unit:
        return Reject(
            ReasonCode.INVALID_ACTION, f"relief_unit and outgoing_unit are both {args.relief_unit}"
        )
    return APPROVE


def _rule_route_ends_at_open_sector(
    action: ProposedAction, s: WorldSnapshot, band: int
) -> RuleOutcome:
    """16.3: a sortie must end at the Sector Node of an Open_Incident."""
    if action.tool != LAUNCH_DFR_SORTIE:
        return APPROVE
    args = _parsed(action, LaunchDfrSortieArgs)
    final = args.route[-1]
    if _open_incident_for_sector(s, final) is None:
        return Reject(
            ReasonCode.ROUTE_INVALID,
            f"the sortie ends at {final}, which is not the Sector Node of an Open_Incident",
        )
    return APPROVE


def _rule_handoff_permitted(action: ProposedAction, s: WorldSnapshot, band: int) -> RuleOutcome:
    """18.2: only the station's assigned Unit can be handed over. An AWAITING_RESTORE Unit that is
    neither Stale nor halt-latched is refused. A failed or latched outgoing Unit is failover."""
    if action.tool != HANDOFF_OVERWATCH_STATION:
        return APPROVE
    args = _parsed(action, HandoffOverwatchStationArgs)
    _, assigned = _open_station(s, args.sector_id)
    if assigned != args.outgoing_unit:
        return Reject(
            ReasonCode.HANDOFF_NOT_PERMITTED,
            f"{args.outgoing_unit} is not the assigned Unit of the {args.sector_id} station "
            f"({assigned or 'none'})",
        )
    outgoing = s.units[args.outgoing_unit]
    if (
        outgoing.status is UnitStatus.AWAITING_RESTORE
        and not outgoing.stale
        and not outgoing.halt_latch
    ):
        return Reject(
            ReasonCode.HANDOFF_NOT_PERMITTED,
            f"{args.outgoing_unit} is AWAITING_RESTORE; restore it before handing over",
        )
    return APPROVE


def _rule_relief_available(action: ProposedAction, s: WorldSnapshot, band: int) -> RuleOutcome:
    """18.3: the relief Unit must be an Available_Unit."""
    if action.tool != HANDOFF_OVERWATCH_STATION:
        return APPROVE
    args = _parsed(action, HandoffOverwatchStationArgs)
    relief = s.units[args.relief_unit]
    if not available(relief):
        why = "Stale" if relief.stale else ("halt-latched" if relief.halt_latch else relief.status)
        return Reject(
            ReasonCode.UNIT_UNAVAILABLE, f"relief {args.relief_unit} is not available ({why})"
        )
    return APPROVE


def _rule_bingo_fuel(action: ProposedAction, s: WorldSnapshot, band: int) -> RuleOutcome:
    """17.7: below 35% a Unit may only RTH or be the outgoing Unit of a handoff. Any other
    Tool_Call that names it as `unit_id` or `relief_unit` is refused. Exactly 35% passes."""
    if action.tool == EXECUTE_BINGO_FUEL_RTH:
        return APPROVE  # 17.8: RTH is never blocked by battery level
    for key in ("unit_id", "relief_unit"):
        value = action.args.get(key)
        if not isinstance(value, str):
            continue
        unit = s.units.get(value)  # type: ignore[call-overload]
        if unit is not None and unit.battery_pct < BINGO_THRESHOLD_PCT:
            return Reject(
                ReasonCode.BINGO_FUEL,
                f"{value} battery {unit.battery_pct}% is below the {BINGO_THRESHOLD_PCT}% "
                "Bingo_Threshold; only RTH or a handover may use it",
            )
    return APPROVE


def _rule_tfr_active(action: ProposedAction, s: WorldSnapshot, band: int) -> RuleOutcome:
    """17.6: a Route may not cross an Edge with an active TFR, whatever its Flight_Level.
    A TFR also locks its Edge, so the core EDGE_LOCKED rule normally runs first (D12)."""
    if action.tool not in ROUTED_TOOLS:
        return APPROVE
    active = tfrs_of(s).active
    for command in action.commands:
        if not isinstance(command, RouteCommand):
            continue
        hits = [e for e in sorted(route_edges(command.waypoints)) if e in active]
        if hits:
            tfr = active[hits[0]]
            return Reject(
                ReasonCode.TFR_ACTIVE,
                f"Route for {command.unit_id} crosses {hits[0]}, under TFR: {tfr.reason}",
            )
    return APPROVE


def _rule_altitude_conflict(action: ProposedAction, s: WorldSnapshot, band: int) -> RuleOutcome:
    """17.1: a Route may not share a Node or Edge with another Unit's Flight_Plan when their
    Flight_Levels are in Vertical_Conflict. The commanded Unit's own plan does not count."""
    if action.tool not in ROUTED_TOOLS:
        return APPROVE
    plans = flight_plans_of(s).by_unit
    for command in action.commands:
        if not isinstance(command, RouteCommand):
            continue
        elements = set(command.waypoints) | route_edges(command.waypoints)
        for other in sorted(plans):
            if other == command.unit_id:
                continue
            plan = plans[other]
            if not vertical_conflict(command.flight_level_ft, plan.flight_level_ft, band):
                continue
            shared = elements & (set(plan.nodes) | plan.edges)
            if shared:
                return Reject(
                    ReasonCode.ALTITUDE_CONFLICT,
                    f"Route for {command.unit_id} at FL{command.flight_level_ft} shares "
                    f"{sorted(shared)[0]} with the Flight_Plan of {other} "
                    f"at FL{plan.flight_level_ft}",
                )
    return APPROVE


def _rule_relief_on_station(action: ProposedAction, s: WorldSnapshot, band: int) -> RuleOutcome:
    """18.4: a planned relief is stacked over the Sector Node at a level outside Vertical_Conflict
    with the outgoing Unit. A failover (outgoing failed, offline, stale, or latched) skips this."""
    if action.tool != HANDOFF_OVERWATCH_STATION:
        return APPROVE
    args = _parsed(action, HandoffOverwatchStationArgs)
    outgoing = s.units[args.outgoing_unit]
    if handoff_cause(outgoing) != "PLANNED_RELIEF":
        return APPROVE  # failover: the relief need not be on station
    relief = s.units[args.relief_unit]
    sector_node = args.sector_id
    on_station = (
        relief.status is UnitStatus.IDLE
        and relief.edge is None
        and relief.node == sector_node
        and relief.flight_level_ft is not None
        and not vertical_conflict(relief.flight_level_ft, outgoing.flight_level_ft, band)
    )
    if not on_station:
        return Reject(
            ReasonCode.RELIEF_NOT_ON_STATION,
            f"planned relief {args.relief_unit} must be IDLE and airborne over {sector_node} "
            f"at a level not in Vertical_Conflict with {args.outgoing_unit}",
        )
    return APPROVE


_DOMAIN_RULES: tuple[DomainRule, ...] = (
    _rule_flight_plan_required,
    _rule_handoff_names_open_sector,
    _rule_route_ends_at_open_sector,
    _rule_handoff_permitted,
    _rule_relief_available,
    _rule_bingo_fuel,
    _rule_tfr_active,
    _rule_altitude_conflict,
    _rule_relief_on_station,
)


class UTMAirspacePolicyGate(BasePolicyGate):
    """App 2 Policy_Gate: the inherited core rules, then the UTM rules of Requirements 16-18.

    It overrides only `check_domain_rules`. It adds rejections and never removes one.
    """

    def check_domain_rules(self, action: ProposedAction, world_state: WorldSnapshot) -> RuleOutcome:
        band = self.vertical_conflict_band_ft
        for rule in _DOMAIN_RULES:
            outcome = rule(action, world_state, band)
            if outcome.rejected:
                return outcome
        return APPROVE
