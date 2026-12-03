"""Unit tests for the action models, ToolRegistry, and ActionResolver (task 6.1).

The tools here are local test tools; the real built-ins arrive in task 6.3.
"""

from __future__ import annotations

from typing import Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core_engine.actions.models import (
    HaltCommand,
    ProposedAction,
    ReasonCode,
    RouteCommand,
    SectorCommand,
    ToolCall,
    ValidationResult,
)
from core_engine.actions.resolver import ActionResolver, NoRoute
from core_engine.actions.tools import DuplicateToolError, RoutingKind, ToolRegistry, ToolSpec
from core_engine.grid import NodeName, UnitId
from core_engine.world_state.models import LockReason, initial_snapshot


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DispatchArgs(_Args):
    unit_id: UnitId
    destination: NodeName


class FlyArgs(_Args):
    unit_id: UnitId
    flight_level_ft: Literal[150, 300]
    route: tuple[NodeName, ...] = Field(min_length=1, max_length=16)


class UnitArgs(_Args):
    unit_id: UnitId


DISPATCH = ToolSpec(
    name="go",
    args_model=DispatchArgs,
    routing=RoutingKind.PATH_PLANNER,
    derive_commands=lambda a, s, r: [r.planned(a.unit_id, a.destination)],
)
FLY_HIGH = ToolSpec(
    name="go_high",
    args_model=DispatchArgs,
    routing=RoutingKind.PATH_PLANNER,
    derive_commands=lambda a, s, r: [r.planned(a.unit_id, a.destination, 300, "LAND")],
)
SORTIE = ToolSpec(
    name="sortie",
    args_model=FlyArgs,
    routing=RoutingKind.SUPPLIED,
    derive_commands=lambda a, s, r: [r.supplied(a.unit_id, a.route, a.flight_level_ft)],
)
HALT = ToolSpec(
    name="__halt__",
    args_model=UnitArgs,
    system=True,
    derive_commands=lambda a, s, r: [HaltCommand(unit_id=a.unit_id)],
)


def _resolver(**kw) -> ActionResolver:
    ids = iter(f"act{i}" for i in range(1000))
    return ActionResolver(
        ToolRegistry([DISPATCH, FLY_HIGH, SORTIE, HALT]),
        run_id="r7f3a91c2",
        action_id_factory=lambda: next(ids),
        **kw,
    )


def _call(tool: str, origin="AGENT", **args) -> ToolCall:
    return ToolCall(call_id="c1", tool=tool, args=args, origin=origin)


def _with_unit(snap, unit_id, **changes):
    units = dict(snap.units)
    units[unit_id] = units[unit_id].model_copy(update=changes)
    return snap.model_copy(update={"units": units})


# --- resolver ----------------------------------------------------------------


def test_path_planner_route_and_command_ids():
    r = _resolver()
    a = r.resolve(_call("go", unit_id="unit1", destination="D2"), initial_snapshot(), incident_id="INC-1")
    assert isinstance(a, ProposedAction)
    assert a.commands == (
        RouteCommand(unit_id="unit1", waypoints=("A1", "A2", "B2", "C2", "D2")),
    )
    assert a.command_ids == ("r7f3a91c2-000001",)
    assert a.incident_id == "INC-1" and a.call_id == "c1"
    b = r.resolve(_call("go", unit_id="unit2", destination="D2"), initial_snapshot())
    assert b.command_ids == ("r7f3a91c2-000002",)


def test_route_avoids_locked_edge_and_occupied_elements():
    snap = initial_snapshot().model_copy(update={"locked_edges": {"B2_C2": LockReason.FAULT_OBSTACLE}})
    snap = _with_unit(snap, "unit1", node="B2", edge="B2_C2")
    a = _resolver().resolve(_call("go", unit_id="unit2", destination="D2"), snap)
    assert a.commands[0].waypoints == ("A4", "A3", "B3", "C3", "C2", "D2")


def test_commanded_flight_level_drives_exclusions():
    # unit2 at A2 at FL150; unit1 flying at 300 is not in Vertical_Conflict (band 0) ...
    snap = _with_unit(initial_snapshot(), "unit2", node="A2", flight_level_ft=150)
    high = _resolver().resolve(_call("go_high", unit_id="unit1", destination="D2"), snap)
    assert high.commands[0].waypoints == ("A1", "A2", "B2", "C2", "D2")
    assert (high.commands[0].flight_level_ft, high.commands[0].end_action) == (300, "LAND")
    # ... but a ground Route must avoid A2, and so must 300 with a band of 150.
    ground = _resolver().resolve(_call("go", unit_id="unit1", destination="D2"), snap)
    assert "A2" not in ground.commands[0].waypoints
    banded = _resolver(vertical_conflict_band_ft=150).resolve(
        _call("go_high", unit_id="unit1", destination="D2"), snap
    )
    assert "A2" not in banded.commands[0].waypoints


def test_no_route_names_start_and_destination():
    snap = initial_snapshot().model_copy(
        update={"locked_edges": {"A1_A2": LockReason.TFR, "A1_B1": LockReason.TFR}}
    )
    r = _resolver()
    result = r.resolve(_call("go", unit_id="unit1", destination="D2"), snap)
    assert isinstance(result, NoRoute)
    assert result.reason_code is ReasonCode.NO_ROUTE
    assert "A1" in result.message and "D2" in result.message
    # no command id consumed by a NO_ROUTE result
    nxt = r.resolve(_call("go", unit_id="unit2", destination="D2"), snap)
    assert nxt.command_ids == ("r7f3a91c2-000001",)


def test_single_node_route_when_already_at_destination():
    a = _resolver().resolve(_call("go", unit_id="unit1", destination="A1"), initial_snapshot())
    assert a.commands[0].waypoints == ("A1",)


def test_supplied_route_copied_verbatim():
    route = ["A1", "C3", "D2"]  # non-adjacent: the gate, not the resolver, rejects it
    a = _resolver().resolve(
        _call("sortie", unit_id="unit1", flight_level_ft=150, route=route), initial_snapshot()
    )
    assert a.commands == (
        RouteCommand(unit_id="unit1", waypoints=tuple(route), flight_level_ft=150),
    )


@pytest.mark.parametrize(
    "call",
    [
        _call("nope", unit_id="unit1"),
        _call("go", unit_id="unit3", destination="D2"),
        _call("go", unit_id="unit1", destination="E9"),
        _call("go", unit_id="unit1"),
        _call("go", unit_id="unit1", destination="D2", extra=1),
        _call("sortie", unit_id="unit1", flight_level_ft="150", route=["A1"]),
        _call("sortie", unit_id="unit1", flight_level_ft=200, route=["A1"]),
        _call("__halt__", unit_id="unit1"),  # system action without origin=SYSTEM
    ],
)
def test_invalid_calls_derive_no_commands(call):
    a = _resolver().resolve(call, initial_snapshot())
    assert isinstance(a, ProposedAction)
    assert a.parsed_args is None and a.commands == () and a.command_ids == ()
    assert a.tool == call.tool and dict(a.args) == dict(call.args)


def test_unit_absent_from_snapshot_derives_no_commands():
    snap = initial_snapshot()
    snap = snap.model_copy(update={"units": {"unit2": snap.units["unit2"]}})
    a = _resolver().resolve(_call("go", unit_id="unit1", destination="D2"), snap)
    assert isinstance(a, ProposedAction) and a.parsed_args is not None and a.commands == ()


def test_system_action_with_system_origin():
    a = _resolver().resolve(_call("__halt__", origin="SYSTEM", unit_id="unit2"), initial_snapshot(), session="s1")
    assert a.commands == (HaltCommand(unit_id="unit2"),) and a.origin == "SYSTEM"
    assert a.session == "s1"


def test_resolver_does_not_change_snapshot():
    snap = initial_snapshot()
    before = snap.to_json()
    _resolver().resolve(_call("go", unit_id="unit1", destination="D2"), snap)
    assert snap.to_json() == before


def test_resolver_rejects_bad_run_id():
    with pytest.raises(ValueError):
        ActionResolver(ToolRegistry(), run_id="bad id")


# --- models ------------------------------------------------------------------


def _action(**kw) -> ProposedAction:
    base = dict(
        action_id="a1",
        tool="go",
        args={"unit_id": "unit1", "destination": "D2"},
        commands=(RouteCommand(unit_id="unit1", waypoints=("A1", "A2")),),
        command_ids=("r-000001",),
    )
    return ProposedAction(**{**base, **kw})


def test_digest_is_stable_and_covers_tool_args_commands_and_ids():
    a = _action()
    assert a.digest() == _action().digest()
    assert a.digest() == _action(args={"destination": "D2", "unit_id": "unit1"}).digest()
    assert a.digest() == _action(action_id="other", incident_id="INC-9").digest()
    for changed in (
        _action(tool="go2"),
        _action(args={"unit_id": "unit2", "destination": "D2"}),
        _action(commands=(RouteCommand(unit_id="unit1", waypoints=("A1", "B1")),)),
        _action(command_ids=("r-000002",)),
    ):
        assert changed.digest() != a.digest()


def test_command_ids_match_commands():
    with pytest.raises(ValidationError):
        _action(command_ids=())
    with pytest.raises(ValidationError):
        _action(
            commands=(HaltCommand(unit_id="unit1"), HaltCommand(unit_id="unit2")),
            command_ids=("x", "x"),
        )


def test_command_union_round_trips():
    a = _action(
        commands=(SectorCommand(cmd="PAD_STATE", sector="A1", state="INBOUND"), HaltCommand(unit_id="unit1")),
        command_ids=("r-1", "r-2"),
    )
    again = ProposedAction.model_validate(a.model_dump(mode="json"))
    assert again.commands == a.commands


def test_validation_result_code_matches_approval():
    ok = ValidationResult(approved=True, reason_code="APPROVED", message="ok", action_id="a", action_digest="d")
    assert ok.reason_code is ReasonCode.APPROVED
    with pytest.raises(ValidationError):
        ValidationResult(approved=True, reason_code="EDGE_LOCKED", message="x", action_id="a", action_digest="d")
    with pytest.raises(ValidationError):
        ValidationResult(approved=False, reason_code="APPROVED", message="x", action_id="a", action_digest="d")
    with pytest.raises(ValidationError):
        ValidationResult(approved=False, reason_code="EDGE_LOCKED", message="", action_id="a", action_digest="d")


def test_reason_codes_cover_design_table():
    expected = {
        "APPROVED", "INVALID_ACTION", "HALT_LATCHED", "UNIT_UNAVAILABLE", "BATTERY_LOW",
        "EDGE_LOCKED", "EDGE_CONFLICT", "GATE_ERROR", "NO_ROUTE", "ALREADY_ASSIGNED",
        "HANDOFF_NOT_PERMITTED", "NOT_AT_DOCK", "BLOCK_RESERVED", "BATTERY_HEAVY_MIN",
        "ROUTE_INVALID", "FLIGHT_PLAN_REQUIRED", "ALTITUDE_CONFLICT", "TFR_ACTIVE", "BINGO_FUEL",
        "RELIEF_NOT_ON_STATION", "UNGATED_ACTION", "PUBLISH_FAILED", "SIM_DISABLED",
        "UNAUTHORIZED", "NOT_ALLOWED", "BAD_ARGUMENT", "RATE_LIMITED", "ACCEPTED", "LLM_ERROR",
        "LLM_TIMEOUT", "TOKEN_CAP", "BUDGET_EXHAUSTED", "NO_LLM_CONFIGURED", "RECOVERY_BLOCKED",
        "RECOVERY_TIMEOUT", "UNIT_RELEASED",
    }
    assert {c.value for c in ReasonCode} == expected


# --- registry ----------------------------------------------------------------


def test_registry_duplicate_names_the_tool():
    reg = ToolRegistry([DISPATCH])
    with pytest.raises(DuplicateToolError, match="'go'"):
        reg.register(ToolSpec(name="go", args_model=UnitArgs))


def test_registry_hides_system_tools_and_lists_unlockers():
    reg = ToolRegistry([DISPATCH, HALT, ToolSpec(name="unlock", args_model=UnitArgs, unlocks_edges=True)])
    assert [s.name for s in reg.agent_tools()] == ["go", "unlock"]
    assert reg.unlocking_tools() == ("unlock",)
    assert "__halt__" in reg and reg.names() == ("go", "__halt__", "unlock")
