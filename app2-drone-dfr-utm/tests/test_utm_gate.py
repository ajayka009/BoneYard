"""UTMAirspacePolicyGate (task 21.3): the App 2 UTM rules with the inherited core rules.

Requirements covered: 16.3 (ROUTE_INVALID), 16.9 (FLIGHT_PLAN_REQUIRED), 17.1 (ALTITUDE_CONFLICT),
17.6 (TFR_ACTIVE), 17.7 (BINGO_FUEL, 35% passes, outgoing exempt), 17.10 (rule order), 18.1
(INVALID_ACTION for handoffs), 18.2 (HANDOFF_NOT_PERMITTED), 18.3 (UNIT_UNAVAILABLE for relief),
18.4 (RELIEF_NOT_ON_STATION, failover exempt), and 5.7 (core rules run first, the UTM hook only
adds rejections).

Most tests build snapshots by hand and call `validate_action` directly, so each outcome comes from
the gate alone. The integration tests at the end run the real App 2 tools through the real
`WorldStateGraph` and `ActionResolver`. They check that an approval commits its effects and a
rejection commits nothing. No LLM, network, or device is used.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import SectorAlert
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ProposedAction, ReasonCode, RouteCommand, ToolCall
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import ToolRegistry
from core_engine.world_state.graph import ApplyApprovedAction, ApplySectorAlert, WorldStateGraph
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    LockReason,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    initial_snapshot,
)
from drone_dfr_utm.gate import BINGO_THRESHOLD_PCT, UTMAirspacePolicyGate
from drone_dfr_utm.handlers import create_station_handler
from drone_dfr_utm.state import (
    FLIGHT_PLANS_KEY,
    OVERWATCH_KEY,
    TFRS_KEY,
    ApprovalEffectsExtension,
    FlightPlan,
    FlightPlansExtension,
    FlightPlansState,
    IncidentClass,
    OverwatchExtension,
    OverwatchState,
    OverwatchStation,
    Tfr,
    TfrExtension,
    TfrState,
    flight_plans_of,
    overwatch_of,
    plan_from_route,
    route_edges,
    tfrs_of,
)
from drone_dfr_utm.tools import (
    DECLARE_TFR_AIRSPACE,
    EXECUTE_BINGO_FUEL_RTH,
    HANDOFF_OVERWATCH_STATION,
    LAUNCH_DFR_SORTIE,
    domain_tools,
)

EXTENSIONS = (
    FlightPlansExtension(),
    TfrExtension(),
    OverwatchExtension(),
    ApprovalEffectsExtension(),
)
RUN_ID = "t1"
INC = "INC-t1-1"
ROUTE = ("A1", "A2", "B2", "C2", "D2")
APPROVED = ReasonCode.APPROVED


def _registry() -> ToolRegistry:
    reg = builtin_registry()
    for spec in domain_tools():
        reg.register(spec)
    return reg


REGISTRY = _registry()


def gate(band: int = 0) -> UTMAirspacePolicyGate:
    return UTMAirspacePolicyGate(
        clock=FakeClock(10.0), registry=REGISTRY, vertical_conflict_band_ft=band
    )


def _resolver(band: int = 0) -> ActionResolver:
    return ActionResolver(REGISTRY, run_id=RUN_ID, vertical_conflict_band_ft=band)


# --- snapshot builders ----------------------------------------------------------------------


def unit(
    unit_id: str,
    node: str,
    *,
    status: UnitStatus = UnitStatus.IDLE,
    stale: bool = False,
    battery: int = 100,
    fl: int | None = None,
    edge: str | None = None,
    latched: bool = False,
) -> UnitState:
    return UnitState(
        unit_id=unit_id,  # type: ignore[arg-type]
        node=node,  # type: ignore[arg-type]
        edge=edge,  # type: ignore[arg-type]
        status=status,
        stale=stale,
        battery_pct=battery,
        flight_level_ft=fl,
        halt_latch=latched,
    )


def open_incident(status: IncidentStatus = IncidentStatus.OPEN, incident_id: str = INC) -> Incident:
    return Incident(
        incident_id=incident_id,
        sector="D2",
        trigger="SHORT",
        created_at=1.0,
        status=status,
    )


def station(assigned: str | None = None, incident_id: str = INC) -> OverwatchStation:
    return OverwatchStation(
        incident_id=incident_id,
        incident_class=IncidentClass.CAD_911,
        assigned_unit=assigned,  # type: ignore[arg-type]
    )


def make_snapshot(
    *,
    units: Sequence[UnitState] = (),
    incidents: Sequence[Incident] = (),
    stations: Sequence[OverwatchStation] = (),
    plans: dict[str, FlightPlan] | None = None,
    tfrs: Sequence[Tfr] = (),
    locked: dict[str, LockReason] | None = None,
) -> WorldSnapshot:
    """A snapshot with unit1 at A1 and unit2 at A4 (both IDLE, ground) unless `units` overrides."""
    merged = {u.unit_id: u for u in (unit("unit1", "A1"), unit("unit2", "A4"))}
    for u in units:
        merged[u.unit_id] = u
    base = initial_snapshot(EXTENSIONS)
    ext = dict(base.ext)
    ext[FLIGHT_PLANS_KEY] = FlightPlansState(by_unit=plans or {})
    ext[OVERWATCH_KEY] = OverwatchState(stations={s.incident_id: s for s in stations})
    ext[TFRS_KEY] = TfrState(active={t.edge_id: t for t in tfrs})
    return base.model_copy(
        update={
            "units": merged,
            "ext": ext,
            "incidents": {i.incident_id: i for i in incidents},
            "locked_edges": dict(locked or {}),
        }
    )


def resolve(snapshot: WorldSnapshot, tool: str, band: int = 0, **args: Any) -> ProposedAction:
    result = _resolver(band).resolve(
        ToolCall(call_id=f"c-{tool}", tool=tool, args=args), snapshot, incident_id=INC
    )
    assert isinstance(result, ProposedAction), result
    return result


def verdict(snapshot: WorldSnapshot, tool: str, band: int = 0, **args: Any) -> ReasonCode:
    """The gate's reason code for one Tool_Call, with the 5.1 approved/code agreement checked."""
    result = gate(band).validate_action(resolve(snapshot, tool, band, **args), snapshot)
    assert result.approved == (result.reason_code is APPROVED)
    return result.reason_code


def launch(
    snapshot: WorldSnapshot,
    *,
    unit_id: str = "unit1",
    fl: int = 150,
    route: Sequence[str] = ROUTE,
    band: int = 0,
) -> ReasonCode:
    return verdict(
        snapshot,
        LAUNCH_DFR_SORTIE,
        band,
        unit_id=unit_id,
        flight_level_ft=fl,
        route=list(route),
    )


def rth(
    snapshot: WorldSnapshot, unit_id: str = "unit1", vertiport: str = "A1", band: int = 0
) -> ReasonCode:
    return verdict(snapshot, EXECUTE_BINGO_FUEL_RTH, band, unit_id=unit_id, vertiport_id=vertiport)


def handoff(
    snapshot: WorldSnapshot,
    outgoing: str,
    relief: str,
    *,
    band: int = 0,
) -> ReasonCode:
    return verdict(
        snapshot,
        HANDOFF_OVERWATCH_STATION,
        band,
        sector_id="D2",
        outgoing_unit=outgoing,
        relief_unit=relief,
    )


def open_d2(assigned: str | None = None, **extra: Any) -> WorldSnapshot:
    """An Open_Incident at D2 with its station, plus any extra snapshot fields."""
    return make_snapshot(incidents=[open_incident()], stations=[station(assigned)], **extra)


# --- structure (steering Rule 4) ------------------------------------------------------------


def test_the_gate_overrides_only_the_domain_hook() -> None:
    overridden = set(vars(UTMAirspacePolicyGate))
    assert "check_domain_rules" in overridden
    assert {"validate_action", "_result", "_decide_halt"}.isdisjoint(overridden)


def test_gate_refuses_to_run_without_the_app2_extensions() -> None:
    """A snapshot with no App 2 state fails closed (5.11): GATE_ERROR, not an approval."""
    bare = initial_snapshot(()).model_copy(update={"incidents": {INC: open_incident()}})
    action = resolve(
        bare, LAUNCH_DFR_SORTIE, unit_id="unit1", flight_level_ft=150, route=list(ROUTE)
    )
    result = gate().validate_action(action, bare)
    assert result.reason_code is ReasonCode.GATE_ERROR
    assert not result.approved


# --- FLIGHT_PLAN_REQUIRED (16.9) ------------------------------------------------------------


def test_dispatch_unit_is_refused_in_app2() -> None:
    s = open_d2()
    result = gate().validate_action(
        resolve(s, "dispatch_unit", unit_id="unit1", destination="D2"), s
    )
    assert result.reason_code is ReasonCode.FLIGHT_PLAN_REQUIRED


# --- ROUTE_INVALID (16.3) ---------------------------------------------------------------------


def test_sortie_to_the_open_sector_node_is_approved() -> None:
    assert launch(open_d2()) is APPROVED


@pytest.mark.parametrize(
    "route",
    [("A1", "A2", "B2", "C2"), ("A1", "A2", "B2", "C2", "C3")],
    ids=["ends-at-C2", "ends-at-C3"],
)
def test_sortie_must_end_at_a_sector_node_with_an_open_incident(route: tuple[str, ...]) -> None:
    assert launch(open_d2(), route=route) is ReasonCode.ROUTE_INVALID


def test_sortie_to_d2_without_an_open_incident_is_route_invalid() -> None:
    assert launch(make_snapshot()) is ReasonCode.ROUTE_INVALID


def test_sortie_to_d2_for_a_completed_incident_is_route_invalid() -> None:
    s = make_snapshot(incidents=[open_incident(IncidentStatus.COMPLETE)], stations=[station()])
    assert launch(s) is ReasonCode.ROUTE_INVALID


# --- HANDOFF INVALID_ACTION (18.1) ------------------------------------------------------------


def test_handoff_without_an_open_incident_for_the_sector_is_invalid() -> None:
    assert handoff(make_snapshot(), "unit1", "unit2") is ReasonCode.INVALID_ACTION


def test_handoff_to_the_same_unit_is_invalid() -> None:
    assert handoff(open_d2("unit1"), "unit1", "unit1") is ReasonCode.INVALID_ACTION


# --- HANDOFF_NOT_PERMITTED (18.2) -------------------------------------------------------------


def test_handoff_from_a_unit_that_does_not_hold_the_station_is_refused() -> None:
    assert handoff(
        open_d2("unit2", units=[unit("unit2", "A4", status=UnitStatus.FAULTED)]), "unit1", "unit2"
    ) is (ReasonCode.HANDOFF_NOT_PERMITTED)


def test_handoff_from_an_unassigned_station_is_refused() -> None:
    assert handoff(open_d2(None), "unit1", "unit2") is ReasonCode.HANDOFF_NOT_PERMITTED


def test_handoff_from_an_awaiting_restore_unit_that_is_not_stale_is_refused() -> None:
    s = open_d2(
        "unit1",
        units=[unit("unit1", "A1", status=UnitStatus.AWAITING_RESTORE)],
    )
    assert handoff(s, "unit1", "unit2") is ReasonCode.HANDOFF_NOT_PERMITTED


@pytest.mark.parametrize(
    "outgoing",
    [
        unit("unit1", "A1", status=UnitStatus.AWAITING_RESTORE, stale=True),
        unit("unit1", "A1", status=UnitStatus.AWAITING_RESTORE, latched=True),
        unit("unit1", "A1", status=UnitStatus.OFFLINE),
        unit("unit1", "A1", status=UnitStatus.FAULTED),
    ],
    ids=["awaiting-stale", "awaiting-latched", "offline", "faulted"],
)
def test_failed_or_latched_outgoing_unit_is_a_permitted_failover(outgoing: UnitState) -> None:
    """18.2: only an AWAITING_RESTORE Unit that is neither Stale nor latched is refused. The
    other failed states are failover, and the relief need not be on station (18.4)."""
    s = open_d2("unit1", units=[outgoing])
    assert handoff(s, "unit1", "unit2") is APPROVED


# --- relief UNIT_UNAVAILABLE (18.3) and the core latch rule ------------------------------------


@pytest.mark.parametrize(
    "relief",
    [
        unit("unit2", "A4", status=UnitStatus.FAULTED),
        unit("unit2", "A4", status=UnitStatus.OFFLINE),
        unit("unit2", "A4", stale=True),
    ],
    ids=["faulted", "offline", "stale"],
)
def test_relief_that_is_not_available_is_unit_unavailable(relief: UnitState) -> None:
    s = open_d2("unit1", units=[unit("unit1", "A1", status=UnitStatus.OFFLINE), relief])
    assert handoff(s, "unit1", "unit2") is ReasonCode.UNIT_UNAVAILABLE


def test_latched_relief_is_refused_first_by_the_core_latch_rule() -> None:
    """A latched relief is unavailable (18.3). The core HALT_LATCHED rule runs before the UTM
    rule, so it gives the reason code."""
    s = open_d2(
        "unit1",
        units=[unit("unit1", "A1", status=UnitStatus.OFFLINE), unit("unit2", "A4", latched=True)],
    )
    assert handoff(s, "unit1", "unit2") is ReasonCode.HALT_LATCHED


def test_latched_outgoing_unit_is_exempt_from_the_latch_rule_and_is_failover() -> None:
    """5.15 exempts the failed party. A latched outgoing Unit is failover (18.4), so the relief
    needs no station position."""
    s = open_d2("unit1", units=[unit("unit1", "A1", fl=150, latched=True)])
    assert handoff(s, "unit1", "unit2") is APPROVED


# --- BINGO_FUEL (17.7) -------------------------------------------------------------------------


def test_bingo_threshold_is_35_percent() -> None:
    assert BINGO_THRESHOLD_PCT == 35


@pytest.mark.parametrize(("battery", "expected"), [(34, ReasonCode.BINGO_FUEL), (35, APPROVED)])
def test_sortie_below_35_percent_is_refused_and_exactly_35_passes(
    battery: int, expected: ReasonCode
) -> None:
    s = open_d2(units=[unit("unit1", "A1", battery=battery)])
    assert launch(s) is expected


@pytest.mark.parametrize(("battery", "expected"), [(34, ReasonCode.BINGO_FUEL), (35, APPROVED)])
def test_relief_below_35_percent_is_refused_and_exactly_35_passes(
    battery: int, expected: ReasonCode
) -> None:
    s = open_d2(
        "unit1",
        units=[
            unit("unit1", "A1", status=UnitStatus.OFFLINE),
            unit("unit2", "A4", battery=battery),
        ],
    )
    assert handoff(s, "unit1", "unit2") is expected


def test_outgoing_unit_below_35_percent_is_exempt_from_bingo() -> None:
    s = open_d2(
        "unit1",
        units=[unit("unit1", "A1", status=UnitStatus.OFFLINE, battery=10)],
    )
    assert handoff(s, "unit1", "unit2") is APPROVED


@pytest.mark.parametrize("battery", [0, 20, 34], ids=["empty", "twenty", "just-below"])
def test_rth_is_never_blocked_by_battery_level(battery: int) -> None:
    s = make_snapshot(units=[unit("unit1", "C2", battery=battery, fl=150)])
    assert rth(s) is APPROVED


# --- TFR_ACTIVE (17.6) -------------------------------------------------------------------------


def test_sortie_across_an_unlocked_tfr_is_refused() -> None:
    """A TFR also locks its Edge, so the core lock normally fires first (D12). This is the
    defense-in-depth check on the same Edge."""
    s = open_d2(tfrs=[Tfr(edge_id="A2_B2", reason="DAA obstruction", declared_at=5.0)])
    assert launch(s) is ReasonCode.TFR_ACTIVE


def test_sortie_avoiding_every_tfr_is_approved() -> None:
    s = open_d2(tfrs=[Tfr(edge_id="C3_D3", reason="weather", declared_at=5.0)])
    assert launch(s) is APPROVED


def test_rth_across_a_tfr_is_refused_whatever_the_flight_level() -> None:
    base = make_snapshot(units=[unit("unit1", "C2", battery=20, fl=300)])
    resolved = resolve(base, EXECUTE_BINGO_FUEL_RTH, unit_id="unit1", vertiport_id="A1")
    first_edge = sorted(route_edges(_route_command(resolved).waypoints))[0]
    s = make_snapshot(
        units=[unit("unit1", "C2", battery=20, fl=300)],
        tfrs=[Tfr(edge_id=first_edge, reason="weather cell", declared_at=5.0)],  # type: ignore[arg-type]
    )
    assert rth(s) is ReasonCode.TFR_ACTIVE


def _route_command(action: ProposedAction) -> RouteCommand:
    commands = [c for c in action.commands if isinstance(c, RouteCommand)]
    assert len(commands) == 1
    return commands[0]


# --- ALTITUDE_CONFLICT (17.1) -----------------------------------------------------------------


def _plan_for(unit_id: str, nodes: Sequence[str], fl: int) -> dict[str, FlightPlan]:
    return {unit_id: plan_from_route(nodes, fl, f"r-{unit_id}-1")}


OTHER_THROUGH_B2 = ("A4", "A3", "B3", "B2", "C2", "D2")


def test_sortie_sharing_a_node_at_the_same_level_is_an_altitude_conflict() -> None:
    s = open_d2(plans=_plan_for("unit2", OTHER_THROUGH_B2, 150))
    assert launch(s) is ReasonCode.ALTITUDE_CONFLICT


def test_sortie_sharing_nodes_at_a_separated_level_is_approved() -> None:
    s = open_d2(plans=_plan_for("unit2", OTHER_THROUGH_B2, 300))
    assert launch(s) is APPROVED


def test_vertical_conflict_band_widens_the_altitude_rule() -> None:
    s = open_d2(plans=_plan_for("unit2", OTHER_THROUGH_B2, 300))
    assert launch(s, band=0) is APPROVED
    assert launch(s, band=150) is ReasonCode.ALTITUDE_CONFLICT  # |150 - 300| = 150 <= 150


def test_a_units_own_flight_plan_does_not_count() -> None:
    s = open_d2(plans=_plan_for("unit1", ROUTE, 150))
    assert launch(s) is APPROVED


# --- relief RELIEF_NOT_ON_STATION (18.4) -----------------------------------------------------


def _planned(relief: UnitState) -> WorldSnapshot:
    """unit1 is the assigned, available outgoing Unit (planned relief) over D2 at FL150."""
    return open_d2(
        "unit1",
        units=[unit("unit1", "D2", fl=150), relief],
    )


def test_planned_relief_stacked_over_d2_at_300_is_approved() -> None:
    assert handoff(_planned(unit("unit2", "D2", fl=300)), "unit1", "unit2") is APPROVED


@pytest.mark.parametrize(
    "relief",
    [
        unit("unit2", "C2", fl=300),  # not over the Sector Node
        unit("unit2", "D2", fl=150),  # same level as the outgoing Unit
        unit("unit2", "D2", fl=None),  # not airborne
        unit("unit2", "D2", fl=300, status=UnitStatus.MOVING),  # not IDLE
        unit("unit2", "D2", fl=300, edge="C2_D2"),  # on an Edge
    ],
    ids=["off-sector", "same-level", "ground", "moving", "on-edge"],
)
def test_planned_relief_must_be_idle_airborne_over_the_sector_at_a_separated_level(
    relief: UnitState,
) -> None:
    assert handoff(_planned(relief), "unit1", "unit2") is ReasonCode.RELIEF_NOT_ON_STATION


def test_failover_skips_the_relief_station_rule() -> None:
    s = open_d2(
        "unit1",
        units=[unit("unit1", "D2", status=UnitStatus.FAULTED, fl=150), unit("unit2", "A4")],
    )
    assert handoff(s, "unit1", "unit2") is APPROVED


# --- rule order (17.10, 5.10) and layering -----------------------------------------------------


def test_bingo_then_tfr_then_altitude_order_is_kept() -> None:
    """Three UTM rules fail at once. The first in 17.10 order gives the code: BINGO_FUEL, then
    TFR_ACTIVE, then ALTITUDE_CONFLICT."""
    tfr = [Tfr(edge_id="A2_B2", reason="DAA obstruction", declared_at=5.0)]
    plans = _plan_for("unit2", OTHER_THROUGH_B2, 150)
    low = open_d2(units=[unit("unit1", "A1", battery=30)], plans=plans, tfrs=tfr)
    assert launch(low) is ReasonCode.BINGO_FUEL
    full = open_d2(units=[unit("unit1", "A1", battery=100)], plans=plans, tfrs=tfr)
    assert launch(full) is ReasonCode.TFR_ACTIVE
    no_tfr = open_d2(units=[unit("unit1", "A1", battery=100)], plans=plans)
    assert launch(no_tfr) is ReasonCode.ALTITUDE_CONFLICT


def test_core_rules_run_before_the_utm_rules() -> None:
    """A route over a Locked_Edge is refused by the core lock first, even when the battery is also
    below the Bingo_Threshold (the core rules come before the UTM hook, 5.7)."""
    s = open_d2(
        units=[unit("unit1", "A1", battery=30)],
        locked={"A2_B2": LockReason.FAULT_OBSTACLE},
    )
    assert launch(s) is ReasonCode.EDGE_LOCKED


# --- integration: real tools, real resolver, real WorldStateGraph --------------------------------


def _graph(initial: WorldSnapshot | None = None) -> WorldStateGraph:
    return WorldStateGraph(
        FakeClock(10.0),
        EXTENSIONS,
        initial=initial,
        tools=REGISTRY,
        event_handlers=(create_station_handler(),),
    )


async def _approve(graph: WorldStateGraph, action: ProposedAction) -> Any:
    result = await graph.submit(ApplyApprovedAction(proposed=action, gate=gate()))  # type: ignore[arg-type]
    assert result.ok, result.error
    return result


def _resolve_live(
    graph: WorldStateGraph, tool: str, *, incident_id: str | None, **args: Any
) -> ProposedAction:
    result = _resolver().resolve(
        ToolCall(call_id=f"live-{tool}", tool=tool, args=args),
        graph.current(),
        incident_id=incident_id,
    )
    assert isinstance(result, ProposedAction), result
    return result


async def test_real_alert_then_real_sortie_is_approved_and_commits_its_effects() -> None:
    graph = _graph()
    try:
        await graph.submit(
            ApplySectorAlert(SectorAlert(sector="D2", trigger="SHORT", ts_ms=1), 10.0)
        )  # type: ignore[arg-type]
        inc_id = next(iter(graph.current().incidents))
        action = _resolve_live(
            graph,
            LAUNCH_DFR_SORTIE,
            incident_id=inc_id,
            unit_id="unit1",
            flight_level_ft=150,
            route=list(ROUTE),
        )
        result = await _approve(graph, action)
        assert result.validation.reason_code is APPROVED
        assert result.committed
        snap = graph.current()
        assert overwatch_of(snap).stations[inc_id].assigned_unit == "unit1"
        assert snap.incidents[inc_id].status is IncidentStatus.IN_PROGRESS
        assert flight_plans_of(snap).by_unit["unit1"].flight_level_ft == 150
    finally:
        await graph.aclose()


async def test_rejected_sortie_commits_nothing() -> None:
    graph = _graph()
    try:
        await graph.submit(
            ApplySectorAlert(SectorAlert(sector="D2", trigger="SHORT", ts_ms=1), 10.0)
        )  # type: ignore[arg-type]
        inc_id = next(iter(graph.current().incidents))
        before = graph.current()
        action = _resolve_live(
            graph,
            LAUNCH_DFR_SORTIE,
            incident_id=inc_id,
            unit_id="unit1",
            flight_level_ft=150,
            route=["A1", "A2", "B2", "C2"],
        )
        result = await _approve(graph, action)
        assert result.validation.reason_code is ReasonCode.ROUTE_INVALID
        assert result.committed is False
        assert graph.current() == before
    finally:
        await graph.aclose()


async def test_low_battery_sortie_is_refused_through_the_graph() -> None:
    initial = make_snapshot(
        units=[unit("unit1", "A1", battery=34)],
        incidents=[open_incident()],
        stations=[station()],
    )
    graph = _graph(initial)
    try:
        before = graph.current()
        action = _resolve_live(
            graph,
            LAUNCH_DFR_SORTIE,
            incident_id=INC,
            unit_id="unit1",
            flight_level_ft=150,
            route=list(ROUTE),
        )
        result = await _approve(graph, action)
        assert result.validation.reason_code is ReasonCode.BINGO_FUEL
        assert graph.current() == before
    finally:
        await graph.aclose()


async def test_real_rth_is_approved_at_low_battery_and_vacates_the_station() -> None:
    initial = make_snapshot(
        units=[unit("unit1", "D2", battery=20, fl=150)],
        incidents=[open_incident(IncidentStatus.IN_PROGRESS)],
        stations=[station("unit1")],
    )
    graph = _graph(initial)
    try:
        action = _resolve_live(
            graph, EXECUTE_BINGO_FUEL_RTH, incident_id=INC, unit_id="unit1", vertiport_id="A1"
        )
        result = await _approve(graph, action)
        assert result.validation.reason_code is APPROVED
        assert _route_command(action).end_action == "LAND"
        assert overwatch_of(graph.current()).stations[INC].assigned_unit is None
    finally:
        await graph.aclose()


async def test_real_declared_tfr_locks_the_edge_and_the_core_lock_refuses_the_next_sortie() -> None:
    """Layering: the TFR tool locks the Edge (17.2). A later sortie over that Edge is then refused
    by the core lock first, before the UTM TFR rule is reached."""
    initial = make_snapshot(incidents=[open_incident()], stations=[station()])
    graph = _graph(initial)
    try:
        declare = _resolve_live(
            graph, DECLARE_TFR_AIRSPACE, incident_id=None, edge_id="A2_B2", reason="DAA obstruction"
        )
        declared = await _approve(graph, declare)
        assert declared.validation.reason_code is APPROVED
        snap = graph.current()
        assert snap.locked_edges["A2_B2"] is LockReason.TFR
        assert tfrs_of(snap).active["A2_B2"].reason == "DAA obstruction"

        before = graph.current()
        sortie = _resolve_live(
            graph,
            LAUNCH_DFR_SORTIE,
            incident_id=INC,
            unit_id="unit1",
            flight_level_ft=150,
            route=list(ROUTE),
        )
        result = await _approve(graph, sortie)
        assert result.validation.reason_code is ReasonCode.EDGE_LOCKED
        assert graph.current() == before
    finally:
        await graph.aclose()


async def test_real_failover_handoff_moves_the_station_with_no_command() -> None:
    initial = make_snapshot(
        units=[unit("unit1", "B2", status=UnitStatus.FAULTED, fl=150)],
        incidents=[open_incident(IncidentStatus.IN_PROGRESS)],
        stations=[station("unit1")],
    )
    graph = _graph(initial)
    try:
        action = _resolve_live(
            graph,
            HANDOFF_OVERWATCH_STATION,
            incident_id=INC,
            sector_id="D2",
            outgoing_unit="unit1",
            relief_unit="unit2",
        )
        assert action.commands == ()  # 18.5: the handoff publishes no command
        result = await _approve(graph, action)
        assert result.validation.reason_code is APPROVED
        snap = graph.current()
        assert overwatch_of(snap).stations[INC].assigned_unit == "unit2"
        assert snap.incidents[INC].status is IncidentStatus.IN_PROGRESS
    finally:
        await graph.aclose()


async def test_real_planned_relief_is_refused_when_the_relief_is_not_over_the_sector() -> None:
    initial = make_snapshot(
        units=[unit("unit1", "D2", fl=150), unit("unit2", "C2", fl=300)],
        incidents=[open_incident(IncidentStatus.IN_PROGRESS)],
        stations=[station("unit1")],
    )
    graph = _graph(initial)
    try:
        before = graph.current()
        action = _resolve_live(
            graph,
            HANDOFF_OVERWATCH_STATION,
            incident_id=INC,
            sector_id="D2",
            outgoing_unit="unit1",
            relief_unit="unit2",
        )
        result = await _approve(graph, action)
        assert result.validation.reason_code is ReasonCode.RELIEF_NOT_ON_STATION
        assert graph.current() == before
        assert overwatch_of(graph.current()).stations[INC].assigned_unit == "unit1"
    finally:
        await graph.aclose()
