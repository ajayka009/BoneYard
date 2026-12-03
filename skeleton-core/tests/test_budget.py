"""Unit tests for LLM token limits and the cycle rate limit (task 7.5, Requirements 4.12, 12.7,
26.3, 26.4, 26.5, 26.10). No LLM and no network."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scripted_llm import ScriptedChatModel, scripted_call
from contracts.messages import SectorAlert
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.resolver import ActionResolver
from core_engine.agent.budget import (
    MESSAGE_OVERHEAD_TOKENS,
    CycleRateLimiter,
    TokenBudget,
    limits_from_settings,
    prompt_upper_bound,
)
from core_engine.agent.cycle_runner import CycleRunner
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.agent.triggers import retry_trigger
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.world_state.graph import ApplySectorAlert, Reset, WorldStateGraph
from core_engine.world_state.models import AgentTimeoutCause, IncidentStatus
from langchain_core.messages import HumanMessage, SystemMessage

GOOD = scripted_call("dispatch_unit", unit_id="unit1", destination="D2")
MAX_OUT = 100


# --- TokenBudget ---------------------------------------------------------------------


def test_reserve_checks_cycle_cap_before_run_budget() -> None:
    b = TokenBudget(cycle_cap=1_000, run_budget=1_000)
    b.run_used = 990
    assert b.reserve(950, 100) == "TOKEN_CAP"  # both exceeded: cap first
    assert b.reserve(5, 5) == "OK"
    assert b.reserve(5, 6) == "BUDGET_EXHAUSTED"


def test_reserve_boundary_is_inclusive() -> None:
    b = TokenBudget(cycle_cap=100, run_budget=200)
    assert b.reserve(50, 50) == "OK"  # exactly at the cap is allowed
    b.settle(60, 40)
    assert b.reserve(0, 1) == "TOKEN_CAP"


def test_settle_adds_reported_counts_and_begin_cycle_keeps_run_total() -> None:
    b = TokenBudget(cycle_cap=1_000, run_budget=5_000)
    assert b.reserve(10, 10) == "OK"
    b.settle(300, 50)  # above the reservation: still added (TOKEN_ESTIMATE_EXCEEDED logged)
    assert (b.cycle_used, b.run_used) == (350, 350)
    b.begin_cycle()
    assert (b.cycle_used, b.run_used) == (0, 350)


def test_budget_rejects_invalid_limits() -> None:
    with pytest.raises(ValueError):
        TokenBudget(0, 10)
    with pytest.raises(ValueError):
        TokenBudget(100, 99)
    with pytest.raises(ValueError):
        CycleRateLimiter(0)


def test_prompt_upper_bound_counts_utf8_bytes_and_overhead() -> None:
    msgs = [SystemMessage(content="ab"), HumanMessage(content="é")]  # 2 + 2 bytes
    assert prompt_upper_bound(msgs) == 4 + 2 * MESSAGE_OVERHEAD_TOKENS
    tool = {"name": "x"}
    assert prompt_upper_bound(msgs, [tool]) == 4 + 2 * MESSAGE_OVERHEAD_TOKENS + len('{"name": "x"}')


def test_limits_from_settings_uses_configured_values() -> None:
    class _S:
        CYCLE_TOKEN_CAP = 8_000
        RUN_TOKEN_BUDGET = 2_000_000
        CYCLE_RATE_LIMIT = 12

    budget, rate = limits_from_settings(_S())
    assert (budget.cycle_cap, budget.run_budget, rate.limit) == (8_000, 2_000_000, 12)


# --- CycleRateLimiter -------------------------------------------------------------------


def test_rate_limiter_allows_limit_starts_per_60_s_window() -> None:
    r = CycleRateLimiter(2)
    assert r.earliest_start(0.0) == 0.0
    r.record_start(0.0)
    r.record_start(10.0)
    assert r.earliest_start(20.0) == 60.0
    assert r.earliest_start(59.9) == 60.0
    assert r.earliest_start(60.0) == 60.0
    r.record_start(60.0)
    assert r.earliest_start(61.0) == 70.0
    assert r.count_in_window(65.0) == 2


# --- Foreman and CycleRunner ---------------------------------------------------------------


class _Foreman(BaseForemanAgent):
    def system_prompt(self) -> str:
        return "test"


class _Stack:
    def __init__(self, model: ScriptedChatModel | None, budget: TokenBudget | None, rate: CycleRateLimiter | None) -> None:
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
                max_output_tokens=MAX_OUT,
            )
        )
        self.runner = CycleRunner(
            self.foreman, self.graph, self.pub, self.clock, budget=budget, rate_limiter=rate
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

    def cmds(self) -> list[Any]:
        return self.broker.published_to("fleet/+/+/cmd")


@pytest.fixture
async def make() -> Any:
    stacks: list[_Stack] = []

    async def _make(
        model: ScriptedChatModel | None, budget: TokenBudget | None = None, rate: CycleRateLimiter | None = None
    ) -> _Stack:
        s = _Stack(model, budget, rate)
        await s.start()
        stacks.append(s)
        return s

    yield _make
    for s in stacks:
        await s.runner.aclose()
        await s.graph.aclose()


async def test_provider_counts_are_added_to_cycle_and_run_totals(make: Any) -> None:
    budget = TokenBudget(cycle_cap=1_000_000, run_budget=10_000_000)
    model = ScriptedChatModel(script=lambda t, s: [GOOD], input_tokens=120, output_tokens=30)
    st = await make(model, budget)
    await st.alert()
    await st.runner.wait_idle()
    (out,) = st.runner.outcomes
    assert out.end == "DONE" and out.llm_requests == 2
    assert (budget.cycle_used, budget.run_used) == (300, 300)
    assert all(kw.get("max_tokens") == MAX_OUT for kw in model.request_kwargs)


async def test_token_cap_sends_no_request_and_sets_agent_timeout(make: Any) -> None:
    budget = TokenBudget(cycle_cap=MAX_OUT + 10, run_budget=10_000_000)  # any prompt is too big
    model = ScriptedChatModel(script=lambda t, s: [GOOD])
    st = await make(model, budget)
    inc = await st.alert()
    await st.runner.wait_idle()
    (out,) = st.runner.outcomes
    assert out.end == "AGENT_TIMEOUT" and out.cause is AgentTimeoutCause.TOKEN_CAP
    assert model.request_count == 0 and st.cmds() == [] and budget.run_used == 0
    incident = st.graph.current().incidents[inc]
    assert incident.status is IncidentStatus.AGENT_TIMEOUT
    assert incident.timeout_cause is AgentTimeoutCause.TOKEN_CAP


async def test_token_cap_mid_cycle_keeps_published_commands(make: Any) -> None:
    # The first reply consumes nearly the whole cap, so the follow-up request (whose prompt
    # holds the snapshot JSON, well over 1,000 bytes) is refused before it is sent.
    model = ScriptedChatModel(script=lambda t, s: [GOOD], input_tokens=9_999_000, output_tokens=0)
    budget = TokenBudget(cycle_cap=10_000_000, run_budget=20_000_000)
    st = await make(model, budget)
    inc = await st.alert()
    await st.runner.wait_idle()
    (out,) = st.runner.outcomes
    assert out.end == "AGENT_TIMEOUT" and out.cause is AgentTimeoutCause.TOKEN_CAP
    assert model.request_count == 1 and len(st.cmds()) == 1  # the approved ROUTE stays published
    assert st.graph.current().incidents[inc].status is IncidentStatus.AGENT_TIMEOUT


async def test_run_budget_exhausted_ends_cycle_without_request(make: Any) -> None:
    budget = TokenBudget(cycle_cap=1_000_000, run_budget=1_000_000)
    budget.run_used = 999_990
    model = ScriptedChatModel(script=lambda t, s: [GOOD])
    st = await make(model, budget)
    inc = await st.alert()
    await st.runner.wait_idle()
    (out,) = st.runner.outcomes
    assert out.end == "AGENT_TIMEOUT" and out.cause is AgentTimeoutCause.BUDGET_EXHAUSTED
    assert model.request_count == 0 and st.cmds() == []
    assert st.graph.current().incidents[inc].timeout_cause is AgentTimeoutCause.BUDGET_EXHAUSTED


async def test_llm_error_adds_no_tokens(make: Any) -> None:
    budget = TokenBudget(cycle_cap=1_000_000, run_budget=10_000_000)
    st = await make(ScriptedChatModel(error=RuntimeError("boom")), budget)
    await st.alert()
    await st.runner.wait_idle()
    assert st.runner.outcomes[0].cause is AgentTimeoutCause.LLM_ERROR
    assert budget.run_used == 0


async def test_reset_leaves_run_token_total_unchanged(make: Any) -> None:
    budget = TokenBudget(cycle_cap=1_000_000, run_budget=10_000_000)
    st = await make(ScriptedChatModel(), budget)
    await st.alert()
    await st.runner.wait_idle()
    used = budget.run_used
    assert used > 0
    await st.runner.cancel_all()
    await st.graph.submit(Reset())
    assert st.runner.budget is budget and budget.run_used == used


async def test_rate_limit_delays_cycle_keeps_trigger_queued_and_order(make: Any) -> None:
    rate = CycleRateLimiter(2)
    st = await make(ScriptedChatModel(), None, rate)
    inc = await st.alert()
    await st.runner.wait_idle()
    for k in range(1, 4):
        st.runner.enqueue(retry_trigger(inc, float(k)))
    for _ in range(50):
        await asyncio.sleep(0)
    # Two cycles started at t=0; the next three triggers wait, none dropped.
    assert len(st.runner.outcomes) == 2
    assert [t.at for t in st.runner.queue] == [2.0, 3.0]
    assert st.runner.rate_waits >= 1

    await st.clock.advance_and_settle(59.9)
    assert len(st.runner.outcomes) == 2  # still inside the window
    await st.clock.advance_and_settle(0.1)
    for _ in range(50):
        await asyncio.sleep(0)
    await st.runner.wait_idle()
    # At t=60 the two t=0 starts leave the window, so both waiting cycles start, in order.
    assert [o.trigger.kind for o in st.runner.outcomes] == ["NEW_INCIDENT", "RETRY", "RETRY", "RETRY"]
    assert [o.trigger.at for o in st.runner.outcomes][1:] == [1.0, 2.0, 3.0]
    assert list(rate.starts) == [60.0, 60.0]


async def test_rate_limit_does_not_delay_logged_triggers(make: Any) -> None:
    rate = CycleRateLimiter(1)
    st = await make(ScriptedChatModel(), None, rate)
    inc = await st.alert()
    await st.runner.wait_idle()
    from core_engine.world_state.graph import SetIncidentStatus

    await st.graph.submit(SetIncidentStatus(inc, IncidentStatus.NEEDS_OPERATOR))
    st.runner.enqueue(retry_trigger(inc, 1.0))  # RETRY of a stuck Incident would be logged
    await st.runner.wait_idle()
    assert st.runner.rate_waits == 0
