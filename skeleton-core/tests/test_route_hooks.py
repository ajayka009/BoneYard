"""Route-level extension hooks: `on_route_approved` and `on_route_compensated`.

A built-in Route tool such as `dispatch_unit` cannot be re-registered by an app, so apps attach
route-level state through these hooks (Requirements 15.2, 14.10). They run once per `ROUTE` command
of an approved action, and never for other commands.
"""

from __future__ import annotations

from boneyard_testkit.fake_clock import FakeClock
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ProposedAction, RouteCommand, ToolCall
from core_engine.actions.resolver import ActionResolver
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.graph import (
    ApplyApprovedAction,
    CompensatePublishFailure,
    Compensation,
    WorldStateGraph,
)
from core_engine.world_state.models import WorldSnapshot, WorldStateExtension
from pydantic import BaseModel, ConfigDict

KEY = "test.routes"


class _Log(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    approved: tuple[tuple[str, str], ...] = ()  # (command_id, unit_id)
    compensated: tuple[tuple[str, str, str], ...] = ()  # (cause, command_id, unit_id)


class _Recorder(WorldStateExtension):
    key = KEY
    state_model = _Log

    def initial(self) -> _Log:
        return _Log()

    def on_route_approved(self, draft: WorldDraft, command_id: str, command: RouteCommand) -> None:
        state = draft.ext(KEY)
        assert isinstance(state, _Log)
        approved = (*state.approved, (command_id, command.unit_id))
        draft.set_ext(KEY, state.model_copy(update={"approved": approved}))

    def on_route_compensated(
        self,
        draft: WorldDraft,
        command_id: str,
        command: RouteCommand,
        compensation: Compensation,
    ) -> None:
        state = draft.ext(KEY)
        assert isinstance(state, _Log)
        row = (compensation.cause, command_id, command.unit_id)
        draft.set_ext(KEY, state.model_copy(update={"compensated": (*state.compensated, row)}))


def _log(snapshot: WorldSnapshot) -> _Log:
    state = snapshot.ext[KEY]
    assert isinstance(state, _Log)
    return state


async def test_route_hooks_run_once_per_route_command_and_compensation_reaches_them() -> None:
    clock = FakeClock()
    registry = builtin_registry()
    graph = WorldStateGraph(
        clock,
        [_Recorder()],
        tools=registry,
        run_id="r1",
        command_index=lambda: frozenset(),
    )
    gate = BasePolicyGate(clock=clock, registry=registry)
    resolver = ActionResolver(registry, run_id="r1")
    try:
        route = resolver.resolve(
            ToolCall(
                call_id="c1",
                tool="dispatch_unit",
                args={"unit_id": "unit1", "destination": "D2"},
            ),
            graph.current(),
        )
        assert isinstance(route, ProposedAction)
        approved = await graph.submit(ApplyApprovedAction(route, gate))
        assert approved.committed
        cid = route.command_ids[0]
        assert _log(approved.snapshot).approved == ((cid, "unit1"),)

        rolled_back = await graph.submit(CompensatePublishFailure(route.action_id))
        assert rolled_back.committed
        assert _log(rolled_back.snapshot).compensated == (("PUBLISH_FAILED", cid, "unit1"),)
    finally:
        await graph.aclose()


async def test_sector_commands_do_not_reach_route_hooks() -> None:
    clock = FakeClock()
    registry = builtin_registry()
    graph = WorldStateGraph(
        clock,
        [_Recorder()],
        tools=registry,
        run_id="r1",
        command_index=lambda: frozenset(),
    )
    gate = BasePolicyGate(clock=clock, registry=registry)
    resolver = ActionResolver(registry, run_id="r1")
    try:
        sector = resolver.resolve(
            ToolCall(
                call_id="s1",
                tool="__sector_complete__",
                args={"sector": "D2"},
                origin="SYSTEM",
            ),
            graph.current(),
        )
        assert isinstance(sector, ProposedAction)
        assert sector.commands  # a real approved command, so the hook would fire if it were a route
        result = await graph.submit(ApplyApprovedAction(sector, gate))
        assert result.validation is not None and result.validation.approved
        assert _log(graph.current()).approved == ()
    finally:
        await graph.aclose()
