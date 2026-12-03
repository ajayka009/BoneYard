"""YardScriptedFallbackPolicy decision rules (task 18.4; Requirements 26.6, 26.9, 26.14, 5.5, 14.2,
14.4, 14.7, 14.8, 14.12, 15.5). Pure tests: each case builds a snapshot and calls the policy.
No LLM, no network, no devices (21.8). The end-to-end runs through the Foreman are in
test_foreman.py.
"""

from __future__ import annotations

import pytest
from core_engine.actions.builtins import SYSTEM_ACTION_NAMES
from core_engine.agent.fallback import ToolCallSpec
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    LockReason,
    RouteCompletion,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    initial_snapshot,
)
from core_engine.world_state.reducer import Trigger
from yard_dispatcher.fallback import HEAVY_MIN_BATTERY_PCT, YardScriptedFallbackPolicy, plan
from yard_dispatcher.state import (
    MANIFESTS_KEY,
    RESERVED_KEY,
    Manifest,
    ManifestsExtension,
    ManifestsState,
    ReservedEdgesExtension,
)

EXTENSIONS = (ManifestsExtension(), ReservedEdgesExtension())
INCIDENT = "INC-r1-1"
MANIFEST = "MAN-1"
D2_ROUTE_ID = "r1-000002"


def _unit(unit_id: str, **fields: object) -> UnitState:
    return UnitState(unit_id=unit_id, **fields)  # type: ignore[arg-type]


def _snapshot(
    *,
    units: tuple[UnitState, ...] = (),
    manifest: Manifest | None = None,
    incident_status: IncidentStatus = IncidentStatus.IN_PROGRESS,
    locked: dict[str, LockReason] | None = None,
) -> WorldSnapshot:
    snap = initial_snapshot(EXTENSIONS)
    unit_map = dict(snap.units)
    for unit in units:
        unit_map[unit.unit_id] = unit
    manifests = {} if manifest is None else {manifest.manifest_id: manifest}
    state = ManifestsState(manifests=manifests, next_seq=len(manifests) + 1)
    incidents = {
        INCIDENT: Incident(
            incident_id=INCIDENT,
            sector="D2",
            trigger="LONG",
            created_at=10.0,
            status=incident_status,
        )
    }
    return snap.model_copy(
        update={
            "units": unit_map,
            "incidents": incidents,
            "locked_edges": locked or {},
            "ext": {**snap.ext, MANIFESTS_KEY: state, RESERVED_KEY: snap.ext[RESERVED_KEY]},
        }
    )


def _manifest(**fields: object) -> Manifest:
    base: dict[str, object] = {"manifest_id": MANIFEST, "incident_id": INCIDENT, "cls": "HEAVY"}
    base.update(fields)
    return Manifest(**base)  # type: ignore[arg-type]


IDLE_AT_A1 = _unit("unit1", node="A1")
IDLE_AT_A4 = _unit("unit2", node="A4")


# --- assignment (14.2) and the first dispatch --------------------------------------------


def test_new_incident_assigns_first_idle_unit_then_dispatches_it_to_dock() -> None:
    snap = _snapshot(
        units=(IDLE_AT_A1, IDLE_AT_A4), manifest=_manifest(), incident_status=IncidentStatus.OPEN
    )
    assert plan(snap, ()) == [
        ToolCallSpec("assign_manifest", {"manifest_id": MANIFEST, "unit_id": "unit1"}),
        ToolCallSpec("dispatch_unit", {"unit_id": "unit1", "destination": "D2"}),
    ]


def test_heavy_manifest_skips_a_unit_below_the_heavy_battery_minimum() -> None:
    low = _unit("unit1", node="A1", battery_pct=HEAVY_MIN_BATTERY_PCT - 1)
    snap = _snapshot(units=(low, IDLE_AT_A4), manifest=_manifest(cls="HEAVY"))
    assert plan(snap, ())[0] == ToolCallSpec(
        "assign_manifest", {"manifest_id": MANIFEST, "unit_id": "unit2"}
    )


def test_standard_manifest_accepts_a_unit_at_the_outbound_minimum() -> None:
    low = _unit("unit1", node="A1", battery_pct=15)
    snap = _snapshot(units=(low, IDLE_AT_A4), manifest=_manifest(cls="STANDARD"))
    assert plan(snap, ())[0] == ToolCallSpec(
        "assign_manifest", {"manifest_id": MANIFEST, "unit_id": "unit1"}
    )


def test_moving_or_latched_or_stale_units_are_not_chosen_for_custody() -> None:
    moving = _unit("unit1", node="A1", status=UnitStatus.MOVING)
    latched = _unit("unit2", node="A4", halt_latch=True)
    assert plan(_snapshot(units=(moving, latched), manifest=_manifest()), ()) == []
    stale = _unit("unit2", node="A4", stale=True)
    assert plan(_snapshot(units=(moving, stale), manifest=_manifest()), ()) == []


def test_no_proposal_when_no_unit_can_take_the_manifest() -> None:
    faulted = _unit("unit1", node="A1", status=UnitStatus.FAULTED)
    offline = _unit("unit2", node="A4", status=UnitStatus.OFFLINE)
    assert plan(_snapshot(units=(faulted, offline), manifest=_manifest()), ()) == []


# --- custody handling after a failed Unit (14.4, 14.5) -----------------------------------


def test_faulted_custody_unit_locks_its_edge_and_hands_over_to_the_idle_unit() -> None:
    faulted = _unit(
        "unit1",
        node="B2",
        edge="B2_C2",
        status=UnitStatus.FAULTED,
        halted_edge="B2_C2",
        far_node="C2",
    )
    snap = _snapshot(
        units=(faulted, IDLE_AT_A4),
        manifest=_manifest(custody_unit="unit1", manifest_route_command="r1-000001"),
        locked={"B2_C2": LockReason.FAULT_OBSTACLE},
    )
    assert plan(snap, ()) == [
        ToolCallSpec("lock_corridor_edge", {"edge_id": "B2_C2"}),
        ToolCallSpec(
            "handoff_manifest", {"manifest_id": MANIFEST, "from_unit": "unit1", "to_unit": "unit2"}
        ),
    ]


@pytest.mark.parametrize(
    "failed",
    [
        _unit("unit1", node="A1", status=UnitStatus.OFFLINE),
        _unit("unit1", node="A1", halt_latch=True),
        _unit("unit1", node="A1", stale=True),
    ],
    ids=["offline", "halt-latched", "stale"],
)
def test_other_failure_causes_hand_over_without_a_lock(failed: UnitState) -> None:
    snap = _snapshot(units=(failed, IDLE_AT_A4), manifest=_manifest(custody_unit="unit1"))
    assert plan(snap, ()) == [
        ToolCallSpec(
            "handoff_manifest", {"manifest_id": MANIFEST, "from_unit": "unit1", "to_unit": "unit2"}
        )
    ]


def test_failed_custody_with_no_idle_target_proposes_nothing() -> None:
    offline = _unit("unit1", node="A1", status=UnitStatus.OFFLINE)
    busy = _unit("unit2", node="A4", status=UnitStatus.MOVING)
    assert (
        plan(_snapshot(units=(offline, busy), manifest=_manifest(custody_unit="unit1")), ()) == []
    )


# --- healthy custody: dispatch or complete (14.7, 14.8, 14.12) ----------------------------


def test_healthy_idle_custody_away_from_dock_is_dispatched_to_dock() -> None:
    snap = _snapshot(units=(IDLE_AT_A1,), manifest=_manifest(custody_unit="unit1"))
    assert plan(snap, ()) == [
        ToolCallSpec("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    ]


def test_custody_at_dock_without_a_matching_completion_gets_a_single_waypoint_route() -> None:
    at_dock = _unit("unit1", node="D2")
    snap = _snapshot(units=(at_dock,), manifest=_manifest(custody_unit="unit1"))
    assert plan(snap, ()) == [
        ToolCallSpec("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    ]


def test_matching_route_completion_at_dock_completes_the_delivery() -> None:
    at_dock = _unit(
        "unit2",
        node="D2",
        last_route_complete=RouteCompletion(command_id=D2_ROUTE_ID, node="D2"),
    )
    snap = _snapshot(
        units=(IDLE_AT_A1, at_dock),
        manifest=_manifest(custody_unit="unit2", manifest_route_command=D2_ROUTE_ID),
    )
    assert plan(snap, ()) == [ToolCallSpec("complete_dock_delivery", {"zone_id": "D2"})]


def test_completion_for_another_command_does_not_complete_the_delivery() -> None:
    at_dock = _unit(
        "unit2",
        node="D2",
        last_route_complete=RouteCompletion(command_id="r1-000009", node="D2"),
    )
    snap = _snapshot(
        units=(at_dock,),
        manifest=_manifest(custody_unit="unit2", manifest_route_command=D2_ROUTE_ID),
    )
    assert plan(snap, ()) == [
        ToolCallSpec("dispatch_unit", {"unit_id": "unit2", "destination": "D2"})
    ]


@pytest.mark.parametrize("status", [UnitStatus.MOVING, UnitStatus.AWAITING_RESTORE])
def test_custody_that_is_moving_or_awaiting_restore_is_left_alone(status: UnitStatus) -> None:
    unit = _unit("unit1", node="A2", status=status)
    assert plan(_snapshot(units=(unit,), manifest=_manifest(custody_unit="unit1")), ()) == []


# --- scope and guards ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "incident_status", [IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT]
)
def test_stuck_incidents_are_left_to_the_operator(incident_status: IncidentStatus) -> None:
    snap = _snapshot(units=(IDLE_AT_A1,), manifest=_manifest(), incident_status=incident_status)
    assert plan(snap, ()) == []


def test_no_undelivered_manifest_means_no_proposal() -> None:
    assert plan(_snapshot(units=(IDLE_AT_A1,), manifest=None), ()) == []
    delivered = _manifest(custody_unit="unit1", delivered=True)
    assert plan(_snapshot(units=(IDLE_AT_A1,), manifest=delivered), ()) == []


def test_one_batch_per_cycle_so_later_rounds_propose_nothing() -> None:
    snap = _snapshot(units=(IDLE_AT_A1, IDLE_AT_A4), manifest=_manifest())
    assert plan(snap, ()) != []
    # The results argument is non-empty on the next round; any tool result ends the cycle.
    assert plan(snap, (object(),)) == []  # type: ignore[arg-type]


def test_identical_inputs_give_identical_proposals() -> None:
    snap = _snapshot(units=(IDLE_AT_A1, IDLE_AT_A4), manifest=_manifest())
    assert plan(snap, ()) == plan(snap, ())
    policy = YardScriptedFallbackPolicy()
    trigger = _trigger()
    assert policy.propose(trigger, snap, ()) == policy.propose(trigger, snap, ())


def test_proposals_never_name_a_system_action_or_an_unknown_tool() -> None:
    allowed = {
        "assign_manifest",
        "handoff_manifest",
        "complete_dock_delivery",
        "dispatch_unit",
        "lock_corridor_edge",
    }
    faulted = _unit(
        "unit1",
        node="B2",
        edge="B2_C2",
        status=UnitStatus.FAULTED,
        halted_edge="B2_C2",
        far_node="C2",
    )
    snapshots = [
        _snapshot(units=(IDLE_AT_A1, IDLE_AT_A4), manifest=_manifest()),
        _snapshot(units=(faulted, IDLE_AT_A4), manifest=_manifest(custody_unit="unit1")),
        _snapshot(
            units=(
                _unit(
                    "unit2",
                    node="D2",
                    last_route_complete=RouteCompletion(command_id=D2_ROUTE_ID, node="D2"),
                ),
            ),
            manifest=_manifest(custody_unit="unit2", manifest_route_command=D2_ROUTE_ID),
        ),
    ]
    names = {spec.tool for snap in snapshots for spec in plan(snap, ())}
    assert names and names <= allowed
    assert not names & set(SYSTEM_ACTION_NAMES)


def _trigger() -> Trigger:
    return Trigger("NEW_INCIDENT", 10.0, incident_id=INCIDENT)
