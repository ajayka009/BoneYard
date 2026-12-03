"""Unit tests for the built-in tools and system actions (task 6.3)."""

from __future__ import annotations

import pytest

from core_engine.actions.builtins import (
    BUILTIN_TOOL_NAMES,
    SYSTEM_ACTION_NAMES,
    builtin_registry,
)
from core_engine.actions.models import (
    HaltCommand,
    ProposedAction,
    ReasonCode,
    RecoverCommand,
    RouteCommand,
    SectorCommand,
    ToolCall,
)
from core_engine.actions.resolver import ActionResolver
from core_engine.gate import BasePolicyGate
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.models import LockReason, UnitStatus, initial_snapshot


def _resolver() -> ActionResolver:
    return ActionResolver(builtin_registry(), run_id="r1")


def _gate() -> BasePolicyGate:
    return BasePolicyGate(registry=builtin_registry())


def _call(tool: str, origin: str = "AGENT", **args) -> ToolCall:
    return ToolCall(call_id="c1", tool=tool, args=args, origin=origin)  # type: ignore[arg-type]


def _resolve(tool: str, snap=None, origin: str = "AGENT", **args) -> ProposedAction:
    snap = snap or initial_snapshot()
    action = _resolver().resolve(_call(tool, origin, **args), snap)
    assert isinstance(action, ProposedAction)
    return action


def test_registry_contents_and_visibility():
    reg = builtin_registry()
    assert reg.names() == BUILTIN_TOOL_NAMES + SYSTEM_ACTION_NAMES
    assert tuple(s.name for s in reg.agent_tools()) == BUILTIN_TOOL_NAMES
    assert all(reg.get(n).system for n in SYSTEM_ACTION_NAMES)  # type: ignore[union-attr]
    assert reg.unlocking_tools() == ()  # 3.9


def test_get_world_state_is_read_only_and_returns_snapshot_json():
    snap = initial_snapshot()
    before = snap.to_json()
    action = _resolve("get_world_state", snap)
    assert action.commands == ()
    assert _gate().validate_action(action, snap).approved
    spec = builtin_registry().get("get_world_state")
    assert spec is not None and spec.read_result is not None
    assert spec.read_result(action.parsed_args, snap) == before  # type: ignore[arg-type]
    draft = WorldDraft(snap, now=0.0)
    spec.apply_effects(draft, action)
    assert not draft.changed
    assert snap.to_json() == before


def test_dispatch_unit_routes_with_no_flight_level_and_hold():
    snap = initial_snapshot()
    action = _resolve("dispatch_unit", snap, unit_id="unit1", destination="D2")
    assert action.commands == (
        RouteCommand(
            unit_id="unit1",
            waypoints=("A1", "A2", "B2", "C2", "D2"),
            flight_level_ft=None,
            end_action="HOLD",
        ),
    )
    assert action.command_ids == ("r1-000001",)
    assert _gate().validate_action(action, snap).approved


def test_dispatch_unit_at_destination_is_single_waypoint():
    snap = initial_snapshot()
    action = _resolve("dispatch_unit", snap, unit_id="unit1", destination="A1")
    assert action.commands[0].waypoints == ("A1",)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "args",
    [
        {"unit_id": "unit1", "destination": "E9"},
        {"unit_id": "unit3", "destination": "D2"},
        {"unit_id": "unit1"},
    ],
)
def test_dispatch_unit_bad_arguments_rejected_invalid_action(args):
    snap = initial_snapshot()
    action = _resolve("dispatch_unit", snap, **args)
    assert action.commands == ()
    r = _gate().validate_action(action, snap)
    assert r.reason_code is ReasonCode.INVALID_ACTION


def test_lock_corridor_edge_locks_and_is_idempotent():
    snap = initial_snapshot()
    spec = builtin_registry().get("lock_corridor_edge")
    assert spec is not None
    action = _resolve("lock_corridor_edge", snap, edge_id="B2_C2")
    assert action.commands == ()
    assert _gate().validate_action(action, snap).approved

    draft = WorldDraft(snap, now=0.0)
    spec.apply_effects(draft, action)
    assert dict(draft.locked_edges) == {"B2_C2": LockReason.LOCK_CORRIDOR}

    # Already locked by FAULT_OBSTACLE: reason kept (3.8).
    locked = snap.model_copy(update={"locked_edges": {"B2_C2": LockReason.FAULT_OBSTACLE}})
    draft2 = WorldDraft(locked, now=0.0)
    spec.apply_effects(draft2, action)
    spec.apply_effects(draft2, action)
    assert dict(draft2.locked_edges) == {"B2_C2": LockReason.FAULT_OBSTACLE}
    assert not draft2.changed


def test_lock_corridor_edge_unknown_edge_rejected():
    snap = initial_snapshot()
    action = _resolve("lock_corridor_edge", snap, edge_id="A1_B2")
    r = _gate().validate_action(action, snap)
    assert r.reason_code is ReasonCode.INVALID_ACTION


@pytest.mark.parametrize(
    "tool,args,command",
    [
        ("__recover__", {"unit_id": "unit1"}, RecoverCommand(unit_id="unit1")),
        ("__halt__", {"unit_id": "unit2"}, HaltCommand(unit_id="unit2")),
        ("__sector_complete__", {"sector": "D2"}, SectorCommand(cmd="COMPLETE", sector="D2")),
        (
            "__pad_state__",
            {"pad": "A4", "state": "INBOUND"},
            SectorCommand(cmd="PAD_STATE", sector="A4", state="INBOUND"),
        ),
    ],
)
def test_system_actions_derive_their_command(tool, args, command):
    action = _resolve(tool, origin="SYSTEM", **args)
    assert action.commands == (command,)


@pytest.mark.parametrize("tool", SYSTEM_ACTION_NAMES)
def test_system_actions_rejected_from_agent(tool):
    args = {
        "__recover__": {"unit_id": "unit1"},
        "__halt__": {"unit_id": "unit1"},
        "__sector_complete__": {"sector": "D2"},
        "__pad_state__": {"pad": "A1", "state": "CLEAR"},
    }[tool]
    snap = initial_snapshot()
    action = _resolve(tool, snap, origin="AGENT", **args)
    assert action.commands == ()
    r = _gate().validate_action(action, snap)
    assert r.reason_code is ReasonCode.INVALID_ACTION


def test_halt_approved_whatever_the_unit_state():
    snap = initial_snapshot()
    u = snap.units["unit1"].model_copy(
        update={"status": UnitStatus.OFFLINE, "stale": True, "halt_latch": True, "battery_pct": 0}
    )
    snap = snap.model_copy(update={"units": {**snap.units, "unit1": u}})
    action = _resolve("__halt__", snap, origin="SYSTEM", unit_id="unit1")
    r = _gate().validate_action(action, snap)
    assert r.approved and r.reason_code is ReasonCode.APPROVED


def test_sector_commands_restricted_by_schema():
    snap = initial_snapshot()
    gate = _gate()
    for tool, args in [
        ("__sector_complete__", {"sector": "A1"}),
        ("__pad_state__", {"pad": "D2", "state": "CLEAR"}),
        ("__pad_state__", {"pad": "A1", "state": "LANDED"}),
    ]:
        action = _resolve(tool, snap, origin="SYSTEM", **args)
        assert action.commands == ()
        assert gate.validate_action(action, snap).reason_code is ReasonCode.INVALID_ACTION


def test_sector_complete_approved():
    snap = initial_snapshot()
    action = _resolve("__sector_complete__", snap, origin="SYSTEM", sector="D2")
    assert _gate().validate_action(action, snap).approved


def test_recover_rejected_for_idle_unit():
    snap = initial_snapshot()
    action = _resolve("__recover__", snap, origin="SYSTEM", unit_id="unit1")
    r = _gate().validate_action(action, snap)
    assert r.reason_code is ReasonCode.UNIT_UNAVAILABLE
