"""Unit tests for the snapshot models and shared predicates (task 4.1).

The snapshot round-trip property (Property 3) is task 4.6.
"""

from __future__ import annotations

from typing import ClassVar

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from core_engine.world_state.models import (
    TERMINAL,
    Cancellation,
    Incident,
    IncidentStatus,
    LockReason,
    RecoveryCause,
    RecoveryPending,
    RouteCompletion,
    StreakEntry,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    WorldStateExtension,
    initial_snapshot,
)
from core_engine.world_state.predicates import (
    airborne,
    available,
    edge_conflict,
    is_open,
    occupied,
    route_elements,
    vertical_conflict,
)


class _CounterState(BaseModel):
    model_config = ConfigDict(frozen=True)
    count: int = 0
    tags: frozenset[str] = frozenset()


class _CounterExt(WorldStateExtension):
    key: ClassVar[str] = "test.counter"
    state_model: ClassVar[type[BaseModel]] = _CounterState

    def initial(self) -> BaseModel:
        return _CounterState()


def _unit(**kw) -> UnitState:
    return UnitState(**{"unit_id": "unit2", "node": "A4", **kw})


def _snap(other: UnitState) -> WorldSnapshot:
    return WorldSnapshot(units={"unit1": UnitState(unit_id="unit1", node="A1"), "unit2": other})


# --- initial snapshot (1.1, 1.14) --------------------------------------------


def test_initial_snapshot_matches_requirement_1_1() -> None:
    s = initial_snapshot([_CounterExt()])
    assert s.version == 0
    assert s.units["unit1"].node == "A1" and s.units["unit2"].node == "A4"
    for u in s.units.values():
        assert u.status is UnitStatus.IDLE
        assert u.battery_pct == 100
        assert u.flight_level_ft is None
        assert u.edge is None
        assert not u.stale and not u.halt_latch
        assert u.recovery_pending is None
    assert s.locked_edges == {} and s.incidents == {}
    assert s.ext == {"test.counter": _CounterState()}


def test_duplicate_extension_keys_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        initial_snapshot([_CounterExt(), _CounterExt()])


def test_models_are_frozen_and_forbid_unknown_fields() -> None:
    u = _unit()
    with pytest.raises(ValidationError):
        u.node = "B1"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        UnitState(unit_id="unit1", node="A1", bogus=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        UnitState(unit_id="unit3", node="A1")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        UnitState(unit_id="unit1", node="E1")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Cancellation(reason="", session="s", at=0.0)


# --- JSON round trip (2.9) ---------------------------------------------------


def test_snapshot_json_round_trip_with_rich_state() -> None:
    s = WorldSnapshot(
        version=7,
        units={
            "unit1": UnitState(
                unit_id="unit1",
                node="B2",
                edge="B2_C2",
                status=UnitStatus.FAULTED,
                stale=True,
                battery_pct=14,
                flight_level_ft=150,
                last_seq=42,
                last_telemetry_at=12.5,
                halted_edge="B2_C2",
                far_node="C2",
                last_route_complete=RouteCompletion(command_id="r1-000001", node="A1"),
                halt_latch=True,
                recovery_pending=RecoveryPending(
                    far_node="C2",
                    blocking_unit="unit2",
                    blocking_status=UnitStatus.OFFLINE,
                    causes=frozenset({RecoveryCause.BLOCKED_FAR_NODE, RecoveryCause.HALT_LATCHED}),
                    since=3.25,
                ),
                last_recover_rejection="r1-000009",
            ),
            "unit2": UnitState(unit_id="unit2", node="C2", status=UnitStatus.OFFLINE),
        },
        locked_edges={"B2_C2": LockReason.FAULT_OBSTACLE, "A1_A2": LockReason.TFR},
        incidents={
            "INC-r1-1": Incident(
                incident_id="INC-r1-1",
                sector="D2",
                trigger="LONG",
                created_at=1.0,
                status=IncidentStatus.CANCELLED,
                streak_log=(
                    StreakEntry(kind="APPROVAL", action_id="a1", answered=True, at=2.0),
                    StreakEntry(kind="REJECTION", at=2.5),
                ),
                cancellation=Cancellation(reason="dock blocked", session="s1", at=9.0),
            )
        },
        ext={"test.counter": _CounterState(count=3, tags=frozenset({"x", "y"}))},
    )
    back = WorldSnapshot.from_json(s.to_json(), {"test.counter": _CounterState})
    assert back == s
    assert isinstance(back.ext["test.counter"], _CounterState)
    assert back.to_json() == s.to_json()


def test_from_json_refuses_unknown_extension_keys() -> None:
    s = initial_snapshot([_CounterExt()])
    with pytest.raises(ValueError, match="test.counter"):
        WorldSnapshot.from_json(s.to_json())


# --- predicates ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        ({}, True),
        ({"status": UnitStatus.MOVING}, True),
        ({"status": UnitStatus.FAULTED}, False),
        ({"status": UnitStatus.OFFLINE}, False),
        ({"status": UnitStatus.AWAITING_RESTORE}, False),
        ({"stale": True}, False),
        ({"halt_latch": True}, False),
    ],
)
def test_available(kw: dict, expected: bool) -> None:
    assert available(_unit(**kw)) is expected


def test_airborne() -> None:
    assert not airborne(_unit())
    assert airborne(_unit(flight_level_ft=0))


def test_occupied_is_edge_when_on_edge_else_node() -> None:
    assert occupied(_unit(node="B2", edge="B2_C2")) == {"B2_C2"}
    assert occupied(_unit(node="B2")) == {"B2"}
    assert occupied(_unit(node="A2", status=UnitStatus.OFFLINE)) == {"A2"}


def test_vertical_conflict() -> None:
    assert vertical_conflict(None, 150, 0)
    assert vertical_conflict(150, None, 1000)
    assert vertical_conflict(150, 150, 0)
    assert not vertical_conflict(150, 300, 0)
    assert vertical_conflict(150, 300, 150)
    assert not vertical_conflict(150, 300, 149)


def test_route_elements() -> None:
    assert route_elements(["A1", "A2", "B2"]) == {"A1", "A2", "B2", "A1_A2", "A2_B2"}
    assert route_elements(["D2"]) == {"D2"}
    assert route_elements(["A1", "C3"]) == {"A1", "C3"}  # non-adjacent pair adds no Edge


def test_edge_conflict_bypass_passes_unit_halted_on_edge() -> None:
    # unit2 halted on B2_C2 occupies only the Edge, so a Route through C2 is free (design note).
    s = _snap(_unit(node="B2", edge="B2_C2", status=UnitStatus.FAULTED))
    assert not edge_conflict("unit1", ["A1", "A2", "B2"], None, s, 0)
    assert not edge_conflict("unit1", ["C3", "C2", "D2"], None, s, 0)
    assert edge_conflict("unit1", ["B2", "C2"], None, s, 0)


def test_edge_conflict_is_altitude_aware() -> None:
    s = _snap(_unit(node="D2", flight_level_ft=300))
    assert not edge_conflict("unit1", ["C2", "D2"], 150, s, 0)
    assert edge_conflict("unit1", ["C2", "D2"], 300, s, 0)
    assert edge_conflict("unit1", ["C2", "D2"], None, s, 0)  # ground command conflicts
    assert edge_conflict("unit1", ["C2", "D2"], 150, s, 150)


def test_edge_conflict_ignores_commanded_unit() -> None:
    s = _snap(_unit())
    assert not edge_conflict("unit2", ["A4", "A3"], None, s, 0)


def test_is_open() -> None:
    for status in IncidentStatus:
        i = Incident(incident_id="i", sector="D2", trigger="SHORT", created_at=0.0, status=status)
        assert is_open(i) is (status not in TERMINAL)
    assert TERMINAL == {IncidentStatus.COMPLETE, IncidentStatus.CANCELLED}
