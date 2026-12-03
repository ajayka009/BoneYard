"""Unit tests for the CommandPublisher (task 6.5, Requirements 5.17, 6.1-6.8)."""
from __future__ import annotations

import json
from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from contracts.codec import MessageCodec
from contracts.messages import CompleteCmd, HaltCmd, RouteCmd
from core_engine.actions.builtins import HALT, SECTOR_COMPLETE, builtin_registry
from core_engine.actions.models import ProposedAction, ReasonCode, ToolCall, ValidationResult
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import ToolRegistry
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.mqtt.transport import SubscribeOnlyTransport
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.world_state.graph import ApplyApprovedAction, Mutation, MutationResult, WorldStateGraph
from core_engine.world_state.models import WorldSnapshot
from structlog.testing import capture_logs

CMD = "fleet/+/+/cmd"


class _LatchingWorld:
    """Graph wrapper whose `current()` can report Units as halt-latched after approval."""

    def __init__(self, graph: WorldStateGraph) -> None:
        self.graph = graph
        self.latched: set[str] = set()
        self.submitted: list[Mutation] = []

    def current(self) -> WorldSnapshot:
        s = self.graph.current()
        if not self.latched:
            return s
        units = {
            u: (st.model_copy(update={"halt_latch": True}) if u in self.latched else st)
            for u, st in s.units.items()
        }
        return s.model_copy(update={"units": units})

    async def submit(self, m: Mutation) -> MutationResult:
        self.submitted.append(m)
        return await self.graph.submit(m)


class _Stack:
    def __init__(self, registry: ToolRegistry | None = None) -> None:
        self.reg = registry or builtin_registry()
        self.clock = FakeClock()
        self.graph = WorldStateGraph(self.clock, tools=self.reg, run_id="r1")
        self.resolver = ActionResolver(self.reg, run_id="r1")
        self.gate = BasePolicyGate(clock=self.clock, registry=self.reg)
        self.broker = InMemoryBroker()
        self.world = _LatchingWorld(self.graph)
        self.transport = self.broker.client()
        self.pub = CommandPublisher(self.transport, self.world)

    async def connect(self) -> None:
        await self.transport.connect("boneyard-core")

    def resolve(self, tool: str, args: dict[str, Any], origin: str = "AGENT") -> ProposedAction:
        a = self.resolver.resolve(
            ToolCall(call_id="c", tool=tool, args=args, origin=origin),  # type: ignore[arg-type]
            self.graph.current(),
            incident_id="INC-r1-1",
        )
        assert isinstance(a, ProposedAction)
        return a

    async def approve(self, action: ProposedAction) -> ValidationResult:
        r = await self.graph.submit(ApplyApprovedAction(action, self.gate))
        assert r.validation is not None and r.validation.approved, r.validation
        return r.validation

    def cmd_count(self) -> int:
        return len(self.broker.published_to(CMD))


@pytest.fixture
async def stack() -> Any:
    s = _Stack()
    await s.connect()
    yield s
    await s.graph.aclose()


DISPATCH = {"unit_id": "unit1", "destination": "D2"}


async def test_approved_route_is_published_once_with_resolver_command_id(stack: _Stack) -> None:
    action = stack.resolve("dispatch_unit", DISPATCH)
    result = await stack.approve(action)
    out = await stack.pub.publish(action, result)
    assert out.published and out.reason_code is ReasonCode.APPROVED
    assert out.command_ids == action.command_ids
    records = stack.broker.published_to("fleet/units/unit1/cmd")
    assert len(records) == 1 and records[0].qos == 1
    msg = MessageCodec().parse(records[0].topic, records[0].payload)
    assert isinstance(msg, RouteCmd)
    assert msg.command_id == action.command_ids[0]
    assert msg.waypoints == ("A1", "A2", "B2", "C2", "D2")
    assert (msg.flight_level_ft, msg.end_action) == (None, "HOLD")
    rec = stack.pub.lookup(action.command_ids[0])
    assert rec is not None and (rec.action_id, rec.incident_id) == (action.action_id, "INC-r1-1")
    assert stack.pub.known_command_ids() == frozenset(action.command_ids)


async def test_rejected_result_publishes_nothing_and_logs_ungated(stack: _Stack) -> None:
    action = stack.resolve("dispatch_unit", DISPATCH)
    rejected = ValidationResult(
        approved=False,
        reason_code=ReasonCode.EDGE_LOCKED,
        message="locked",
        action_id=action.action_id,
        action_digest=action.digest(),
    )
    with capture_logs() as logs:
        out = await stack.pub.publish(action, rejected)
    assert out.reason_code is ReasonCode.UNGATED_ACTION
    assert stack.cmd_count() == 0
    assert any(e.get("reason_code") == "UNGATED_ACTION" for e in logs)


async def test_mismatched_id_or_digest_is_refused(stack: _Stack) -> None:
    action = stack.resolve("dispatch_unit", DISPATCH)
    result = await stack.approve(action)
    other_id = result.model_copy(update={"action_id": "someone-else"})
    assert (await stack.pub.publish(action, other_id)).reason_code is ReasonCode.UNGATED_ACTION
    tampered = action.model_copy(update={"args": {"unit_id": "unit1", "destination": "D3"}})
    assert (await stack.pub.publish(tampered, result)).reason_code is ReasonCode.UNGATED_ACTION
    cmds = action.commands[0].model_copy(update={"waypoints": ("A1", "B1")})
    tampered2 = action.model_copy(update={"commands": (cmds,)})
    assert (await stack.pub.publish(tampered2, result)).reason_code is ReasonCode.UNGATED_ACTION
    assert stack.cmd_count() == 0
    # The untampered action is still publishable: refusals do not consume the approval.
    assert (await stack.pub.publish(action, result)).published


async def test_replayed_approval_is_refused(stack: _Stack) -> None:
    action = stack.resolve("dispatch_unit", DISPATCH)
    result = await stack.approve(action)
    assert (await stack.pub.publish(action, result)).published
    with capture_logs() as logs:
        again = await stack.pub.publish(action, result)
    assert again.reason_code is ReasonCode.UNGATED_ACTION
    assert stack.cmd_count() == 1
    assert any(e.get("reason_code") == "UNGATED_ACTION" for e in logs)


async def test_broker_down_discards_and_compensates(stack: _Stack) -> None:
    action = stack.resolve("dispatch_unit", DISPATCH)
    result = await stack.approve(action)
    assert stack.graph.current().units["unit1"].active_route is not None
    stack.broker.go_down()
    out = await stack.pub.publish(action, result)
    assert out.reason_code is ReasonCode.PUBLISH_FAILED
    assert stack.cmd_count() == 0
    assert [type(m).__name__ for m in stack.world.submitted] == ["CompensatePublishFailure"]
    assert stack.graph.current().units["unit1"].active_route is None  # compensated
    # Not queued: nothing appears once the Broker returns, and the id cannot be retried.
    stack.broker.come_up()
    await stack.transport.connect("boneyard-core")
    assert (await stack.pub.publish(action, result)).reason_code is ReasonCode.UNGATED_ACTION
    assert stack.cmd_count() == 0


async def test_latch_set_after_approval_refuses_publish(stack: _Stack) -> None:
    action = stack.resolve("dispatch_unit", DISPATCH)
    result = await stack.approve(action)
    stack.world.latched.add("unit1")  # E-Stop committed between approval and publish
    with capture_logs() as logs:
        out = await stack.pub.publish(action, result)
    assert out.reason_code is ReasonCode.HALT_LATCHED and out.command_ids == ()
    assert stack.cmd_count() == 0
    assert [type(m).__name__ for m in stack.world.submitted] == ["CompensateHaltLatched"]
    assert stack.graph.current().units["unit1"].active_route is None
    assert any(e.get("reason_code") == "HALT_LATCHED" for e in logs)


async def test_halt_is_published_while_latched(stack: _Stack) -> None:
    stack.world.latched.add("unit2")
    action = stack.resolve(HALT, {"unit_id": "unit2"}, origin="SYSTEM")
    result = await stack.approve(action)
    out = await stack.pub.publish(action, result)
    assert out.published
    (rec,) = stack.broker.published_to("fleet/units/unit2/cmd")
    msg = MessageCodec().parse(rec.topic, rec.payload)
    assert isinstance(msg, HaltCmd) and msg.command_id == action.command_ids[0]


async def test_sector_complete_goes_to_sector_topic(stack: _Stack) -> None:
    action = stack.resolve(SECTOR_COMPLETE, {"sector": "D2"}, origin="SYSTEM")
    result = await stack.approve(action)
    assert (await stack.pub.publish(action, result)).published
    (rec,) = stack.broker.published_to("fleet/sectors/D2/cmd")
    assert isinstance(MessageCodec().parse(rec.topic, rec.payload), CompleteCmd)
    assert json.loads(rec.payload)["command_id"] == action.command_ids[0]


async def test_action_without_commands_publishes_nothing(stack: _Stack) -> None:
    action = stack.resolve("lock_corridor_edge", {"edge_id": "B2_C2"})
    result = await stack.approve(action)
    out = await stack.pub.publish(action, result)
    assert out.published and out.command_ids == ()
    assert stack.cmd_count() == 0
    assert stack.pub.was_published(action.action_id)


async def test_command_ids_are_unique_across_actions(stack: _Stack) -> None:
    ids: list[str] = []
    for unit, dest in (("unit1", "A2"), ("unit2", "A3")):
        a = stack.resolve("dispatch_unit", {"unit_id": unit, "destination": dest})
        out = await stack.pub.publish(a, await stack.approve(a))
        ids.extend(out.command_ids)
    assert len(ids) == len(set(ids)) == 2


def test_subscribe_only_view_has_no_publish() -> None:
    pub = CommandPublisher(InMemoryBroker().client(), _LatchingWorld(WorldStateGraph(FakeClock())))
    view = pub.subscribe_only()
    assert isinstance(view, SubscribeOnlyTransport) and not hasattr(view, "publish")
