"""Unit tests for the Scripted_Fallback_Policy protocol and the agent mode switch (task 7.6,
Requirements 26.6, 26.7, 26.9, 26.11). No LLM and no network."""
from __future__ import annotations

from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.fake_policy import FakeFallbackPolicy
from boneyard_testkit.scripted_llm import ScriptedChatModel, scripted_call
from contracts.messages import SectorAlert
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ReasonCode, ToolCall
from core_engine.actions.resolver import ActionResolver
from core_engine.agent.budget import CycleRateLimiter, TokenBudget
from core_engine.agent.cycle_runner import CycleRunner
from core_engine.agent.fallback import (
    AgentMode,
    EngineStatus,
    ModeReason,
    ScriptedFallbackPolicy,
    ToolCallSpec,
    as_tool_call_spec,
    initial_agent_mode,
)
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.world_state.graph import ApplySectorAlert, WorldStateGraph
from core_engine.world_state.models import AgentTimeoutCause, IncidentStatus

CMD = "fleet/+/+/cmd"


class _Foreman(BaseForemanAgent):
    def system_prompt(self) -> str:
        return "test"


class _Stack:
    def __init__(
        self,
        *,
        run_mode: str | None,
        model: ScriptedChatModel | None = None,
        policy: Any = None,
        budget: TokenBudget | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.reg = builtin_registry()
        self.graph = WorldStateGraph(
            self.clock, tools=self.reg, run_id="r1", command_index=lambda: self.pub.known_command_ids()
        )
        self.broker = InMemoryBroker()
        self.transport = self.broker.client()
        self.pub = CommandPublisher(self.transport, self.graph)
        self.model = model
        self.policy = policy
        self.foreman = _Foreman(
            ForemanDeps(
                world=self.graph,
                gate=BasePolicyGate(clock=self.clock, registry=self.reg),
                resolver=ActionResolver(self.reg, run_id="r1"),
                publisher=self.pub,
                clock=self.clock,
                chat_model=model,
                fallback_policy=policy,
            )
        )
        self.statuses: list[EngineStatus] = []
        self.rate = CycleRateLimiter(12)
        self.runner = CycleRunner(
            self.foreman,
            self.graph,
            self.pub,
            self.clock,
            budget=budget,
            rate_limiter=self.rate,
            run_mode=run_mode,
            on_engine_status=self.statuses.append,
        )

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

    async def _make(**kw: Any) -> _Stack:
        s = _Stack(**kw)
        await s.start()
        stacks.append(s)
        return s

    yield _make
    for s in stacks:
        await s.runner.aclose()
        await s.graph.aclose()


def _exhausted_budget() -> TokenBudget:
    b = TokenBudget(cycle_cap=100_000, run_budget=100_000)
    b.run_used = 99_990  # the next request cannot fit the run budget, but fits the cycle cap
    return b


# --- pure helpers ----------------------------------------------------------------


def test_initial_mode_rules() -> None:
    assert initial_agent_mode(fallback_enabled=True, llm_configured=False) == (
        AgentMode.SCRIPTED_FALLBACK, ModeReason.NO_LLM_CONFIGURED
    )
    assert initial_agent_mode(fallback_enabled=True, llm_configured=True)[0] is AgentMode.LLM
    assert initial_agent_mode(fallback_enabled=False, llm_configured=False) == (
        AgentMode.LLM, ModeReason.NO_LLM_CONFIGURED
    )


def test_proposals_normalize_and_reject_unknown_shapes() -> None:
    spec = ToolCallSpec("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    assert as_tool_call_spec(spec) is spec
    assert as_tool_call_spec(("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})) == spec
    tc = ToolCall(call_id="c", tool="dispatch_unit", args={"unit_id": "unit1", "destination": "D2"}, origin="AGENT")
    assert as_tool_call_spec(tc) == spec
    with pytest.raises(TypeError):
        as_tool_call_spec("dispatch_unit")


def test_fake_policy_satisfies_the_protocol_and_is_deterministic() -> None:
    p = FakeFallbackPolicy()
    assert isinstance(p, ScriptedFallbackPolicy)
    from core_engine.world_state.reducer import Trigger
    from core_engine.world_state.models import initial_snapshot

    snap = initial_snapshot()
    t = Trigger("NEW_INCIDENT", 0.0, incident_id="INC-x")
    assert p.propose(t, snap, ()) == p.propose(t, snap, ()) == []  # unknown Incident


# --- SIM with no LLM ------------------------------------------------------------------


async def test_sim_without_llm_starts_in_fallback_and_dispatches_through_the_gate(make: Any) -> None:
    policy = FakeFallbackPolicy()
    st = await make(run_mode="SIM", policy=policy)
    assert st.runner.agent_mode is AgentMode.SCRIPTED_FALLBACK
    assert [s.to_message() for s in st.statuses] == [
        {"agent_mode": "SCRIPTED_FALLBACK", "reason": "NO_LLM_CONFIGURED"}
    ]
    inc = await st.alert()
    await st.runner.wait_idle()
    (out,) = st.runner.outcomes
    assert out.end == "DONE" and out.llm_requests == 0 and out.incident_id == inc
    assert [r.reason_code for r in out.results] == [ReasonCode.APPROVED]
    assert len(st.cmds()) == 1  # published by the Command_Publisher after the gate approved
    assert len(policy.calls) == 2  # first round proposes, second round (with results) ends
    assert st.rate.count_in_window(st.clock.now()) == 0  # scripted cycles are not rate-counted


async def test_fallback_tool_calls_are_gated_like_llm_calls(make: Any) -> None:
    policy = FakeFallbackPolicy(
        lambda t, s: [
            ToolCallSpec("__halt__", {"unit_id": "unit1"}),  # system action: agent origin rejected
            ToolCallSpec("dispatch_unit", {"unit_id": "unit9", "destination": "D2"}),
        ]
        if t.kind == "NEW_INCIDENT"
        else []
    )
    st = await make(run_mode="SIM", policy=policy)
    await st.alert()
    await st.runner.wait_idle()
    (out,) = st.runner.outcomes
    assert [r.reason_code for r in out.results] == [ReasonCode.INVALID_ACTION, ReasonCode.INVALID_ACTION]
    assert st.cmds() == []


async def test_policy_error_ends_the_cycle_without_status_change(make: Any) -> None:
    class Boom:
        def propose(self, trigger: Any, snapshot: Any, results: Any) -> list[ToolCallSpec]:
            raise RuntimeError("bug")

    st = await make(run_mode="SIM", policy=Boom())
    inc = await st.alert()
    await st.runner.wait_idle()
    assert st.runner.outcomes[-1].end == "POLICY_ERROR"
    assert st.incident(inc).status is IncidentStatus.OPEN and st.cmds() == []


async def test_reset_cancel_keeps_the_agent_mode(make: Any) -> None:
    st = await make(run_mode="SIM", policy=FakeFallbackPolicy())
    await st.runner.cancel_all("reset")
    assert st.runner.agent_mode is AgentMode.SCRIPTED_FALLBACK and len(st.statuses) == 1


# --- HARDWARE: no fallback -------------------------------------------------------------


async def test_hardware_without_llm_times_out_and_never_calls_the_policy(make: Any) -> None:
    policy = FakeFallbackPolicy()
    st = await make(run_mode="HARDWARE", policy=policy)
    assert st.runner.agent_mode is AgentMode.LLM and not st.runner.fallback_enabled
    inc = await st.alert()
    await st.runner.wait_idle()
    assert st.incident(inc).status is IncidentStatus.AGENT_TIMEOUT
    assert st.incident(inc).timeout_cause is AgentTimeoutCause.NO_LLM_CONFIGURED
    assert policy.calls == [] and st.cmds() == []


async def test_hardware_budget_exhausted_times_out_without_switching(make: Any) -> None:
    model = ScriptedChatModel(script=lambda t, s: [scripted_call("dispatch_unit", unit_id="unit1", destination="D2")])
    policy = FakeFallbackPolicy()
    st = await make(run_mode="HARDWARE", model=model, policy=policy, budget=_exhausted_budget())
    inc = await st.alert()
    await st.runner.wait_idle()
    assert st.incident(inc).timeout_cause is AgentTimeoutCause.BUDGET_EXHAUSTED
    assert st.runner.agent_mode is AgentMode.LLM and model.request_count == 0
    assert policy.calls == [] and len(st.runner.outcomes) == 1


# --- SIM budget exhaustion switch --------------------------------------------------------


async def test_sim_budget_exhausted_switches_to_fallback_and_reruns_the_incident(make: Any) -> None:
    model = ScriptedChatModel(script=lambda t, s: [scripted_call("dispatch_unit", unit_id="unit1", destination="D2")])
    policy = FakeFallbackPolicy()
    budget = _exhausted_budget()
    st = await make(run_mode="SIM", model=model, policy=policy, budget=budget)
    assert st.runner.agent_mode is AgentMode.LLM
    inc = await st.alert()
    await st.runner.wait_idle()

    first, second = st.runner.outcomes
    assert first.end == "FALLBACK_SWITCH" and first.cause is AgentTimeoutCause.BUDGET_EXHAUSTED
    assert second.trigger == first.trigger and second.end == "DONE" and second.llm_requests == 0
    assert st.runner.agent_mode is AgentMode.SCRIPTED_FALLBACK
    assert [s.to_message() for s in st.statuses] == [
        {"agent_mode": "LLM", "reason": "LLM_CONFIGURED"},
        {"agent_mode": "SCRIPTED_FALLBACK", "reason": "BUDGET_EXHAUSTED"},
    ]
    incident = st.incident(inc)
    assert incident.status is IncidentStatus.OPEN and incident.timeout_cause is None
    assert model.request_count == 0 and budget.run_used == 99_990  # no tokens added by fallback
    assert len(st.cmds()) == 1
    assert st.rate.count_in_window(st.clock.now()) == 1  # only the LLM-mode cycle counted
