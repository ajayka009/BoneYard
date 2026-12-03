"""App 2 world-state extensions (task 21.1), driven through the real WorldStateGraph actor.

Requirements covered: 16.1 (Overwatch_Station created with its Incident), 16.10-16.12 (Flight_Plan
set, released, and cleared), 16.13 and 16.14 (rollback on publish failure, HALT_LATCHED refusal,
and CMD_REJECTED, limited to what the approval set), 17.2-17.3 (TFR idempotence), 17.5 (TFR closed
with Clear_Obstacle in the same update), 18.11 (assignment kept when a Unit fails), 19.9 and 24.5
(cancellation stops the station and the stopwatch but leaves Flight_Plans alone), and 18.9 and 17.8
(plugin registration, Overwatch_Duration range, and the 35% Bingo_Threshold).

Route approvals run through the actor's real `ApplyApprovedAction` path. The test gate approves
every action and the test tool only assigns the station, so the extensions' hooks are exercised
without depending on the App 2 gate or tools, which come in tasks 21.2 and 21.3.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import (
    CmdRejected,
    FaultObstacle,
    Halted,
    NodeReached,
    RouteComplete,
    SectorAlert,
    StatusOffline,
)
from core_engine.actions.models import ProposedAction, ReasonCode, RouteCommand, ValidationResult
from core_engine.actions.tools import ToolRegistry, ToolSpec
from core_engine.plugin import resolve_plugin_class
from core_engine.settings import BoneyardSettings
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.graph import (
    ApplyApprovedAction,
    ApplySectorAlert,
    ApplyUnitMessage,
    ClearObstacle,
    CompensateCmdRejected,
    CompensateHaltLatched,
    CompensatePublishFailure,
    IncidentCancel,
    MarkStale,
    Mutation,
    Reset,
    WorldStateGraph,
)
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    LockReason,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    extension_models,
    initial_snapshot,
)
from drone_dfr_utm.handlers import classify_incident
from drone_dfr_utm.plugin import BINGO_THRESHOLD_PCT, DroneDfrUtmPlugin
from drone_dfr_utm.state import (
    APPROVAL_EFFECTS_KEY,
    FLIGHT_PLANS_KEY,
    OVERWATCH_KEY,
    TFRS_KEY,
    ApprovalEffect,
    ApprovalEffectsExtension,
    ApprovalEffectsState,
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
    approval_effects_of,
    flight_plans_of,
    overwatch_of,
    plan_from_route,
    release_reached,
    route_edges,
    tfrs_of,
    with_tfr,
)
from pydantic import BaseModel, ValidationError

APP_ROOT = Path(__file__).resolve().parents[1]
EXTENSIONS = (
    FlightPlansExtension(),
    TfrExtension(),
    OverwatchExtension(),
    ApprovalEffectsExtension(),
)
MODELS = extension_models(EXTENSIONS)
ROUTE = ("A1", "A2", "B2", "C2", "D2")
ROUTE_CMD = "r1-1"
OTHER_CMD = "r1-0"
COMMAND_IDS = frozenset({ROUTE_CMD, OTHER_CMD})
TEST_SORTIE = "test_sortie"
TEST_HANDOFF = "test_handoff"


def _settings(**extra: str) -> BoneyardSettings:
    env = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app2"}
    env.update({f"BONEYARD_{k}": v for k, v in extra.items()})
    return BoneyardSettings.load(env)


# --- test gate and tools -------------------------------------------------------------


class _ApproveAll:
    """Approves every action. Stands in for the UTM_Gate, which is task 21.3."""

    def validate_action(
        self, action: ProposedAction, world_state: WorldSnapshot
    ) -> ValidationResult:
        return ValidationResult(
            approved=True,
            reason_code=ReasonCode.APPROVED,
            message="approved by the test gate",
            action_id=action.action_id,
            action_digest=action.digest(),
        )


class _Args(BaseModel):
    incident_id: str
    unit_id: str = "unit1"


def _overwatch(draft: WorldDraft) -> OverwatchState:
    state = draft.ext(OVERWATCH_KEY)
    assert isinstance(state, OverwatchState)
    return state


def _set_station_unit(draft: WorldDraft, incident_id: str, unit_id: str | None) -> None:
    state = _overwatch(draft)
    station = state.stations[incident_id].model_copy(update={"assigned_unit": unit_id})
    stations = {**state.stations, incident_id: station}
    draft.set_ext(OVERWATCH_KEY, state.model_copy(update={"stations": stations}))
    draft.update_incident(incident_id, status=IncidentStatus.IN_PROGRESS)


def _assign_first_sortie(draft: WorldDraft, action: ProposedAction) -> None:
    """The sortie effect of task 21.2: the first sortie to an unassigned station takes it and
    the Incident goes IN_PROGRESS (16.5)."""
    incident_id = str(action.args["incident_id"])
    if _overwatch(draft).stations[incident_id].assigned_unit is None:
        _set_station_unit(draft, incident_id, str(action.args["unit_id"]))


def _handoff(draft: WorldDraft, action: ProposedAction) -> None:
    """A planned handoff (18.5): reassign the station to the relief Unit, no command."""
    _set_station_unit(draft, str(action.args["incident_id"]), str(action.args["unit_id"]))


TOOLS = ToolRegistry(
    [
        ToolSpec(name=TEST_SORTIE, args_model=_Args, apply_effects=_assign_first_sortie),
        ToolSpec(name=TEST_HANDOFF, args_model=_Args, apply_effects=_handoff),
    ]
)


def _sortie(
    action_id: str,
    incident_id: str,
    *,
    unit: str = "unit1",
    route: Sequence[str] = ROUTE,
    fl: int = 150,
    command_id: str = ROUTE_CMD,
) -> ProposedAction:
    command = RouteCommand(
        unit_id=unit, waypoints=tuple(route), flight_level_ft=fl, end_action="HOLD"
    )
    return ProposedAction(
        action_id=action_id,
        tool=TEST_SORTIE,
        args={"incident_id": incident_id, "unit_id": unit},
        commands=(command,),
        command_ids=(command_id,),
        incident_id=incident_id,
    )


def _handoff_action(action_id: str, incident_id: str, relief: str) -> ProposedAction:
    return ProposedAction(
        action_id=action_id,
        tool=TEST_HANDOFF,
        args={"incident_id": incident_id, "unit_id": relief},
        incident_id=incident_id,
    )


# --- snapshot builders --------------------------------------------------------------


def _unit(
    unit_id: str,
    node: str,
    *,
    status: UnitStatus = UnitStatus.IDLE,
    stale: bool = False,
    flight_level_ft: int | None = None,
    halted_edge: str | None = None,
) -> UnitState:
    return UnitState(
        unit_id=unit_id,  # type: ignore[arg-type]
        node=node,  # type: ignore[arg-type]
        status=status,
        stale=stale,
        flight_level_ft=flight_level_ft,
        halted_edge=halted_edge,  # type: ignore[arg-type]
    )


def _seeded(
    *,
    units: Mapping[str, UnitState] | None = None,
    plans: Mapping[str, FlightPlan] | None = None,
    last_route: Mapping[str, str] | None = None,
    stations: Sequence[OverwatchStation] = (),
    tfrs: Sequence[Tfr] = (),
    incidents: Sequence[Incident] = (),
    locked: Mapping[str, LockReason] | None = None,
) -> WorldSnapshot:
    snap = initial_snapshot(EXTENSIONS)
    ext = dict(snap.ext)
    ext[FLIGHT_PLANS_KEY] = FlightPlansState(
        by_unit=dict(plans or {}), last_route_command=dict(last_route or {})
    )
    ext[OVERWATCH_KEY] = OverwatchState(stations={s.incident_id: s for s in stations})
    ext[TFRS_KEY] = TfrState(active={t.edge_id: t for t in tfrs})
    all_units = dict(snap.units)
    all_units.update(units or {})
    return snap.model_copy(
        update={
            "units": all_units,
            "ext": ext,
            "incidents": {i.incident_id: i for i in incidents},
            "locked_edges": dict(locked or {}),
        }
    )


def _route_plan(command_id: str = ROUTE_CMD) -> FlightPlan:
    return plan_from_route(ROUTE, 150, command_id)


def _graph(snapshot: WorldSnapshot | None = None) -> WorldStateGraph:
    plugin = DroneDfrUtmPlugin(_settings())
    return WorldStateGraph(
        FakeClock(10.0),
        EXTENSIONS,
        initial=snapshot,
        event_handlers=plugin.event_handlers(),
        command_index=lambda: COMMAND_IDS,
        tools=TOOLS,
    )


async def _apply(graph: WorldStateGraph, *muts: Mutation) -> WorldSnapshot:
    for m in muts:
        result = await graph.submit(m)
        assert result.ok, result
    return graph.current()


async def _open_incident(graph: WorldStateGraph, trigger: str = "SHORT") -> str:
    snap = await _apply(
        graph, ApplySectorAlert(SectorAlert(sector="D2", trigger=trigger, ts_ms=1), 10.0)  # type: ignore[arg-type]
    )
    return next(iter(snap.incidents))


async def _approve_sortie(graph: WorldStateGraph, action: ProposedAction) -> WorldSnapshot:
    result = await graph.submit(ApplyApprovedAction(proposed=action, gate=_ApproveAll()))  # type: ignore[arg-type]
    assert result.ok and result.validation is not None and result.validation.approved, result
    return result.snapshot


# --- registration and state shape ---------------------------------------------------


def test_plugin_identity_aliases_thresholds_and_extension_keys() -> None:
    plugin = DroneDfrUtmPlugin(_settings())
    assert plugin.name == "Drone_DFR_UTM"
    assert plugin.aliases() == {"unit1": "DFR-Scout-01", "unit2": "DFR-Relief-02"}
    assert list(plugin.battery_thresholds()) == [35] == [BINGO_THRESHOLD_PCT]
    assert [e.key for e in plugin.world_state_extensions()] == [
        FLIGHT_PLANS_KEY,
        TFRS_KEY,
        OVERWATCH_KEY,
        APPROVAL_EFFECTS_KEY,
    ]
    assert [h.name for h in plugin.event_handlers()] == ["app2.create_station"]


@pytest.mark.parametrize("value", ["5", "120", "3600"])
def test_overwatch_duration_within_range_is_accepted(value: str) -> None:
    plugin = DroneDfrUtmPlugin(_settings(OVERWATCH_DURATION_S=value))
    assert plugin.validate_settings(plugin.settings) == []


@pytest.mark.parametrize("value", ["4.9", "3600.5", "0"])
def test_overwatch_duration_outside_range_names_the_setting(value: str) -> None:
    plugin = DroneDfrUtmPlugin(_settings(OVERWATCH_DURATION_S=value))
    errors = plugin.validate_settings(plugin.settings)
    assert len(errors) == 1
    assert "BONEYARD_OVERWATCH_DURATION_S" in errors[0]


def test_entry_point_is_declared_and_resolves_to_the_plugin_class() -> None:
    data = tomllib.loads((APP_ROOT / "pyproject.toml").read_text())
    assert data["project"]["entry-points"]["boneyard.apps"]["app2"] == (
        "drone_dfr_utm.plugin:DroneDfrUtmPlugin"
    )

    class _EP:
        name = "app2"

        def load(self) -> type:
            return DroneDfrUtmPlugin

    assert resolve_plugin_class("app2", [_EP()]) is DroneDfrUtmPlugin


def test_initial_snapshot_holds_empty_app2_state_and_round_trips() -> None:
    snap = initial_snapshot(EXTENSIONS)
    assert flight_plans_of(snap) == FlightPlansState()
    assert tfrs_of(snap) == TfrState()
    assert overwatch_of(snap) == OverwatchState()
    assert approval_effects_of(snap) == ApprovalEffectsState()
    assert WorldSnapshot.from_json(snap.to_json(), MODELS) == snap


def test_classification_maps_short_to_cad_911_and_long_to_thermal_anomaly() -> None:
    assert classify_incident("SHORT") is IncidentClass.CAD_911
    assert classify_incident("LONG") is IncidentClass.THERMAL_ANOMALY


# --- pure helpers -------------------------------------------------------------------


def test_flight_plan_edges_must_join_the_nodes() -> None:
    with pytest.raises(ValidationError):
        FlightPlan(
            nodes=("A1", "A2"),
            edges=frozenset({"A1_B1"}),  # type: ignore[arg-type]
            flight_level_ft=150,
            command_id=ROUTE_CMD,
        )


def test_route_edges_of_a_single_node_route_are_empty() -> None:
    assert route_edges(("D2",)) == frozenset()
    assert route_edges(ROUTE) == frozenset({"A1_A2", "A2_B2", "B2_C2", "C2_D2"})


def test_release_reached_finishes_only_the_previous_node_and_its_edge() -> None:
    plan = _route_plan()
    once = release_reached(plan, "A1", "A2")
    assert once.nodes == ("A2", "B2", "C2", "D2")
    assert once.edges == frozenset({"A2_B2", "B2_C2", "C2_D2"})
    assert release_reached(once, "A2", "D2") is once  # not the next step: nothing released


def test_with_tfr_keeps_the_first_reason_and_time() -> None:
    first = with_tfr(TfrState(), "B2_C2", "DAA obstruction", 5.0)
    again = with_tfr(first, "B2_C2", "weather", 9.0)
    assert again is first
    assert again.active["B2_C2"] == Tfr(edge_id="B2_C2", reason="DAA obstruction", declared_at=5.0)


# --- station creation (16.1) --------------------------------------------------------


async def test_alert_creates_incident_and_station_in_one_update() -> None:
    graph = _graph()
    try:
        snap = await _apply(
            graph, ApplySectorAlert(SectorAlert(sector="D2", trigger="SHORT", ts_ms=1), 10.0)
        )
        inc_id = next(iter(snap.incidents))
        station = overwatch_of(snap).stations[inc_id]
        assert station.incident_class is IncidentClass.CAD_911
        assert station.assigned_unit is None
        assert station.accumulating is True
        assert station.accumulated_s == 0.0
        assert station.first_established_at is None
    finally:
        await graph.aclose()


async def test_long_alert_station_is_a_thermal_anomaly() -> None:
    graph = _graph()
    try:
        inc_id = await _open_incident(graph, "LONG")
        station = overwatch_of(graph.current()).stations[inc_id]
        assert station.incident_class is IncidentClass.THERMAL_ANOMALY
    finally:
        await graph.aclose()


async def test_duplicate_alert_keeps_the_single_station_of_the_open_incident() -> None:
    graph = _graph()
    try:
        inc_id = await _open_incident(graph)
        snap = await _apply(
            graph, ApplySectorAlert(SectorAlert(sector="D2", trigger="LONG", ts_ms=2), 11.0)
        )
        assert list(overwatch_of(snap).stations) == [inc_id]
        assert len(snap.incidents) == 1
    finally:
        await graph.aclose()


async def test_reset_clears_stations_and_all_app2_state() -> None:
    graph = _graph()
    try:
        await _open_incident(graph)
        snap = await _apply(graph, Reset())
        assert overwatch_of(snap) == OverwatchState()
        assert flight_plans_of(snap) == FlightPlansState()
        assert snap.incidents == {}
    finally:
        await graph.aclose()


# --- Flight_Plan release and clearing (16.11, 16.12) ----------------------------------


async def test_node_reached_releases_the_previous_node_and_edge_on_the_real_graph() -> None:
    graph = _graph(
        _seeded(
            units={"unit1": _unit("unit1", "A1", flight_level_ft=150)},
            plans={"unit1": _route_plan()},
            last_route={"unit1": ROUTE_CMD},
        )
    )
    try:
        snap = await _apply(
            graph, ApplyUnitMessage(NodeReached(unit_id="unit1", seq=1, ts_ms=1, node="A2"), 10.0)  # type: ignore[arg-type]
        )
        plan = flight_plans_of(snap).by_unit["unit1"]
        assert plan.nodes == ("A2", "B2", "C2", "D2")
        assert "A1_A2" not in plan.edges
        # Off-plan reports change nothing (the Unit did not follow the Route).
        snap2 = await _apply(
            graph, ApplyUnitMessage(NodeReached(unit_id="unit1", seq=2, ts_ms=2, node="B1"), 11.0)  # type: ignore[arg-type]
        )
        assert flight_plans_of(snap2).by_unit["unit1"] == plan
    finally:
        await graph.aclose()


@pytest.mark.parametrize(
    "message",
    [
        RouteComplete(unit_id="unit1", seq=1, ts_ms=1, command_id=ROUTE_CMD, node="D2"),  # type: ignore[arg-type]
        Halted(
            unit_id="unit1",  # type: ignore[arg-type]
            seq=1,
            ts_ms=1,
            command_id="h-1",
            node="A1",
            edge_id="",
            flight_level_ft=150,
        ),
        CmdRejected(unit_id="unit1", seq=1, ts_ms=1, command_id=ROUTE_CMD, reason="BUSY"),  # type: ignore[arg-type]
        FaultObstacle(
            unit_id="unit1",  # type: ignore[arg-type]
            seq=1,
            ts_ms=1,
            edge_id="A1_A2",
            node="A1",
            flight_level_ft=150,
            cause="TOF_OBSTACLE",
        ),
        StatusOffline(unit_id="unit1", lwt=True),  # type: ignore[arg-type]
    ],
    ids=["ROUTE_COMPLETE", "HALTED", "CMD_REJECTED_last", "FAULT_OBSTACLE", "STATUS_OFFLINE"],
)
async def test_unit_events_that_end_the_route_clear_the_flight_plan(message: object) -> None:
    graph = _graph(
        _seeded(
            units={"unit1": _unit("unit1", "A1", flight_level_ft=150)},
            plans={"unit1": _route_plan()},
            last_route={"unit1": ROUTE_CMD},
        )
    )
    try:
        snap = await _apply(graph, ApplyUnitMessage(message, 10.0))  # type: ignore[arg-type]
        assert "unit1" not in flight_plans_of(snap).by_unit
    finally:
        await graph.aclose()


async def test_cmd_rejected_for_another_command_keeps_the_flight_plan() -> None:
    graph = _graph(
        _seeded(
            units={"unit1": _unit("unit1", "A1", flight_level_ft=150)},
            plans={"unit1": _route_plan()},
            last_route={"unit1": ROUTE_CMD},
        )
    )
    try:
        snap = await _apply(
            graph,
            ApplyUnitMessage(
                CmdRejected(unit_id="unit1", seq=1, ts_ms=1, command_id=OTHER_CMD, reason="BUSY"),  # type: ignore[arg-type]
                10.0,
            ),
        )
        assert flight_plans_of(snap).by_unit["unit1"].command_id == ROUTE_CMD
    finally:
        await graph.aclose()


async def test_stale_unit_clears_its_flight_plan_and_keeps_its_station() -> None:
    station = OverwatchStation(
        incident_id="INC-local-1",
        incident_class=IncidentClass.CAD_911,
        assigned_unit="unit1",
    )
    incident = Incident(
        incident_id="INC-local-1",
        sector="D2",
        trigger="SHORT",
        created_at=1.0,
        status=IncidentStatus.IN_PROGRESS,
    )
    graph = _graph(
        _seeded(
            units={"unit1": _unit("unit1", "A1", flight_level_ft=150)},
            plans={"unit1": _route_plan()},
            last_route={"unit1": ROUTE_CMD},
            stations=[station],
            incidents=[incident],
        )
    )
    try:
        snap = await _apply(graph, MarkStale(unit_id="unit1", observed_telemetry_at=None))
        assert "unit1" not in flight_plans_of(snap).by_unit
        assert overwatch_of(snap).stations["INC-local-1"].assigned_unit == "unit1"  # 18.11
    finally:
        await graph.aclose()


async def test_faulted_unit_keeps_its_station_assignment() -> None:
    station = OverwatchStation(
        incident_id="INC-local-1",
        incident_class=IncidentClass.CAD_911,
        assigned_unit="unit1",
    )
    graph = _graph(
        _seeded(
            units={"unit1": _unit("unit1", "A1", flight_level_ft=150)},
            stations=[station],
            incidents=[
                Incident(
                    incident_id="INC-local-1",
                    sector="D2",
                    trigger="SHORT",
                    created_at=1.0,
                    status=IncidentStatus.IN_PROGRESS,
                )
            ],
        )
    )
    try:
        snap = await _apply(
            graph,
            ApplyUnitMessage(
                FaultObstacle(
                    unit_id="unit1",  # type: ignore[arg-type]
                    seq=1,
                    ts_ms=1,
                    edge_id="A1_A2",
                    node="A1",
                    flight_level_ft=150,
                    cause="TOF_OBSTACLE",
                ),
                10.0,
            ),
        )
        assert overwatch_of(snap).stations["INC-local-1"].assigned_unit == "unit1"
    finally:
        await graph.aclose()


# --- TFR airspace and Clear_Obstacle (17.5) ------------------------------------------


async def test_clear_obstacle_closes_the_tfr_in_the_same_update() -> None:
    graph = _graph(
        _seeded(
            units={"unit1": _unit("unit1", "B2")},
            locked={"B2_C2": LockReason.TFR, "C2_D2": LockReason.TFR},
            tfrs=[
                Tfr(edge_id="B2_C2", reason="DAA obstruction", declared_at=5.0),
                Tfr(edge_id="C2_D2", reason="weather", declared_at=6.0),
            ],
        )
    )
    try:
        result = await graph.submit(ClearObstacle(edge_id="B2_C2", session="op-1"))  # type: ignore[arg-type]
        assert result.ok
        snap = result.snapshot
        assert "B2_C2" not in snap.locked_edges
        assert set(tfrs_of(snap).active) == {"C2_D2"}  # other TFRs untouched
        assert "TFR_CLOSED" in [log.event for log in result.logs]
    finally:
        await graph.aclose()


async def test_clear_obstacle_on_a_fault_lock_without_a_tfr_leaves_tfrs_alone() -> None:
    graph = _graph(
        _seeded(
            units={"unit1": _unit("unit1", "A1")},
            locked={"A1_A2": LockReason.FAULT_OBSTACLE},
            tfrs=[Tfr(edge_id="C2_D2", reason="weather", declared_at=6.0)],
        )
    )
    try:
        before = tfrs_of(graph.current())
        result = await graph.submit(ClearObstacle(edge_id="A1_A2", session="op-1"))  # type: ignore[arg-type]
        assert result.ok
        assert tfrs_of(result.snapshot) == before
    finally:
        await graph.aclose()


# --- cancellation (24.5, 19.9) ----------------------------------------------------------


async def test_incident_cancel_vacates_the_station_and_keeps_flight_plans() -> None:
    incident = Incident(
        incident_id="INC-local-1",
        sector="D2",
        trigger="SHORT",
        created_at=1.0,
        status=IncidentStatus.IN_PROGRESS,
    )
    station = OverwatchStation(
        incident_id="INC-local-1",
        incident_class=IncidentClass.CAD_911,
        assigned_unit="unit1",
        accumulated_s=42.0,
    )
    seeded = _seeded(
        units={"unit1": _unit("unit1", "A1", flight_level_ft=150)},
        plans={"unit1": _route_plan()},
        last_route={"unit1": ROUTE_CMD},
        stations=[station],
        incidents=[incident],
    )
    graph = _graph(seeded)
    try:
        snap = await _apply(
            graph, IncidentCancel(incident_id="INC-local-1", reason="Dock blocked", session="op-1")
        )
        cancelled = overwatch_of(snap).stations["INC-local-1"]
        assert cancelled.assigned_unit is None
        assert cancelled.accumulating is False
        assert cancelled.accumulated_s == 42.0  # 24.5: accumulation is not reset
        assert cancelled.stopped_at == 10.0  # never established: stopwatch stops at cancel time
        assert flight_plans_of(snap) == flight_plans_of(seeded)
        assert snap.incidents["INC-local-1"].status is IncidentStatus.CANCELLED
    finally:
        await graph.aclose()


async def test_cancel_after_first_overwatch_keeps_the_established_time() -> None:
    incident = Incident(
        incident_id="INC-local-1",
        sector="D2",
        trigger="SHORT",
        created_at=1.0,
        status=IncidentStatus.IN_PROGRESS,
    )
    station = OverwatchStation(
        incident_id="INC-local-1",
        incident_class=IncidentClass.CAD_911,
        assigned_unit="unit1",
        first_established_at=20.0,
    )
    graph = _graph(_seeded(stations=[station], incidents=[incident]))
    try:
        snap = await _apply(
            graph, IncidentCancel(incident_id="INC-local-1", reason="Dock blocked", session="op-1")
        )
        cancelled = overwatch_of(snap).stations["INC-local-1"]
        assert cancelled.first_established_at == 20.0
        assert cancelled.stopped_at is None
    finally:
        await graph.aclose()


# --- approval effects and rollback (16.13, 16.14) ------------------------------------


async def test_approved_sortie_sets_plan_station_status_and_its_effect() -> None:
    graph = _graph()
    try:
        inc = await _open_incident(graph)
        snap = await _approve_sortie(graph, _sortie("act-1", inc))
        plan = flight_plans_of(snap).by_unit["unit1"]
        assert plan.nodes == ROUTE
        assert plan.flight_level_ft == 150
        assert plan.command_id == ROUTE_CMD
        assert flight_plans_of(snap).last_route_command["unit1"] == ROUTE_CMD
        assert overwatch_of(snap).stations[inc].assigned_unit == "unit1"
        assert snap.incidents[inc].status is IncidentStatus.IN_PROGRESS

        effect = approval_effects_of(snap).by_command[ROUTE_CMD]
        assert effect.incident_id == inc
        assert effect.before_plan is None
        assert effect.before_assigned is None
        assert effect.before_status is IncidentStatus.OPEN
        assert effect.after_assigned == "unit1"
        assert effect.after_status is IncidentStatus.IN_PROGRESS
        # The whole populated state survives the snapshot round trip (2.9).
        assert WorldSnapshot.from_json(snap.to_json(), MODELS) == snap
    finally:
        await graph.aclose()


async def test_publish_failure_restores_the_values_from_before_the_sortie() -> None:
    graph = _graph()
    try:
        inc = await _open_incident(graph)
        await _approve_sortie(graph, _sortie("act-1", inc))
        result = await graph.submit(CompensatePublishFailure(action_id="act-1"))
        assert result.ok
        snap = result.snapshot
        assert "unit1" not in flight_plans_of(snap).by_unit
        assert flight_plans_of(snap).last_route_command.get("unit1") is None
        assert overwatch_of(snap).stations[inc].assigned_unit is None
        assert snap.incidents[inc].status is IncidentStatus.OPEN
        assert ROUTE_CMD not in approval_effects_of(snap).by_command
    finally:
        await graph.aclose()


async def test_halt_latched_refusal_rolls_back_like_a_publish_failure() -> None:
    graph = _graph()
    try:
        inc = await _open_incident(graph)
        await _approve_sortie(graph, _sortie("act-1", inc))
        snap = (await graph.submit(CompensateHaltLatched(action_id="act-1"))).snapshot
        assert "unit1" not in flight_plans_of(snap).by_unit
        assert overwatch_of(snap).stations[inc].assigned_unit is None
        assert snap.incidents[inc].status is IncidentStatus.OPEN
    finally:
        await graph.aclose()


async def test_cmd_rejected_clears_the_plan_and_rolls_back_station_and_status() -> None:
    graph = _graph()
    try:
        inc = await _open_incident(graph)
        await _approve_sortie(graph, _sortie("act-1", inc))
        result = await graph.submit(CompensateCmdRejected(unit_id="unit1", command_id=ROUTE_CMD))
        assert result.ok
        snap = result.snapshot
        assert "unit1" not in flight_plans_of(snap).by_unit
        assert overwatch_of(snap).stations[inc].assigned_unit is None
        assert snap.incidents[inc].status is IncidentStatus.OPEN
        assert ROUTE_CMD not in approval_effects_of(snap).by_command
    finally:
        await graph.aclose()


async def test_cmd_rejected_does_not_undo_a_handoff_made_after_the_sortie() -> None:
    graph = _graph()
    try:
        inc = await _open_incident(graph)
        await _approve_sortie(graph, _sortie("act-1", inc))
        handoff = ApplyApprovedAction(
            proposed=_handoff_action("act-2", inc, "unit2"),
            gate=_ApproveAll(),  # type: ignore[arg-type]
        )
        await graph.submit(handoff)
        rejected = CompensateCmdRejected(unit_id="unit1", command_id=ROUTE_CMD)
        snap = (await graph.submit(rejected)).snapshot
        # 16.14: the station and status no longer hold the values the sortie set, so they stay.
        assert overwatch_of(snap).stations[inc].assigned_unit == "unit2"
        assert snap.incidents[inc].status is IncidentStatus.IN_PROGRESS
        assert "unit1" not in flight_plans_of(snap).by_unit
    finally:
        await graph.aclose()


async def test_rollback_never_changes_a_terminal_incident() -> None:
    graph = _graph()
    try:
        inc = await _open_incident(graph)
        await _approve_sortie(graph, _sortie("act-1", inc))
        await graph.submit(IncidentCancel(incident_id=inc, reason="Dock blocked", session="op-1"))
        result = await graph.submit(CompensatePublishFailure(action_id="act-1"))
        assert result.ok
        assert result.snapshot.incidents[inc].status is IncidentStatus.CANCELLED
        assert overwatch_of(result.snapshot).stations[inc].assigned_unit is None
    finally:
        await graph.aclose()


async def test_late_rejection_of_a_superseded_sortie_leaves_the_station_alone() -> None:
    graph = _graph()
    try:
        inc = await _open_incident(graph)
        await _approve_sortie(graph, _sortie("act-1", inc, command_id=ROUTE_CMD))
        # A newer route for the same Unit (no station change) replaces the first one.
        await _approve_sortie(graph, _sortie("act-2", inc, command_id=OTHER_CMD))
        rejected = CompensateCmdRejected(unit_id="unit1", command_id=ROUTE_CMD)
        snap = (await graph.submit(rejected)).snapshot
        assert overwatch_of(snap).stations[inc].assigned_unit == "unit1"
        assert snap.incidents[inc].status is IncidentStatus.IN_PROGRESS
        assert flight_plans_of(snap).by_unit["unit1"].command_id == OTHER_CMD
    finally:
        await graph.aclose()


async def test_route_completion_drops_the_approval_record() -> None:
    graph = _graph()
    try:
        inc = await _open_incident(graph)
        await _approve_sortie(graph, _sortie("act-1", inc))
        snap = await _apply(
            graph,
            ApplyUnitMessage(
                RouteComplete(unit_id="unit1", seq=1, ts_ms=1, command_id=ROUTE_CMD, node="D2"),  # type: ignore[arg-type]
                10.0,
            ),
        )
        assert ROUTE_CMD not in approval_effects_of(snap).by_command
        assert "unit1" not in flight_plans_of(snap).by_unit
    finally:
        await graph.aclose()


def test_approval_effect_with_an_incident_needs_its_status_before_and_after() -> None:
    with pytest.raises(ValidationError):
        ApprovalEffect(command_id=ROUTE_CMD, unit_id="unit1", incident_id="INC-local-1")
