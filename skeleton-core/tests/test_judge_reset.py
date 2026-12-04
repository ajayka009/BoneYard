"""Tests for the Judge reset path (task 11.4; Requirement 12.7).

The ordering test uses recording fakes for the CycleRunner and the simulator. The end-to-end
tests run the full SIM stack (InMemoryBroker, FakeClock) through `ScenarioHarness`.
"""

from __future__ import annotations

from typing import Any

from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scenario import ScenarioHarness
from boneyard_testkit.scripted_llm import ScriptedChatModel
from core_engine.actions.models import ReasonCode
from core_engine.agent.fallback import AgentMode
from core_engine.agent.graph import TraceItem
from core_engine.operator.controls import RESET_BUDGET_S, ControlService
from core_engine.scenarios.actions import Reset
from core_engine.settings import RunMode
from core_engine.world_state.graph import WorldStateGraph
from core_engine.world_state.models import (
    LockReason,
    RecoveryCause,
    RecoveryPending,
    UnitStatus,
    WorldSnapshot,
    initial_snapshot,
)
from ui_components.protocol import CONTROL_MODELS
from ui_components.server import ControlSession

SIM = ControlSession("judge-1", RunMode.SIM, False)


def _canonical(s: WorldSnapshot) -> None:
    u1, u2 = s.units["unit1"], s.units["unit2"]
    assert (u1.node, u1.edge, u2.node, u2.edge) == ("A1", None, "A4", None)
    for u in (u1, u2):
        assert u.status is UnitStatus.IDLE
        assert u.flight_level_ft is None
        assert u.battery_pct == 100
        assert u.halt_latch is False
        assert u.recovery_pending is None
    assert s.locked_edges == {}
    assert s.incidents == {}


class _Recorder:
    """Records the order of reset steps."""

    def __init__(self, world: WorldStateGraph) -> None:
        self.world = world
        self.calls: list[str] = []

    async def cancel_all(self, reason: str = "reset") -> None:
        self.calls.append(f"cancel_all:v{self.world.current().version}:{reason}")

    async def reset(self) -> None:
        self.calls.append(f"sim_reset:v{self.world.current().version}")

    async def quiesce(self) -> dict[str, int]:
        self.calls.append(f"quiesce:v{self.world.current().version}")
        return {"unit1": 0, "unit2": 0}

    def resume(self) -> None:
        self.calls.append(f"resume:v{self.world.current().version}")


async def test_reset_order_and_canonical_world_state() -> None:
    snap = initial_snapshot([])
    units = dict(snap.units)
    units["unit2"] = units["unit2"].model_copy(
        update={
            "status": UnitStatus.FAULTED,
            "node": "B3",
            "edge": "B3_C3",
            "halted_edge": "B3_C3",
            "far_node": "C3",
            "flight_level_ft": 300,
            "battery_pct": 20,
            "halt_latch": True,
            "recovery_pending": RecoveryPending(
                far_node="C3", causes=frozenset({RecoveryCause.HALT_LATCHED}), since=0.0
            ),
        }
    )
    snap = snap.model_copy(update={"units": units, "locked_edges": {"B2_C2": LockReason.FAULT_OBSTACLE}})
    clock = FakeClock()
    world = WorldStateGraph(clock, initial=snap)
    rec = _Recorder(world)
    svc = ControlService(world, clock, simulator=rec, cycle_runner=rec)  # type: ignore[arg-type]
    v0 = world.current().version

    out = await svc.handle(CONTROL_MODELS["sim.reset"](type="sim.reset"), SIM)

    assert (out.accepted, out.reason_code) == (True, ReasonCode.ACCEPTED)
    # Cycle cancelled before any change, devices quiesced, the simulator reset, the Reset commit,
    # devices resumed, then the second cancellation for triggers raised in between (33.1).
    assert rec.calls == [
        f"cancel_all:v{v0}:reset",
        f"quiesce:v{v0}",
        f"sim_reset:v{v0}",
        f"resume:v{v0 + 1}",
        f"cancel_all:v{v0 + 1}:reset",
    ]
    _canonical(world.current())
    await world.aclose()


async def test_reset_without_a_simulator_is_sim_disabled() -> None:
    world = WorldStateGraph(FakeClock())
    svc = ControlService(world, FakeClock(), simulator=None)
    before = world.current()
    out = await svc.apply(Reset(), session="op", origin="OPERATOR")
    assert out.reason_code is ReasonCode.SIM_DISABLED
    assert world.current() is before
    await world.aclose()


async def test_judge_reset_restores_the_simulation_and_keeps_agent_mode() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        await h.advance(1.0)
        assert (await svc.apply(Reset(), session="j", origin="JUDGE")).accepted  # idempotent at start
        await h.simulator.trigger_alert("LONG")
        await h.wait_until(lambda s: s.units["unit1"].edge is not None, what="unit1 moving")
        edge = h.snapshot().units["unit1"].edge
        h.simulator.place_obstacle(edge)
        await h.wait_until(lambda s: edge in s.locked_edges, what="fault lock")
        await h.simulator.kill("unit2")
        await h.wait_until(lambda s: s.units["unit2"].status is UnitStatus.OFFLINE)
        h.simulator.set_battery("unit1", 40)
        assert h.simulator.wayside.led == "RED"

        mode, run_used = h.engine.runner.agent_mode, h.engine.budget.run_used
        started = h.clock.now()
        ws = await h.connect_ws()
        ws.send({"type": "sim.reset"})
        result = await ws.wait_for(lambda m: m.get("type") == "control_result")
        assert result["accepted"] is True and result["reason_code"] == "ACCEPTED"
        assert h.clock.now() - started <= RESET_BUDGET_S

        assert h.simulator.placed_obstacles == frozenset()
        assert not h.simulator.is_killed("unit2")
        assert h.simulator.wayside.led == "GREEN"
        _canonical(h.snapshot())
        # Fresh device telemetry after the reset keeps the canonical state.
        await h.advance(2.0)
        _canonical(h.snapshot())
        assert h.engine.runner.agent_mode is mode
        assert h.engine.budget.run_used == run_used

        # The wayside is green again, so a new alert raises a new Incident.
        await h.simulator.trigger_alert("SHORT")
        await h.wait_until(lambda s: len(s.incidents) == 1, what="new Incident after reset")


async def test_judge_reset_clears_trace_and_broadcasts_trace_reset() -> None:
    async with ScenarioHarness() as h:
        await h.advance(1.0)
        ws = await h.connect_ws()
        h.engine.hub.trace_sink(TraceItem("model_text", h.clock.now(), None, {"text": "stale"}))

        ws.send({"type": "sim.reset"})

        result = await ws.wait_for(lambda m: m.get("type") == "control_result")
        assert result["accepted"] is True
        reset = await ws.wait_for(lambda m: m.get("type") == "trace_reset")
        assert reset == {"type": "trace_reset"}
        assert all(entry.data.get("text") != "stale" for entry in h.engine.hub.trace_buffer)


async def test_reset_publishes_no_pending_command_of_the_cancelled_cycle() -> None:
    clock_ref: list[Any] = []

    def script(trigger: Any, snapshot: Any) -> list[tuple[str, dict[str, str]]]:
        return [("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})]

    model = ScriptedChatModel(script=script, delay_s=5.0, sleep=lambda s: clock_ref[0].sleep(s))
    async with ScenarioHarness(chat_model=model) as h:
        clock_ref.append(h.clock)
        svc: ControlService = h.engine.controls
        await h.advance(1.0)
        assert h.engine.runner.agent_mode is AgentMode.LLM
        await h.simulator.trigger_alert("SHORT")
        await h.wait_until(lambda s: model.request_count == 1, what="LLM request in flight")
        unit_cmds_before = len(h.cmd_messages("fleet/units/+/cmd"))

        assert (await svc.apply(Reset(), session="j", origin="JUDGE")).accepted
        # Past the model delay: a surviving cycle would now publish its dispatch_unit ROUTE.
        await h.advance(10.0)
        assert len(h.cmd_messages("fleet/units/+/cmd")) == unit_cmds_before
        assert model.request_count == 1
        _canonical(h.snapshot())
        assert h.engine.runner.agent_mode is AgentMode.LLM
