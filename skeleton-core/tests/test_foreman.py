"""Unit tests for ScriptedChatModel and the BaseForemanAgent LangGraph cycle (task 7.3,
Requirements 4.2-4.6, 4.8, 4.12). No LLM and no network: the ScriptedChatModel stands in."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scripted_llm import ScriptedChatModel, scripted_call
from contracts.messages import SectorAlert
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ReasonCode
from core_engine.actions.resolver import ActionResolver
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.agent.graph import CancelToken, TraceItem
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.world_state.graph import ApplySectorAlert, WorldStateGraph
from core_engine.world_state.models import AgentTimeoutCause, IncidentStatus
from core_engine.world_state.reducer import Trigger
from langchain_core.messages import ToolMessage

CMD = "fleet/+/+/cmd"


class _Foreman(BaseForemanAgent):
    def system_prompt(self) -> str:
        return "You are the test Foreman."

    def domain_context(self, snapshot: Any) -> str:
        return "Test app context."


class _Stack:
    def __init__(self, model: ScriptedChatModel | None) -> None:
        self.clock = FakeClock()
        self.reg = builtin_registry()
        self.graph = WorldStateGraph(self.clock, tools=self.reg, run_id="r1")
        self.broker = InMemoryBroker()
        self.transport = self.broker.client()
        self.pub = CommandPublisher(self.transport, self.graph)
        self.trace: list[TraceItem] = []
        self.model = model
        self.foreman = _Foreman(
            ForemanDeps(
                world=self.graph,
                gate=BasePolicyGate(clock=self.clock, registry=self.reg),
                resolver=ActionResolver(self.reg, run_id="r1"),
                publisher=self.pub,
                clock=self.clock,
                chat_model=model,
                trace=self.trace.append,
            )
        )

    async def alert(self) -> Trigger:
        await self.transport.connect("boneyard-core")
        r = await self.graph.submit(ApplySectorAlert(SectorAlert(sector="D2", trigger="SHORT", ts_ms=1), 0.0))
        (trigger,) = [t for t in r.triggers if t.kind == "NEW_INCIDENT"]
        return trigger

    def cmds(self) -> list[Any]:
        return self.broker.published_to(CMD)

    def status(self, incident_id: str) -> tuple[IncidentStatus, AgentTimeoutCause | None]:
        i = self.graph.current().incidents[incident_id]
        return i.status, i.timeout_cause


@pytest.fixture
async def make() -> Any:
    stacks: list[_Stack] = []

    def _make(model: ScriptedChatModel | None) -> _Stack:
        s = _Stack(model)
        stacks.append(s)
        return s

    yield _make
    for s in stacks:
        await s.graph.aclose()


async def test_approved_tool_call_is_gated_published_and_cycle_ends(make: Any) -> None:
    model = ScriptedChatModel(script=lambda t, s: [scripted_call("dispatch_unit", unit_id="unit1", destination="D2")])
    st = make(model)
    trigger = await st.alert()
    out = await st.foreman.run_cycle(trigger)

    assert out.end == "DONE" and out.incident_id == trigger.incident_id
    (result,) = out.results
    assert result.reason_code is ReasonCode.APPROVED and len(result.command_ids) == 1
    assert len(st.cmds()) == 1
    assert out.llm_requests == 2 == model.request_count  # second request sees the tool result
    tool_msgs = [m for m in model.requests[1] if isinstance(m, ToolMessage)]
    assert json.loads(tool_msgs[0].content)["reason_code"] == "APPROVED"
    kinds = [i.kind for i in st.trace]
    assert kinds.index("tool_call") < kinds.index("validation_result") < kinds.index("cycle_end")
    vr = next(i for i in st.trace if i.kind == "validation_result")
    assert vr.data["approved"] is True and vr.data["reason_code"] == "APPROVED" and vr.data["message"]


async def test_bound_tools_exclude_system_actions(make: Any) -> None:
    model = ScriptedChatModel()
    make(model)
    names = {t["function"]["name"] for t in model.bound_tools}
    assert {"get_world_state", "dispatch_unit", "lock_corridor_edge"} <= names
    assert not any(n.startswith("__") for n in names)


async def test_rejection_is_returned_and_cycle_continues(make: Any) -> None:
    model = ScriptedChatModel(script=lambda t, s: [scripted_call("dispatch_unit", unit_id="unit1", destination="Z9")])
    st = make(model)
    out = await st.foreman.run_cycle(await st.alert())
    assert out.end == "DONE"
    assert out.results[0].reason_code is ReasonCode.INVALID_ACTION
    assert model.request_count == 2 and st.cmds() == []


async def test_three_rejections_escalate_to_needs_operator(make: Any) -> None:
    bad = scripted_call("dispatch_unit", unit_id="unit9", destination="D2")
    model = ScriptedChatModel(script=lambda t, s: [bad, bad, bad, bad])
    st = make(model)
    trigger = await st.alert()
    out = await st.foreman.run_cycle(trigger)
    assert out.end == "ESCALATED" and len(out.results) == 3  # the fourth call never runs
    assert st.status(trigger.incident_id)[0] is IncidentStatus.NEEDS_OPERATOR
    assert model.request_count == 1 and st.cmds() == []


async def test_no_route_is_answered_without_the_gate(make: Any) -> None:
    script = [
        scripted_call("lock_corridor_edge", edge_id="A1_A2"),
        scripted_call("lock_corridor_edge", edge_id="A1_B1"),
        scripted_call("dispatch_unit", unit_id="unit1", destination="D2"),
    ]
    st = make(ScriptedChatModel(script=lambda t, s: script))
    out = await st.foreman.run_cycle(await st.alert())
    codes = [r.reason_code for r in out.results]
    assert codes == [ReasonCode.APPROVED, ReasonCode.APPROVED, ReasonCode.NO_ROUTE]
    assert "A1" in out.results[2].message and "D2" in out.results[2].message
    assert st.cmds() == []


async def test_get_world_state_returns_snapshot_json(make: Any) -> None:
    st = make(ScriptedChatModel(script=lambda t, s: [scripted_call("get_world_state")]))
    await st.alert()
    before = st.graph.current()
    out = await st.foreman.run_cycle(Trigger("RETRY", 0.0, incident_id="nope"))
    content = out.results[0].content
    assert content is not None and json.loads(content)["units"].keys() == json.loads(before.to_json())["units"].keys()
    assert st.graph.current().units == before.units


async def test_reply_without_tool_call_ends_cycle(make: Any) -> None:
    model = ScriptedChatModel()
    st = make(model)
    out = await st.foreman.run_cycle(await st.alert())
    assert out.end == "DONE" and out.results == () and model.request_count == 1


async def test_llm_error_sets_agent_timeout_and_keeps_earlier_commands(make: Any) -> None:
    def script(t: Any, s: Any, ctx: Any) -> list[Any]:
        if ctx.round == 0:
            return [scripted_call("dispatch_unit", unit_id="unit1", destination="D2")]
        raise RuntimeError("provider down")

    st = make(ScriptedChatModel(script=script, follow_up=True))
    trigger = await st.alert()
    out = await st.foreman.run_cycle(trigger)
    assert out.end == "AGENT_TIMEOUT" and out.cause is AgentTimeoutCause.LLM_ERROR
    assert st.status(trigger.incident_id) == (IncidentStatus.AGENT_TIMEOUT, AgentTimeoutCause.LLM_ERROR)
    assert len(st.cmds()) == 1  # the ROUTE published before the error stays in effect


async def test_no_reply_within_15_s_is_llm_timeout(make: Any) -> None:
    st = make(ScriptedChatModel(hang=True))
    trigger = await st.alert()
    task = asyncio.create_task(st.foreman.run_cycle(trigger))
    for _ in range(200):  # wait until the request is in flight and its 15 s timer armed
        if st.clock.pending_sleepers:
            break
        await asyncio.sleep(0)
    assert st.clock.pending_sleepers == 1
    await st.clock.advance_and_settle(14.9)
    assert not task.done()
    await st.clock.advance_and_settle(0.2)
    out = await asyncio.wait_for(task, 5)
    assert out.end == "AGENT_TIMEOUT" and out.cause is AgentTimeoutCause.LLM_TIMEOUT
    assert st.status(trigger.incident_id) == (IncidentStatus.AGENT_TIMEOUT, AgentTimeoutCause.LLM_TIMEOUT)


async def test_no_model_ends_with_no_llm_configured(make: Any) -> None:
    st = make(None)
    trigger = await st.alert()
    out = await st.foreman.run_cycle(trigger)
    assert out.cause is AgentTimeoutCause.NO_LLM_CONFIGURED and out.llm_requests == 0


async def test_cancelled_cycle_publishes_nothing(make: Any) -> None:
    st = make(ScriptedChatModel(script=lambda t, s: [scripted_call("dispatch_unit", unit_id="unit1", destination="D2")]))
    trigger = await st.alert()
    token = CancelToken()
    token.cancel("reset")
    out = await st.foreman.run_cycle(trigger, cancel=token)
    assert out.end == "CANCELLED" and st.cmds() == []


async def test_scripted_model_reports_usage_metadata(make: Any) -> None:
    model = ScriptedChatModel(input_tokens=7, output_tokens=3)
    reply = await model.ainvoke("hi")
    assert reply.usage_metadata == {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
    assert reply.tool_calls == []


@pytest.mark.parametrize("name", ["build_graph", "run_cycle", "_gate_and_execute"])
def test_subclasses_cannot_override_the_graph(name: str) -> None:
    with pytest.raises(TypeError, match=name):
        type("Bad", (_Foreman,), {name: lambda self: None})
