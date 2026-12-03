"""Tests for ControlService and the Operator control mutations (task 11.1; Requirements 10.1,
10.2, 10.7, 10.8, 11.10, 12.8).

The mutation tests drive the WorldStateGraph actor directly. The service tests run the full SIM
stack (InMemoryBroker, FakeClock, no LLM) through `ScenarioHarness`.
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar

from pydantic import BaseModel

from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scenario import ScenarioHarness
from core_engine.actions.models import ReasonCode
from core_engine.operator.controls import UNWIRED_CONTROLS, ControlService
from core_engine.scenarios.actions import ClearObstacle, SetBattery
from core_engine.settings import RunMode
from core_engine.world_state import graph as wsg
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.graph import WorldStateGraph
from core_engine.world_state.models import (
    LockReason,
    UnitState,
    UnitStatus,
    WorldStateExtension,
    initial_snapshot,
)
from ui_components.protocol import CONTROL_MODELS
from ui_components.server import ControlSession

SIM = ControlSession("s1", RunMode.SIM, False)


def _control(ctype: str, **args: Any) -> BaseModel:
    return CONTROL_MODELS[ctype](type=ctype, **args)


class _Cleared(BaseModel, frozen=True):
    edges: tuple[str, ...] = ()


class _ClearedExt(WorldStateExtension):
    key: ClassVar[str] = "test.cleared"
    state_model: ClassVar[type[BaseModel]] = _Cleared

    def initial(self) -> BaseModel:
        return _Cleared()

    def on_obstacle_cleared(self, draft: WorldDraft, edge_id: str, reason: LockReason, session: str) -> None:
        s = draft.ext(self.key)
        draft.set_ext(self.key, _Cleared(edges=(*s.edges, f"{edge_id}:{reason}:{session}")))  # type: ignore[attr-defined]


def _graph(**unit_changes: dict[str, Any]) -> WorldStateGraph:
    ext = _ClearedExt()
    snap = initial_snapshot([ext])
    units = dict(snap.units)
    for uid, changes in unit_changes.items():
        units[uid] = units[uid].model_copy(update=changes)  # type: ignore[index]
    snap = snap.model_copy(
        update={
            "units": units,
            "locked_edges": {
                "B2_C2": LockReason.FAULT_OBSTACLE,
                "A2_B2": LockReason.LOCK_CORRIDOR,
                "C3_D3": LockReason.TFR,
            },
        }
    )
    return WorldStateGraph(FakeClock(), [ext], initial=snap)


# --- mutations --------------------------------------------------------------------------------


async def test_clear_obstacle_unlocks_whatever_the_reason_and_runs_hooks() -> None:
    g = _graph()
    for edge, reason in (("B2_C2", "FAULT_OBSTACLE"), ("A2_B2", "lock_corridor_edge"), ("C3_D3", "TFR")):
        r = await g.submit(wsg.ClearObstacle(edge, "op-1"))
        assert r.ok and r.committed
        assert edge not in g.current().locked_edges
        assert any(l.event == "OBSTACLE_CLEARED" and l.fields["session"] == "op-1" for l in r.logs)
        assert f"{edge}:{reason}:op-1" in g.current().ext["test.cleared"].edges  # type: ignore[attr-defined]
    assert g.current().locked_edges == {}
    await g.aclose()


async def test_clear_obstacle_refused_for_an_unlocked_edge() -> None:
    g = _graph()
    before = g.current()
    r = await g.submit(wsg.ClearObstacle("A1_A2", "op-1"))
    assert not r.ok and not r.committed
    assert g.current() is before
    await g.aclose()


async def test_restore_unit_sets_node_and_idle_and_keeps_the_latch() -> None:
    g = _graph(unit2={"status": UnitStatus.AWAITING_RESTORE, "node": "B3", "edge": "B3_C3", "halt_latch": True})
    r = await g.submit(wsg.RestoreUnit("unit2", "C4", "op-1"))
    assert r.ok and r.committed
    u: UnitState = g.current().units["unit2"]
    assert (u.node, u.edge, u.status, u.halt_latch) == ("C4", None, UnitStatus.IDLE, True)
    assert any(l.event == "UNIT_RESTORED" and l.fields["session"] == "op-1" for l in r.logs)
    await g.aclose()


async def test_restore_unit_refusals_change_nothing() -> None:
    g = _graph(unit2={"status": UnitStatus.AWAITING_RESTORE})
    before = g.current()
    assert not (await g.submit(wsg.RestoreUnit("unit2", "A1", "op"))).ok  # unit1 Occupies A1
    assert not (await g.submit(wsg.RestoreUnit("unit1", "B1", "op"))).ok  # unit1 is IDLE
    assert not (await g.submit(wsg.RestoreUnit("unit2", "E9", "op"))).ok  # type: ignore[arg-type]
    assert g.current() is before
    await g.aclose()


# --- ControlService through the full SIM stack --------------------------------------------


async def test_clear_obstacle_validation_and_sim_obstacle_removal() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        before = h.snapshot()
        out = await svc.handle(_control("op.clear_obstacle", edge_id="A1_A2"), SIM)
        assert (out.accepted, out.reason_code) == (False, ReasonCode.BAD_ARGUMENT)
        assert "A1_A2" in out.message
        assert h.snapshot().version == before.version

        assert (await svc.handle(_control("sim.place_obstacle", edge_id="C1_D1"), SIM)).accepted
        assert h.simulator.has_obstacle("C1_D1")
        out = await svc.handle(_control("op.clear_obstacle", edge_id="C1_D1"), SIM)
        assert out.accepted and "simulated obstacle removed" in out.message
        assert not h.simulator.has_obstacle("C1_D1")

        bad = await svc.apply(ClearObstacle("Z9_Z8"), session="s1", origin="RUNNER")
        assert bad.reason_code is ReasonCode.BAD_ARGUMENT


async def test_clear_obstacle_unlocks_a_fault_lock_from_the_simulator() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        await h.advance(1.0)
        assert (await svc.handle(_control("sim.trigger_alert", trigger="SHORT"), SIM)).accepted
        await h.wait_until(lambda s: s.units["unit1"].edge is not None, what="unit1 moving")
        edge = h.snapshot().units["unit1"].edge
        assert (await svc.handle(_control("sim.place_obstacle", edge_id=edge), SIM)).accepted
        await h.wait_until(lambda s: edge in s.locked_edges, what="fault lock")
        out = await svc.handle(_control("op.clear_obstacle", edge_id=edge), SIM)
        assert out.accepted and "unlocked" in out.message
        assert edge not in h.snapshot().locked_edges
        assert not h.simulator.has_obstacle(edge)


async def test_kill_twice_and_battery_validation() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        assert (await svc.handle(_control("sim.kill_unit", unit_id="unit2"), SIM)).accepted
        again = await svc.handle(_control("sim.kill_unit", unit_id="unit2"), SIM)
        assert again.reason_code is ReasonCode.BAD_ARGUMENT and "already killed" in again.message

        assert (await svc.handle(_control("sim.set_battery", unit_id="unit1", level=42), SIM)).accepted
        assert h.simulator.unit("unit1").battery_pct == 42
        for level in (101, -1, True, 4.5):
            out = await svc.apply(SetBattery("unit1", level), session="s1", origin="RUNNER")  # type: ignore[arg-type]
            assert out.reason_code is ReasonCode.BAD_ARGUMENT, level
        assert (await svc.apply(SetBattery("unit9", 5), session="s1", origin="RUNNER")).reason_code is ReasonCode.BAD_ARGUMENT
        assert h.simulator.unit("unit1").battery_pct == 42


async def test_restore_unit_after_reconnect() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        await h.advance(1.0)
        not_waiting = await svc.handle(_control("op.restore_unit", unit_id="unit2", node="A4"), SIM)
        assert not_waiting.reason_code is ReasonCode.BAD_ARGUMENT and "AWAITING_RESTORE" in not_waiting.message

        await svc.handle(_control("sim.kill_unit", unit_id="unit2"), SIM)
        await h.wait_until(lambda s: s.units["unit2"].status is UnitStatus.OFFLINE)
        await h.simulator.reconnect("unit2")
        await h.wait_until(lambda s: s.units["unit2"].status is UnitStatus.AWAITING_RESTORE)

        occupied = await svc.handle(_control("op.restore_unit", unit_id="unit2", node="A1"), SIM)
        assert occupied.reason_code is ReasonCode.BAD_ARGUMENT and "Occupied by unit1" in occupied.message
        assert h.snapshot().units["unit2"].status is UnitStatus.AWAITING_RESTORE

        ok = await svc.handle(_control("op.restore_unit", unit_id="unit2", node="A4"), SIM)
        assert ok.accepted
        u = h.snapshot().units["unit2"]
        assert (u.node, u.status) == ("A4", UnitStatus.IDLE)


def test_every_control_is_wired() -> None:
    # Task 11.6 wired the last Operator controls (E-Stop, Unit_Recover, Unit_Release).
    assert dict(UNWIRED_CONTROLS) == {}


async def test_sim_actions_without_a_simulator_are_sim_disabled() -> None:
    g = WorldStateGraph(FakeClock())
    svc = ControlService(g, FakeClock(), simulator=None)
    hw = ControlSession("s1", RunMode.HARDWARE, True)
    for ctype, args in (
        ("sim.trigger_alert", {"trigger": "SHORT"}),
        ("sim.place_obstacle", {"edge_id": "A1_A2"}),
        ("sim.kill_unit", {"unit_id": "unit1"}),
        ("sim.set_battery", {"unit_id": "unit1", "level": 5}),
        ("sim.reset", {}),
    ):
        out = await svc.handle(_control(ctype, **args), hw)
        assert out.reason_code is ReasonCode.SIM_DISABLED, ctype
    # Clear_Obstacle in HARDWARE checks only the Locked_Edges.
    out = await svc.handle(_control("op.clear_obstacle", edge_id="A1_A2"), hw)
    assert out.reason_code is ReasonCode.BAD_ARGUMENT
    await g.aclose()


async def test_controls_run_under_the_control_lock() -> None:
    g = WorldStateGraph(FakeClock())
    svc = ControlService(g, FakeClock())
    await svc.control_lock.acquire()
    task = asyncio.get_running_loop().create_task(
        svc.handle(_control("op.clear_obstacle", edge_id="A1_A2"), SIM)
    )
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done()
    svc.control_lock.release()
    assert (await task).reason_code is ReasonCode.BAD_ARGUMENT
    await g.aclose()
