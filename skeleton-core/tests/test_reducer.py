"""Example tests for the pure unit-message reducer (task 4.2, Requirement 1).

The reference-fold property test is Property 4 (task 4.7); these are the rule-by-rule examples.
"""

from __future__ import annotations

from contracts.messages import (
    AuxDone,
    CmdRejected,
    FaultObstacle,
    Halted,
    NodeReached,
    PositionLost,
    Recovered,
    RouteComplete,
    SectorAlert,
    StatusOffline,
    Telemetry,
)
from core_engine.world_state.models import (
    ActiveRoute,
    IncidentStatus,
    LockReason,
    UnitStatus,
    initial_snapshot,
)
from core_engine.world_state.reducer import reduce


def _tel(seq: int, node: str = "A2", edge: str = "", status: str = "MOVING", battery: int = 90, fl=None):
    return Telemetry(
        unit_id="unit1", seq=seq, ts_ms=seq, node=node, edge_id=edge,
        status=status, battery_pct=battery, flight_level_ft=fl,
    )


def _apply(s, *msgs, now: float = 10.0, **kw):
    triggers, logs = [], []
    for m in msgs:
        s, t, log = reduce(s, m, now, **kw)
        triggers += t
        logs += log
    return s, triggers, logs


def test_telemetry_applies_all_fields_and_clears_stale():
    s0 = initial_snapshot()
    s0 = s0.model_copy(update={"units": {**s0.units, "unit1": s0.units["unit1"].model_copy(update={"stale": True})}})
    s, t, _ = reduce(s0, _tel(1, node="B2", edge="B2_C2", battery=77, fl=150), 5.0)
    u = s.units["unit1"]
    assert (u.node, u.edge, u.status, u.battery_pct, u.flight_level_ft) == ("B2", "B2_C2", UnitStatus.MOVING, 77, 150)
    assert (u.stale, u.last_seq, u.last_telemetry_at) == (False, 1, 5.0)
    assert s.version == s0.version and t == ()


def test_stale_or_duplicate_seq_is_discarded():
    s1, _, _ = reduce(initial_snapshot(), _tel(5), 1.0)
    for seq in (5, 4):
        s2, t, log = reduce(s1, _tel(seq, node="B2"), 2.0)
        assert s2 is s1 and t == () and log[0].fields["reason"] == "STALE_SEQ"


def test_status_offline_ignores_seq_and_resets_it():
    s1, _, _ = reduce(initial_snapshot(), _tel(5, node="A2", fl=150), 1.0)
    s2, t, _ = reduce(s1, StatusOffline(unit_id="unit1", lwt=True), 2.0)
    u = s2.units["unit1"]
    assert u.status is UnitStatus.OFFLINE and u.last_seq is None
    assert (u.node, u.flight_level_ft, u.battery_pct) == ("A2", 150, 90)
    assert [x.kind for x in t] == ["STATUS_OFFLINE"]
    # The first message after reconnection applies, even with a low sequence number (1.5),
    # and moves the Unit to AWAITING_RESTORE at its last known Node (10.6).
    s3, _, _ = reduce(s2, _tel(0, node="C3", status="IDLE", battery=50), 3.0)
    u = s3.units["unit1"]
    assert u.status is UnitStatus.AWAITING_RESTORE and u.node == "A2" and u.battery_pct == 50
    # It stays AWAITING_RESTORE even when telemetry reports IDLE.
    s4, _, _ = reduce(s3, _tel(1, node="C3", status="IDLE"), 4.0)
    assert s4.units["unit1"].status is UnitStatus.AWAITING_RESTORE and s4.units["unit1"].node == "A2"


def test_fault_obstacle_locks_edge_and_records_far_node():
    s, t, _ = _apply(
        initial_snapshot(),
        _tel(1, node="B2", edge="B2_C2", fl=150),
        FaultObstacle(unit_id="unit1", seq=2, ts_ms=2, edge_id="B2_C2", node="B2", flight_level_ft=150, cause="TOF_OBSTACLE"),
    )
    u = s.units["unit1"]
    assert u.status is UnitStatus.FAULTED and u.halted_edge == "B2_C2" and u.far_node == "C2"
    assert u.flight_level_ft == 150 and s.locked_edges == {"B2_C2": LockReason.FAULT_OBSTACLE}
    assert [x.kind for x in t] == ["FAULT_OBSTACLE"]


def test_fault_obstacle_keeps_first_lock_reason():
    s0 = initial_snapshot().model_copy(update={"locked_edges": {"A1_A2": LockReason.TFR}})
    s, _, _ = reduce(s0, FaultObstacle(unit_id="unit1", seq=1, ts_ms=1, edge_id="A1_A2", node="A1", flight_level_ft=None, cause="SIM_OBSTACLE"), 1.0)
    assert s.locked_edges == {"A1_A2": LockReason.TFR}


def test_fault_obstacle_with_empty_or_unknown_edge_faults_without_lock():
    for edge in ("", "Z9_Z8"):
        s, t, _ = reduce(initial_snapshot(), FaultObstacle(unit_id="unit1", seq=1, ts_ms=1, edge_id=edge, node="A1", flight_level_ft=None, cause="TOF_ERROR"), 1.0)
        assert s.units["unit1"].status is UnitStatus.FAULTED and s.locked_edges == {}
        assert [x.kind for x in t] == ["FAULT_OBSTACLE"]


def test_unknown_unit_or_node_is_discarded():
    s0 = initial_snapshot()
    bad_unit = Telemetry.model_construct(**{**_tel(1).model_dump(), "unit_id": "unit9"})
    bad_node = NodeReached.model_construct(unit_id="unit1", seq=1, ts_ms=1, type="NODE_REACHED", node="E1")
    for m in (bad_unit, bad_node):
        s, t, log = reduce(s0, m, 1.0)
        assert s is s0 and t == () and log[0].event == "MESSAGE_DISCARDED"


def test_position_lost_sets_awaiting_restore_and_keeps_position():
    s, t, _ = _apply(initial_snapshot(), _tel(1, node="B2", edge="B2_C2", fl=300), PositionLost(unit_id="unit1", seq=2, ts_ms=2))
    u = s.units["unit1"]
    assert u.status is UnitStatus.AWAITING_RESTORE and (u.node, u.edge, u.flight_level_ft) == ("B2", "B2_C2", 300)
    assert s.locked_edges == {} and [x.kind for x in t] == ["POSITION_LOST"]


def test_node_reached_route_complete_and_active_route():
    s0 = initial_snapshot()
    route = ActiveRoute(command_id="r-000001", waypoints=("A1", "A2"))
    s0 = s0.model_copy(update={"units": {**s0.units, "unit1": s0.units["unit1"].model_copy(update={"active_route": route, "edge": "A1_A2", "status": UnitStatus.MOVING})}})
    s, t, _ = _apply(
        s0,
        NodeReached(unit_id="unit1", seq=1, ts_ms=1, node="A2"),
        RouteComplete(unit_id="unit1", seq=2, ts_ms=2, command_id="r-000001", node="A2"),
    )
    u = s.units["unit1"]
    assert (u.node, u.edge, u.status, u.active_route) == ("A2", None, UnitStatus.IDLE, None)
    assert (u.last_route_complete.command_id, u.last_route_complete.node) == ("r-000001", "A2")
    assert [x.kind for x in t] == ["ROUTE_COMPLETE"]


def test_recovered_moves_to_far_node():
    s, t, _ = _apply(
        initial_snapshot(),
        _tel(1, node="B2", edge="B2_C2"),
        FaultObstacle(unit_id="unit1", seq=2, ts_ms=2, edge_id="B2_C2", node="B2", flight_level_ft=None, cause="TOF_OBSTACLE"),
        Recovered(unit_id="unit1", seq=3, ts_ms=3, node="C2"),
    )
    u = s.units["unit1"]
    assert (u.status, u.node, u.edge, u.halted_edge, u.far_node) == (UnitStatus.IDLE, "C2", None, None, None)
    assert s.locked_edges == {"B2_C2": LockReason.FAULT_OBSTACLE}  # only Clear_Obstacle unlocks
    assert t[-1].kind == "RECOVERED"


def _halted(seq, node, edge, fl=None):
    return Halted(unit_id="unit1", seq=seq, ts_ms=seq, command_id="r-000040", node=node, edge_id=edge, flight_level_ft=fl)


def test_halted_at_node_is_idle():
    s0 = initial_snapshot()
    s0 = s0.model_copy(update={"units": {**s0.units, "unit1": s0.units["unit1"].model_copy(update={"status": UnitStatus.MOVING, "active_route": ActiveRoute(command_id="r-1", waypoints=("A1", "A2"))})}})
    s, t, _ = reduce(s0, _halted(1, "A2", ""), 1.0)
    u = s.units["unit1"]
    assert (u.status, u.node, u.edge, u.active_route) == (UnitStatus.IDLE, "A2", None, None)
    assert [x.kind for x in t] == ["HALTED"] and s.locked_edges == {}


def test_halted_on_edge_is_faulted_without_lock():
    s, t, _ = reduce(initial_snapshot(), _halted(1, "B3", "B3_C3", fl=300), 1.0)
    u = s.units["unit1"]
    assert (u.status, u.edge, u.halted_edge, u.far_node, u.flight_level_ft) == (UnitStatus.FAULTED, "B3_C3", "B3_C3", "C3", 300)
    assert s.locked_edges == {}


def test_halted_while_faulted_stays_faulted():
    s, _, _ = _apply(
        initial_snapshot(),
        FaultObstacle(unit_id="unit1", seq=1, ts_ms=1, edge_id="A1_A2", node="A1", flight_level_ft=None, cause="TOF_OBSTACLE"),
        _halted(2, "A1", "A1_A2"),
    )
    u = s.units["unit1"]
    assert (u.status, u.halted_edge, u.far_node) == (UnitStatus.FAULTED, "A1_A2", "A2")


def test_halted_while_offline_or_awaiting_restore_is_log_only():
    for pre in (StatusOffline(unit_id="unit1", lwt=True), PositionLost(unit_id="unit1", seq=1, ts_ms=1)):
        s1, _, _ = reduce(initial_snapshot(), pre, 1.0)
        s2, t, log = reduce(s1, _halted(5, "A2", ""), 2.0)
        assert s2 is s1 and t == () and log[0].event == "HALTED_IGNORED"


def test_cmd_rejected_known_and_unknown():
    s0 = initial_snapshot()
    route = ActiveRoute(command_id="r-000009", waypoints=("A1", "A2"))
    s0 = s0.model_copy(update={"units": {**s0.units, "unit1": s0.units["unit1"].model_copy(update={"active_route": route})}})
    rej = CmdRejected(unit_id="unit1", seq=1, ts_ms=1, command_id="r-000009", reason="BUSY")
    s, t, _ = reduce(s0, rej, 1.0)
    assert s.units["unit1"].active_route is None
    assert [(x.kind, x.command_id) for x in t] == [("CMD_REJECTED", "r-000009")]
    # A command of an approved action that is not the active route still triggers.
    other = CmdRejected(unit_id="unit1", seq=2, ts_ms=2, command_id="r-000010", reason="NOT_FAULTED")
    _, t2, _ = reduce(s, other, 2.0, known_commands={"r-000010"})
    assert [x.kind for x in t2] == ["CMD_REJECTED"]
    # Unknown command ids are logged only.
    s3, t3, log3 = reduce(s, other, 2.0)
    assert t3 == () and log3[0].event == "CMD_REJECTED_UNKNOWN_COMMAND" and s3.units["unit1"].last_seq == 2


def test_aux_done_is_log_only():
    s, t, log = reduce(initial_snapshot(), AuxDone(unit_id="unit1", seq=1, ts_ms=1, command_id="r-1"), 1.0)
    assert t == () and log[0].event == "AUX_DONE" and s.units["unit1"].status is UnitStatus.IDLE


def test_sector_alert_creates_once_per_open_incident():
    a = SectorAlert(sector="D2", trigger="LONG", ts_ms=7)
    s1, t1, _ = reduce(initial_snapshot(), a, 3.0, run_id="r7", incident_seq=1)
    inc = s1.incidents["INC-r7-1"]
    assert (inc.status, inc.trigger, inc.created_at, inc.sector) == (IncidentStatus.OPEN, "LONG", 3.0, "D2")
    assert [(x.kind, x.incident_id) for x in t1] == [("NEW_INCIDENT", "INC-r7-1")]
    s2, t2, log2 = reduce(s1, SectorAlert(sector="D2", trigger="SHORT", ts_ms=8), 4.0, run_id="r7", incident_seq=2)
    assert s2 is s1 and t2 == () and log2[0].event == "DUPLICATE_ALERT"
    # A terminal Incident no longer blocks a new alert.
    done = inc.model_copy(update={"status": IncidentStatus.CANCELLED})
    s3 = s1.model_copy(update={"incidents": {"INC-r7-1": done}})
    s4, _, _ = reduce(s3, a, 5.0, run_id="r7")
    assert set(s4.incidents) == {"INC-r7-1", "INC-r7-2"}


def test_reducer_never_touches_halt_latch():
    s0 = initial_snapshot()
    s0 = s0.model_copy(update={"units": {**s0.units, "unit1": s0.units["unit1"].model_copy(update={"halt_latch": True})}})
    s, _, _ = _apply(
        s0,
        _tel(1, node="A2"),
        _halted(2, "A2", ""),
        StatusOffline(unit_id="unit1", lwt=True),
        _tel(0, node="A2"),
        PositionLost(unit_id="unit1", seq=1, ts_ms=1),
    )
    assert s.units["unit1"].halt_latch is True


def test_snapshot_round_trips_after_reduction():
    from core_engine.world_state.models import WorldSnapshot

    s, _, _ = _apply(
        initial_snapshot(),
        _tel(1, node="B2", edge="B2_C2", fl=150),
        FaultObstacle(unit_id="unit1", seq=2, ts_ms=2, edge_id="B2_C2", node="B2", flight_level_ft=150, cause="TOF_OBSTACLE"),
        SectorAlert(sector="D2", trigger="SHORT", ts_ms=3),
    )
    assert WorldSnapshot.from_json(s.to_json()) == s
