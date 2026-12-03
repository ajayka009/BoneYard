"""DfrScriptedFallbackPolicy decision rules (task 21.5; Requirements 26.6, 26.9, 26.14, 17.7, 18.4).

Pure tests: each case builds a snapshot and calls the policy. No LLM, no network, no devices (21.8).
The end-to-end runs through the real Foreman, gate, and publisher are in test_foreman.py.

The expected Routes are the design's preset Routes (design "Expected agent behavior per
preset"). They come out of the Path_Planner on the snapshot, and the policy does not hard-code them.
"""

from __future__ import annotations

import pytest
from core_engine.actions.builtins import SYSTEM_ACTION_NAMES
from core_engine.agent.fallback import ToolCallSpec
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    LockReason,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    initial_snapshot,
)
from core_engine.world_state.reducer import Trigger
from drone_dfr_utm.fallback import DfrScriptedFallbackPolicy, plan
from drone_dfr_utm.state import (
    FLIGHT_PLANS_KEY,
    OVERWATCH_KEY,
    TFRS_KEY,
    ApprovalEffectsExtension,
    FlightPlansExtension,
    FlightPlansState,
    IncidentClass,
    OverwatchExtension,
    OverwatchState,
    OverwatchStation,
    Tfr,
    TfrExtension,
    TfrState,
    plan_from_route,
    route_edges,
)

EXTENSIONS = (
    FlightPlansExtension(),
    TfrExtension(),
    OverwatchExtension(),
    ApprovalEffectsExtension(),
)
INC = "INC-r1-1"
SORTIE_CMD = "r1-000001"
TOOLS = {
    "launch_dfr_sortie",
    "execute_bingo_fuel_rth",
    "declare_tfr_airspace",
    "handoff_overwatch_station",
}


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
    halted_edge: str | None = None,
    far_node: str | None = None,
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
        halted_edge=halted_edge,  # type: ignore[arg-type]
        far_node=far_node,  # type: ignore[arg-type]
    )


def snapshot(
    *units: UnitState,
    status: IncidentStatus = IncidentStatus.IN_PROGRESS,
    station: str | None = None,
    plans: dict[str, object] | None = None,
    tfrs: tuple[str, ...] = (),
    locked: dict[str, LockReason] | None = None,
    incident: bool = True,
) -> WorldSnapshot:
    """A snapshot with unit1 at A1 and unit2 at A4 on the ground unless `units` overrides them."""
    merged = {
        "unit1": unit("unit1", "A1"),
        "unit2": unit("unit2", "A4"),
    }
    for u in units:
        merged[u.unit_id] = u
    base = initial_snapshot(EXTENSIONS)
    ext = dict(base.ext)
    ext[FLIGHT_PLANS_KEY] = FlightPlansState(by_unit=plans or {})  # type: ignore[arg-type]
    ext[TFRS_KEY] = TfrState(
        active={e: Tfr(edge_id=e, reason=f"DAA obstruction on {e}", declared_at=1.0) for e in tfrs}  # type: ignore[arg-type]
    )
    incidents: dict[str, Incident] = {}
    stations: dict[str, OverwatchStation] = {}
    if incident:
        incidents[INC] = Incident(
            incident_id=INC, sector="D2", trigger="SHORT", created_at=1.0, status=status
        )
        stations[INC] = OverwatchStation(
            incident_id=INC,
            incident_class=IncidentClass.CAD_911,
            assigned_unit=station,  # type: ignore[arg-type]
        )
    ext[OVERWATCH_KEY] = OverwatchState(stations=stations)
    return base.model_copy(
        update={
            "units": merged,
            "ext": ext,
            "incidents": incidents,
            "locked_edges": dict(locked or {}),
        }
    )


def spec(tool: str, **args: object) -> ToolCallSpec:
    return ToolCallSpec(tool, dict(args))


def launch(unit_id: str, fl: int, route: tuple[str, ...]) -> ToolCallSpec:
    return spec("launch_dfr_sortie", unit_id=unit_id, flight_level_ft=fl, route=list(route))


def handoff(outgoing: str, relief: str) -> ToolCallSpec:
    return spec(
        "handoff_overwatch_station", sector_id="D2", outgoing_unit=outgoing, relief_unit=relief
    )


def rth(unit_id: str, vertiport: str) -> ToolCallSpec:
    return spec("execute_bingo_fuel_rth", unit_id=unit_id, vertiport_id=vertiport)


def tfr(edge: str) -> ToolCallSpec:
    return spec("declare_tfr_airspace", edge_id=edge, reason=f"DAA obstruction on {edge}")


def trigger() -> Trigger:
    return Trigger("NEW_INCIDENT", 10.0, incident_id=INC)


def proposals(snap: WorldSnapshot) -> list[ToolCallSpec]:
    return DfrScriptedFallbackPolicy().propose(trigger(), snap, ())


# --- first sortie (16.5, 17.7) ---------------------------------------------------------------


def test_new_incident_launches_the_idle_unit_at_150_on_the_planned_route() -> None:
    assert proposals(snapshot(status=IncidentStatus.OPEN)) == [
        launch("unit1", 150, ("A1", "A2", "B2", "C2", "D2"))
    ]


def test_first_sortie_skips_a_unit_below_bingo_and_accepts_exactly_35_percent() -> None:
    low = unit("unit1", "A1", battery=34)
    assert proposals(snapshot(low, status=IncidentStatus.OPEN)) == [
        launch("unit2", 150, ("A4", "A3", "A2", "B2", "C2", "D2"))
    ]
    edge = unit("unit1", "A1", battery=35)
    assert proposals(snapshot(edge, status=IncidentStatus.OPEN))[0].args["unit_id"] == "unit1"


@pytest.mark.parametrize(
    "blocked",
    [
        unit("unit1", "A1", status=UnitStatus.MOVING),
        unit("unit1", "A1", latched=True),
        unit("unit1", "A1", stale=True),
        unit("unit1", "A1", status=UnitStatus.FAULTED),
    ],
    ids=["moving", "halt-latched", "stale", "faulted"],
)
def test_no_first_sortie_when_no_unit_is_ready(blocked: UnitState) -> None:
    other = unit("unit2", "A4", status=UnitStatus.MOVING)
    assert proposals(snapshot(blocked, other, status=IncidentStatus.OPEN)) == []


def test_first_sortie_route_avoids_a_locked_edge() -> None:
    locked = {"A2_B2": LockReason.LOCK_CORRIDOR}
    (call,) = proposals(snapshot(status=IncidentStatus.OPEN, locked=locked))
    route = call.args["route"]
    assert call.tool == "launch_dfr_sortie"
    assert route[0] == "A1" and route[-1] == "D2"
    assert "A2_B2" not in route_edges(route)


# --- failover (18.2, 18.3, 18.4, 17.6, D12) -------------------------------------------------


def test_obstacle_fault_declares_a_tfr_then_hands_over_and_launches_the_relief_at_300() -> None:
    faulted = unit(
        "unit1",
        "B2",
        status=UnitStatus.FAULTED,
        edge="B2_C2",
        fl=150,
        halted_edge="B2_C2",
        far_node="C2",
    )
    snap = snapshot(faulted, station="unit1", locked={"B2_C2": LockReason.FAULT_OBSTACLE})
    assert proposals(snap) == [
        tfr("B2_C2"),
        handoff("unit1", "unit2"),
        launch("unit2", 300, ("A4", "A3", "B3", "C3", "C2", "D2")),
    ]


def test_obstacle_fault_on_an_edge_already_under_tfr_does_not_redeclare_it() -> None:
    faulted = unit(
        "unit1", "B2", status=UnitStatus.FAULTED, edge="B2_C2", fl=150, halted_edge="B2_C2"
    )
    snap = snapshot(
        faulted, station="unit1", tfrs=("B2_C2",), locked={"B2_C2": LockReason.FAULT_OBSTACLE}
    )
    names = [c.tool for c in proposals(snap)]
    assert names == ["handoff_overwatch_station", "launch_dfr_sortie"]


def test_offline_station_unit_is_handed_over_without_a_tfr() -> None:
    offline = unit("unit1", "D2", status=UnitStatus.OFFLINE, fl=150)
    assert proposals(snapshot(offline, station="unit1")) == [
        handoff("unit1", "unit2"),
        launch("unit2", 300, ("A4", "A3", "A2", "B2", "C2", "D2")),
    ]


def test_halt_latched_station_unit_is_failover_and_gets_no_tfr() -> None:
    latched = unit("unit1", "D2", fl=150, latched=True)
    calls = proposals(snapshot(latched, station="unit1"))
    assert [c.tool for c in calls] == ["handoff_overwatch_station", "launch_dfr_sortie"]


def test_awaiting_restore_station_unit_is_left_to_the_operator() -> None:
    waiting = unit("unit1", "D2", status=UnitStatus.AWAITING_RESTORE, fl=150)
    assert proposals(snapshot(waiting, station="unit1")) == []


def test_failover_needs_an_idle_relief_with_bingo_battery() -> None:
    offline = unit("unit1", "D2", status=UnitStatus.OFFLINE, fl=150)
    for relief in (
        unit("unit2", "A4", status=UnitStatus.MOVING),
        unit("unit2", "A4", battery=34),
    ):
        assert proposals(snapshot(offline, relief, station="unit1")) == []


def test_failover_waits_when_the_relief_route_cannot_be_found() -> None:
    offline = unit("unit1", "D2", status=UnitStatus.OFFLINE, fl=150)
    # Every neighbour of A4 is locked, so unit2 has no route to D2.
    locked = {"A3_A4": LockReason.LOCK_CORRIDOR, "A4_B4": LockReason.LOCK_CORRIDOR}
    assert proposals(snapshot(offline, station="unit1", locked=locked)) == []


# --- bingo fuel (17.7, 17.8, D13) -----------------------------------------------------------


def test_bingo_station_unit_with_no_relief_flies_rth_to_the_nearest_vertiport() -> None:
    low = unit("unit1", "D2", fl=150, battery=34)
    relief_down = unit("unit2", "A4", status=UnitStatus.FAULTED)
    assert proposals(snapshot(low, relief_down, station="unit1")) == [rth("unit1", "A1")]


def test_bingo_station_unit_launches_an_idle_relief_before_handing_over() -> None:
    low = unit("unit1", "D2", fl=150, battery=34)
    assert proposals(snapshot(low, station="unit1")) == [
        launch("unit2", 300, ("A4", "A3", "A2", "B2", "C2", "D2"))
    ]


def test_bingo_station_unit_hands_over_and_returns_once_the_relief_is_on_station() -> None:
    low = unit("unit1", "D2", fl=150, battery=34)
    relief = unit("unit2", "D2", fl=300)
    assert proposals(snapshot(low, relief, station="unit1")) == [
        handoff("unit1", "unit2"),
        rth("unit1", "A1"),
    ]


def test_bingo_station_unit_waits_while_the_relief_is_inbound() -> None:
    low = unit("unit1", "D2", fl=150, battery=34)
    inbound = unit("unit2", "A3", status=UnitStatus.MOVING, fl=300)
    assert proposals(snapshot(low, inbound, station="unit1")) == []


def test_bingo_unit_off_the_station_flies_rth_without_a_handover() -> None:
    low = unit("unit1", "A2", fl=150, battery=20)
    assert proposals(snapshot(low, station="unit2")) == [rth("unit1", "A1")]


def test_rth_destination_is_the_nearer_vertiport() -> None:
    low = unit("unit1", "A3", fl=150, battery=20)
    # unit2 sits on the ground at D4, off the A3-to-A4 route, so A4 is not blocked.
    calls = proposals(snapshot(low, unit("unit2", "D4"), station="unit2"))
    assert calls == [rth("unit1", "A4")]


def test_exactly_35_percent_is_not_bingo() -> None:
    at_threshold = unit("unit1", "D2", fl=150, battery=35)
    assert proposals(snapshot(at_threshold, station="unit1")) == []


def test_a_ground_unit_below_bingo_is_not_recalled() -> None:
    low_on_ground = unit("unit1", "A1", battery=20)
    calls = proposals(snapshot(low_on_ground, status=IncidentStatus.OPEN))
    assert [c.tool for c in calls] == ["launch_dfr_sortie"]
    assert calls[0].args["unit_id"] == "unit2"


def test_bingo_rth_still_flies_after_the_incident_completes() -> None:
    low = unit("unit1", "D2", fl=150, battery=34)
    assert proposals(snapshot(low, status=IncidentStatus.COMPLETE, station=None)) == [
        rth("unit1", "A1")
    ]


# --- descent (D11, design "descent to FL150") ------------------------------------------------


def test_relief_over_the_sector_at_300_descends_to_150_when_the_level_is_free() -> None:
    relief = unit("unit2", "D2", fl=300)
    assert proposals(snapshot(relief, station="unit2")) == [launch("unit2", 150, ("D2",))]


def test_descent_waits_while_another_flight_plan_holds_the_sector_at_150() -> None:
    relief = unit("unit2", "D2", fl=300)
    other = plan_from_route(["D2", "C2", "B2", "A2", "A1"], 150, "r1-000002")
    assert proposals(snapshot(relief, station="unit2", plans={"unit1": other})) == []


# --- scope, guards, and the one-batch rule --------------------------------------------------


@pytest.mark.parametrize(
    "incident_status", [IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT]
)
def test_stuck_incidents_get_no_new_sortie(incident_status: IncidentStatus) -> None:
    assert proposals(snapshot(status=incident_status, station=None)) == []


def test_one_batch_per_cycle_so_a_later_round_proposes_nothing() -> None:
    snap = snapshot(status=IncidentStatus.OPEN)
    assert proposals(snap) != []
    assert DfrScriptedFallbackPolicy().propose(trigger(), snap, (object(),)) == []  # type: ignore[arg-type]


def test_the_policy_is_deterministic_for_identical_inputs() -> None:
    snap = snapshot(
        unit("unit1", "D2", fl=150, battery=34), unit("unit2", "D2", fl=300), station="unit1"
    )
    policy = DfrScriptedFallbackPolicy()
    assert policy.propose(trigger(), snap, ()) == policy.propose(trigger(), snap, ())
    assert plan(snap) == plan(snap)


def test_proposals_use_only_app2_tools_and_never_a_system_action() -> None:
    cases = [
        snapshot(status=IncidentStatus.OPEN),
        snapshot(
            unit(
                "unit1", "B2", status=UnitStatus.FAULTED, edge="B2_C2", fl=150, halted_edge="B2_C2"
            ),
            station="unit1",
            locked={"B2_C2": LockReason.FAULT_OBSTACLE},
        ),
        snapshot(unit("unit1", "D2", status=UnitStatus.OFFLINE, fl=150), station="unit1"),
        snapshot(unit("unit1", "D2", fl=150, battery=34), station="unit1"),
        snapshot(unit("unit2", "D2", fl=300), station="unit2"),
    ]
    names = {c.tool for snap in cases for c in plan(snap)}
    assert names and names <= TOOLS
    assert not names & set(SYSTEM_ACTION_NAMES)
    assert "dispatch_unit" not in names and "lock_corridor_edge" not in names


def test_the_band_must_be_a_valid_vertical_conflict_band() -> None:
    assert DfrScriptedFallbackPolicy(vertical_conflict_band_ft=0).vertical_conflict_band_ft == 0
    with pytest.raises(ValueError):
        DfrScriptedFallbackPolicy(vertical_conflict_band_ft=1_001)
    with pytest.raises(TypeError):
        DfrScriptedFallbackPolicy(vertical_conflict_band_ft=True)  # type: ignore[arg-type]
