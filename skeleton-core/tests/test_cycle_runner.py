"""Unit tests for the CycleRunner and the snapshot-backed Rejection_Streak (task 7.4,
Requirements 1.13, 4.1, 4.5, 4.7, 4.9, 4.11, 12.7, 24.6). No LLM and no network."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scripted_llm import ScriptedChatModel, scripted_call
from contracts.messages import CmdRejected, SectorAlert, Telemetry
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.resolver import ActionResolver
from core_engine.agent.cycle_runner import CycleRunner
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.agent.triggers import retry_trigger
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.world_state.graph import (
    ApplySectorAlert,
    ApplyUnitMessage,
    MarkStale,
    RecordStreak,
    SetIncidentStatus,
    WorldStateGraph,
)
from core_engine.world_state.models import IncidentStatus

CMD = "fleet/+/+/cmd"
BAD = scripted_call("dispatch_unit", unit_id="unit9", destination="D2")
GOOD = scripted_call("dispatch_unit", unit_id="unit1", destination="D2")


class _Foreman(BaseForemanAgent):
    def system_prompt(self) -> str:
        return "test"


class _Stack:
    def __init__(self, model: ScriptedChatModel) -> None:
        self.clock = FakeClock()
        self.reg = builtin_registry()
        self.graph = WorldStateGraph(
            self.clock, tools=self.reg, run_id="r1", command_index=lambda: self.pub.known_command_ids()
        )
        self.broker = InMemoryBroker()
        self.transport = self.broker.client()
        self.pub = CommandPublisher(self.transport, self.graph)
        self.model = model
        self.foreman = _Foreman(
            ForemanDeps(
                world=self.graph,
                gate=BasePolicyGate(clock=self.clock, registry=self.reg),
                resolver=ActionResolver(self.reg, run_id="r1"),
                publisher=self.pub,
                clock=self.clock,
                chat_model=model,
            )
        )
        self.runner = CycleRunner(self.foreman, self.graph, self.pub, self.clock)

    async def start(self) -> None:
        await self.transport.connect("boneyard-core")
        self.graph.start()
        self.runner.start()

    async def alert(self) -> str:
        r = await self.graph.submit(ApplySectorAlert(SectorAlert(sector="D2", trigger="SHORT", ts_ms=1), 0.0))
        (t,) = [t for t in r.triggers if t.kind == "NEW_INCIDENT"]
        assert t.incident_id is not None
        return t.incident_id

    def incident(self, incident_id: str) -> Any:
        return self.graph.current().incidents[incident_id]

    def cmds(self) -> list[Any]:
        return self.broker.published_to(CMD)


@pytest.fixture
async def make() -> Any:
    stacks: list[_Stack] = []

    async def _make(model: ScriptedChatModel) -> _Stack:
        s = _Stack(model)
        await s.start()
        stacks.append(s)
        return s

    yield _make
    for s in stacks:
        await s.runner.aclose()
        await s.graph.aclose()


async def test_alert_starts_one_gated_cycle(make: Any) -> None:
    st = await make(ScriptedChatModel(script=lambda t, s: [GOOD]))
    inc = await st.alert()
    await st.runner.wait_idle()
    (out,) = st.runner.outcomes
    assert out.end == "DONE" and out.incident_id == inc and len(st.cmds()) == 1
    log = st.incident(inc).streak_log
    assert [e.kind for e in log] == ["APPROVAL"] and log[0].has_commands


async def test_cycles_run_one_at_a_time_in_arrival_order(make: Any) -> None:
    st = await make(ScriptedChatModel())
    inc = await st.alert()
    for k in range(3):
        st.runner.enqueue(retry_trigger(inc, float(k)))
    await st.runner.wait_idle()
    kinds = [o.trigger.kind for o in st.runner.outcomes]
    assert kinds == ["NEW_INCIDENT", "RETRY", "RETRY", "RETRY"]
    assert [o.trigger.at for o in st.runner.outcomes][1:] == [0.0, 1.0, 2.0]


async def test_gate_rejections_across_cycles_escalate(make: Any) -> None:
    model = ScriptedChatModel(script=lambda t, s: [BAD])
    st = await make(model)
    inc = await st.alert()
    await st.runner.wait_idle()
    st.runner.enqueue(retry_trigger(inc, 1.0))
    await st.runner.wait_idle()
    assert st.incident(inc).status is IncidentStatus.OPEN
    st.runner.enqueue(retry_trigger(inc, 2.0))
    await st.runner.wait_idle()
    assert st.runner.outcomes[-1].end == "ESCALATED"
    assert st.incident(inc).status is IncidentStatus.NEEDS_OPERATOR
    assert st.cmds() == []


async def test_cmd_rejected_between_cycles_counts_and_answers_the_approval(make: Any) -> None:
    calls: list[Any] = [[GOOD], [BAD], [BAD]]
    st = await make(ScriptedChatModel(script=lambda t, s: calls.pop(0) if calls else []))
    inc = await st.alert()
    await st.runner.wait_idle()
    (cid,) = st.runner.outcomes[0].results[0].command_ids
    assert st.graph.current().units["unit1"].active_route is not None
    for k in range(2):
        st.runner.enqueue(retry_trigger(inc, float(k)))
        await st.runner.wait_idle()
    assert st.incident(inc).status is IncidentStatus.OPEN  # APPROVAL, REJ, REJ -> streak 2

    rej = CmdRejected(unit_id="unit1", seq=1, ts_ms=1, command_id=cid, reason="BUSY")
    await st.graph.submit(ApplyUnitMessage(rej, 5.0))
    await st.runner.wait_idle()
    incident = st.incident(inc)
    assert incident.status is IncidentStatus.NEEDS_OPERATOR  # approval answered -> 3
    assert next(e for e in incident.streak_log if e.kind == "APPROVAL").answered
    assert incident.streak_log[-1].source == "CMD_REJECTED"
    assert st.graph.current().units["unit1"].active_route is None  # CompensateCmdRejected ran
    assert st.runner.logged[-1].kind == "CMD_REJECTED"  # trigger logged, no cycle (4.11)
    assert len(st.runner.outcomes) == 3


async def test_trigger_for_stuck_incident_is_logged_without_a_cycle(make: Any) -> None:
    model = ScriptedChatModel()
    st = await make(model)
    inc = await st.alert()
    await st.runner.wait_idle()
    before = model.request_count
    await st.graph.submit(SetIncidentStatus(inc, IncidentStatus.NEEDS_OPERATOR))
    st.runner.enqueue(retry_trigger(inc, 3.0))
    await st.runner.wait_idle()
    assert model.request_count == before and len(st.runner.outcomes) == 1
    entry = st.runner.logged[-1]
    assert (entry.kind, entry.incident_id, entry.status, entry.reason) == (
        "RETRY", inc, "NEEDS_OPERATOR", "AWAITING_OPERATOR"
    )


async def test_waiting_for_unit_then_unit_available_starts_a_cycle(make: Any) -> None:
    model = ScriptedChatModel()
    st = await make(model)
    for u in ("unit1", "unit2"):
        await st.graph.submit(MarkStale(u, None))  # type: ignore[arg-type]
    await st.runner.wait_idle()
    base = model.request_count  # the two STALE triggers concern no Incident and do run
    inc = await st.alert()
    await st.runner.wait_idle()
    assert st.incident(inc).status is IncidentStatus.WAITING_FOR_UNIT
    assert model.request_count == base and inc in st.runner.waiting

    tel = Telemetry(unit_id="unit2", seq=1, ts_ms=1, node="A4", edge_id="", status="IDLE", battery_pct=90, flight_level_ft=None)
    await st.graph.submit(ApplyUnitMessage(tel, 6.0))
    await st.runner.wait_idle()
    assert st.runner.outcomes[-1].trigger.kind == "UNIT_AVAILABLE"
    assert st.runner.outcomes[-1].incident_id == inc
    assert model.request_count == base + 1 and not st.runner.waiting


async def test_cancel_all_ends_the_running_cycle_without_publishing(make: Any) -> None:
    model = ScriptedChatModel(hang=True)
    st = await make(model)
    await st.alert()
    for _ in range(200):
        if model.request_count:
            break
        await asyncio.sleep(0)
    assert st.runner.cycle_running
    st.runner.enqueue(retry_trigger("whatever", 1.0))
    await st.runner.cancel_all("reset")
    assert not st.runner.cycle_running and len(st.runner.queue) == 0
    await st.runner.wait_idle()
    assert st.runner.outcomes[-1].end == "CANCELLED" and st.cmds() == []


async def test_cancel_for_incident_only_ends_that_incidents_cycle(make: Any) -> None:
    model = ScriptedChatModel(hang=True)
    st = await make(model)
    inc = await st.alert()
    for _ in range(200):
        if model.request_count:
            break
        await asyncio.sleep(0)
    await st.runner.cancel_for_incident("INC-other")
    assert st.runner.cycle_running
    await st.runner.cancel_for_incident(inc)
    await st.runner.wait_idle()
    assert st.runner.outcomes[-1].end == "CANCELLED"


async def test_record_streak_escalates_in_the_same_update(make: Any) -> None:
    st = await make(ScriptedChatModel())
    inc = await st.alert()
    await st.runner.wait_idle()
    await st.graph.submit(SetIncidentStatus(inc, IncidentStatus.AGENT_TIMEOUT, cause="LLM_ERROR"))  # type: ignore[arg-type]
    versions = []
    for _ in range(3):
        r = await st.graph.submit(RecordStreak(inc, "REJECTION"))
        versions.append(r.snapshot.incidents[inc].status)
    assert versions[-1] is IncidentStatus.NEEDS_OPERATOR and versions[1] is IncidentStatus.AGENT_TIMEOUT
    assert st.incident(inc).timeout_cause is None
    assert (await st.graph.submit(RecordStreak("INC-missing", "REJECTION"))).error is not None
