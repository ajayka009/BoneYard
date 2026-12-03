"""Unit tests for the World_State_Graph gated action transactions (task 6.4).

`ApplyApprovedAction` validates against the current snapshot and applies the tool's effects in
one transaction; the compensation mutations call `ToolSpec.compensate` in one commit.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from boneyard_testkit.fake_clock import FakeClock
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ProposedAction, ReasonCode, ToolCall
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import ToolRegistry
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.graph import (
    ApplyApprovedAction,
    CompensateCmdRejected,
    CompensateHaltLatched,
    CompensatePublishFailure,
    Compensation,
    Reset,
    WorldStateGraph,
)
from core_engine.world_state.models import LockReason


class _Calls:
    def __init__(self) -> None:
        self.effects: list[str] = []
        self.compensations: list[Compensation] = []


def _registry(calls: _Calls, *, fail_effect: bool = False) -> ToolRegistry:
    """Built-in registry whose `dispatch_unit` records effects and compensations."""
    reg = builtin_registry()
    base = reg.get("dispatch_unit")
    assert base is not None

    def effects(draft: WorldDraft, action: ProposedAction) -> None:
        calls.effects.append(action.action_id)
        draft.lock_edge("D3_D4", LockReason.LOCK_CORRIDOR)  # visible marker of the effect
        if fail_effect:
            raise RuntimeError("boom")

    def compensate(draft: WorldDraft, action: ProposedAction, before: Any) -> None:
        assert isinstance(before, Compensation)
        calls.compensations.append(before)

    out = ToolRegistry()
    for spec in reg:
        if spec.name == "dispatch_unit":
            spec = dataclasses.replace(spec, apply_effects=effects, compensate=compensate)
        out.register(spec)
    return out


def _setup(calls: _Calls, **kw: Any) -> tuple[WorldStateGraph, ActionResolver, BasePolicyGate]:
    reg = _registry(calls, **kw)
    clock = FakeClock()
    graph = WorldStateGraph(clock, tools=reg, run_id="r1")
    return graph, ActionResolver(reg, run_id="r1"), BasePolicyGate(clock=clock, registry=reg)


def _dispatch(resolver: ActionResolver, graph: WorldStateGraph, dest: str = "D2") -> ProposedAction:
    a = resolver.resolve(
        ToolCall(call_id="c", tool="dispatch_unit", args={"unit_id": "unit1", "destination": dest}),
        graph.current(),
    )
    assert isinstance(a, ProposedAction)
    return a


async def test_approved_action_applies_effects_and_active_route_in_one_commit() -> None:
    calls = _Calls()
    graph, resolver, gate = _setup(calls)
    action = _dispatch(resolver, graph)
    with graph.subscribe_changes() as changes:
        r = await graph.submit(ApplyApprovedAction(action, gate))
        assert changes.pending() == 1
    assert r.committed and r.version == 1
    assert r.validation is not None and r.validation.approved
    assert r.validation.action_digest == action.digest()
    route = r.snapshot.units["unit1"].active_route
    assert route is not None
    assert (route.command_id, route.waypoints) == (action.command_ids[0], ("A1", "A2", "B2", "C2", "D2"))
    assert (route.flight_level_ft, route.end_action) == (None, "HOLD")
    assert r.snapshot.locked_edges == {"D3_D4": LockReason.LOCK_CORRIDOR}
    assert calls.effects == [action.action_id]
    await graph.aclose()


async def test_validation_uses_the_current_snapshot() -> None:
    calls = _Calls()
    graph, resolver, gate = _setup(calls)
    action = _dispatch(resolver, graph)  # resolved against version 0
    lock = resolver.resolve(
        ToolCall(call_id="l", tool="lock_corridor_edge", args={"edge_id": "B2_C2"}), graph.current()
    )
    assert isinstance(lock, ProposedAction)
    r1 = await graph.submit(ApplyApprovedAction(lock, gate))
    assert r1.committed and r1.snapshot.locked_edges == {"B2_C2": LockReason.LOCK_CORRIDOR}
    r2 = await graph.submit(ApplyApprovedAction(action, gate))
    assert not r2.committed and r2.error is None
    assert r2.validation is not None and r2.validation.reason_code is ReasonCode.EDGE_LOCKED
    assert graph.current().version == 1 and calls.effects == []
    await graph.aclose()


async def test_effect_exception_aborts_and_becomes_gate_error() -> None:
    calls = _Calls()
    graph, resolver, gate = _setup(calls, fail_effect=True)
    action = _dispatch(resolver, graph)
    r = await graph.submit(ApplyApprovedAction(action, gate))
    assert not r.committed
    assert r.validation is not None and not r.validation.approved
    assert r.validation.reason_code is ReasonCode.GATE_ERROR
    snap = graph.current()
    assert snap.version == 0 and snap.locked_edges == {} and snap.units["unit1"].active_route is None
    # Nothing to compensate for an aborted approval.
    assert not (await graph.submit(CompensatePublishFailure(action.action_id))).ok
    await graph.aclose()


async def test_same_action_is_applied_at_most_once() -> None:
    calls = _Calls()
    graph, resolver, gate = _setup(calls)
    action = _dispatch(resolver, graph)
    assert (await graph.submit(ApplyApprovedAction(action, gate))).committed
    r = await graph.submit(ApplyApprovedAction(action, gate))
    assert not r.committed and r.validation is not None
    assert r.validation.reason_code is ReasonCode.GATE_ERROR
    assert calls.effects == [action.action_id]
    await graph.aclose()


async def test_unregistered_tool_in_graph_fails_closed() -> None:
    calls = _Calls()
    reg = _registry(calls)
    clock = FakeClock()
    graph = WorldStateGraph(clock)  # no tool registry
    action = ActionResolver(reg, run_id="r1").resolve(
        ToolCall(call_id="c", tool="dispatch_unit", args={"unit_id": "unit1", "destination": "A2"}),
        graph.current(),
    )
    assert isinstance(action, ProposedAction)
    r = await graph.submit(ApplyApprovedAction(action, BasePolicyGate(clock=clock, registry=reg)))
    assert not r.committed and r.validation is not None
    assert r.validation.reason_code is ReasonCode.GATE_ERROR
    await graph.aclose()


@pytest.mark.parametrize(
    ("make", "cause"),
    [
        (lambda a: CompensatePublishFailure(a.action_id), "PUBLISH_FAILED"),
        (lambda a: CompensateHaltLatched(a.action_id), "HALT_LATCHED"),
        (lambda a: CompensateCmdRejected("unit1", a.command_ids[0]), "CMD_REJECTED"),
    ],
)
async def test_compensation_calls_hook_and_clears_active_route(make: Any, cause: str) -> None:
    calls = _Calls()
    graph, resolver, gate = _setup(calls)
    action = _dispatch(resolver, graph)
    before = graph.current()
    approved = await graph.submit(ApplyApprovedAction(action, gate))
    assert action.command_ids[0] in graph.approved_command_ids
    r = await graph.submit(make(action))
    assert r.ok and r.committed and r.version == 2
    assert r.snapshot.units["unit1"].active_route is None
    [comp] = calls.compensations
    assert comp.cause == cause
    assert comp.before == before and comp.approved == approved.snapshot
    if cause == "CMD_REJECTED":
        assert (comp.command_id, comp.unit_id) == (action.command_ids[0], "unit1")
    # A second compensation for the same approval is refused and changes nothing.
    again = await graph.submit(make(action))
    assert not again.ok and not again.committed and len(calls.compensations) == 1
    await graph.aclose()


async def test_cmd_rejected_for_another_unit_is_refused() -> None:
    calls = _Calls()
    graph, resolver, gate = _setup(calls)
    action = _dispatch(resolver, graph)
    await graph.submit(ApplyApprovedAction(action, gate))
    r = await graph.submit(CompensateCmdRejected("unit2", action.command_ids[0]))
    assert not r.ok and not r.committed and calls.compensations == []
    assert (await graph.submit(CompensateCmdRejected("unit1", "r1-999999"))).error is not None
    await graph.aclose()


async def test_reset_forgets_approvals() -> None:
    calls = _Calls()
    graph, resolver, gate = _setup(calls)
    action = _dispatch(resolver, graph)
    await graph.submit(ApplyApprovedAction(action, gate))
    await graph.submit(Reset())
    assert graph.approved_command_ids == frozenset()
    assert not (await graph.submit(CompensatePublishFailure(action.action_id))).ok
    assert calls.compensations == []
    await graph.aclose()
