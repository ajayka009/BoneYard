"""Tests for the RecoveryCoordinator and the Recovery_Pending mutations (task 11.7;
Requirements 10.3, 10.9-10.13, 10.15, 10.16).

A real WorldStateGraph, BasePolicyGate, ActionResolver, and SystemActionScheduler run on a
FakeClock; a recording publisher stands in for the Command_Publisher. No LLM, no network.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import StatusOffline, Telemetry
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ProposedAction, ReasonCode, RecoverCommand, ValidationResult
from core_engine.actions.resolver import ActionResolver
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.recovery import RecoveryCoordinator
from core_engine.system_actions import SystemActionScheduler
from core_engine.world_state import graph as wsg
from core_engine.world_state.graph import WorldStateGraph
from core_engine.world_state.models import (
    LockReason,
    RecoveryCause,
    UnitStatus,
    WorldSnapshot,
    initial_snapshot,
)
from core_engine.world_state.recovery import recovery_block


@dataclass
class _Out:
    reason_code: ReasonCode
    message: str
    command_ids: tuple[str, ...]


@dataclass
class _Publisher:
    actions: list[ProposedAction] = field(default_factory=list)

    async def publish(self, action: ProposedAction, result: ValidationResult) -> _Out:
        self.actions.append(action)
        return _Out(ReasonCode.APPROVED, "published", action.command_ids)

    def recovers(self, unit: str = "unit1") -> list[ProposedAction]:
        return [
            a for a in self.actions
            if any(isinstance(c, RecoverCommand) and c.unit_id == unit for c in a.commands)
        ]


def _faulted(*, unit2_node: str = "A4", unit2_status: UnitStatus = UnitStatus.IDLE,
             latched: bool = False, unit2_fl: int | None = None, unit1_fl: int | None = None) -> WorldSnapshot:
    snap = initial_snapshot([])
    units = dict(snap.units)
    units["unit1"] = units["unit1"].model_copy(update={
        "node": "B2", "edge": "B2_C2", "status": UnitStatus.FAULTED, "halted_edge": "B2_C2",
        "far_node": "C2", "halt_latch": latched, "flight_level_ft": unit1_fl,
    })
    units["unit2"] = units["unit2"].model_copy(
        update={"node": unit2_node, "status": unit2_status, "flight_level_ft": unit2_fl}
    )
    return snap.model_copy(update={"units": units, "locked_edges": {"B2_C2": LockReason.FAULT_OBSTACLE}})


@dataclass
class _Rig:
    world: WorldStateGraph
    clock: FakeClock
    pub: _Publisher
    coord: RecoveryCoordinator


@pytest.fixture
async def make() -> AsyncIterator[Any]:
    rigs: list[_Rig] = []

    async def _make(snap: WorldSnapshot, *, band: int = 0) -> _Rig:
        clock = FakeClock()
        reg = builtin_registry()
        world = WorldStateGraph(clock, tools=reg, run_id="r1", initial=snap, vertical_conflict_band_ft=band)
        world.start()
        gate = BasePolicyGate(clock=clock, registry=reg, vertical_conflict_band_ft=band)
        pub = _Publisher()
        system = SystemActionScheduler(world, ActionResolver(reg, run_id="r1", vertical_conflict_band_ft=band), gate, pub)
        coord = RecoveryCoordinator(world, system, clock, recovery_wait_timeout_s=60.0, vertical_conflict_band_ft=band)
        coord.start()
        rig = _Rig(world, clock, pub, coord)
        rigs.append(rig)
        await _settle()
        return rig

    yield _make
    for r in rigs:
        await r.coord.aclose()
        await r.world.aclose()


async def _settle(rounds: int = 50) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def _tel(unit: str, seq: int, node: str, status: str = "IDLE", fl: int | None = None) -> wsg.ApplyUnitMessage:
    t = Telemetry(unit_id=unit, seq=seq, ts_ms=seq * 1000, node=node, edge_id="", status=status,  # type: ignore[arg-type]
                  battery_pct=100, flight_level_ft=fl)
    return wsg.ApplyUnitMessage(t, 0.0)


# --- pure predicate ---------------------------------------------------------------------------


def test_recovery_block_names_blocker_and_latch() -> None:
    s = _faulted(unit2_node="C2", latched=True)
    b = recovery_block(s.units, "unit1", 0)
    assert b is not None and b.far_node == "C2" and b.blocking_unit == "unit2"
    assert b.causes == {RecoveryCause.BLOCKED_FAR_NODE, RecoveryCause.HALT_LATCHED}
    # Different Flight_Levels with band 0: no Vertical_Conflict, far Node not blocked.
    s2 = _faulted(unit2_node="C2", unit1_fl=150, unit2_fl=300)
    assert recovery_block(s2.units, "unit1", 0).causes == frozenset()  # type: ignore[union-attr]
    assert recovery_block(s2.units, "unit1", 150).blocking_unit == "unit2"  # type: ignore[union-attr]
    assert recovery_block(s.units, "unit2", 0) is None  # not FAULTED


# --- coordinator ------------------------------------------------------------------------------


async def test_free_far_node_recover_submitted_after_clear_obstacle(make: Any) -> None:
    rig = await make(_faulted())
    assert rig.pub.recovers() == []  # never while the Edge is locked
    r = await rig.world.submit(wsg.ClearObstacle("B2_C2", "op-1"))
    assert r.ok and r.triggers == ()
    await _settle()
    assert len(rig.pub.recovers()) == 1
    assert rig.world.current().units["unit1"].recovery_pending is None
    assert "unit1" not in rig.coord.armed_units


async def test_blocked_far_node_records_pending_tracks_blocker_then_recovers(make: Any) -> None:
    rig = await make(_faulted(unit2_node="C2"))
    r = await rig.world.submit(wsg.ClearObstacle("B2_C2", "op-1"))
    rp = r.snapshot.units["unit1"].recovery_pending  # decided in the same update (10.9)
    assert rp is not None and rp.blocking_unit == "unit2" and rp.far_node == "C2"
    assert rp.blocking_status is UnitStatus.IDLE and rp.causes == {RecoveryCause.BLOCKED_FAR_NODE}
    assert [(t.kind, t.unit_id, t.node) for t in r.triggers] == [("RECOVERY_BLOCKED", "unit1", "C2")]
    await _settle()
    assert rig.pub.recovers() == []

    await rig.world.submit(_tel("unit2", 1, "C2", "MOVING"))  # blocker status changes (10.10)
    await _settle()
    assert rig.world.current().units["unit1"].recovery_pending.blocking_status is UnitStatus.MOVING  # type: ignore[union-attr]
    assert rig.pub.recovers() == []

    await rig.world.submit(_tel("unit2", 2, "C3", "IDLE"))  # far Node free
    await _settle()
    assert len(rig.pub.recovers()) == 1
    assert rig.world.current().units["unit1"].recovery_pending is None  # removed on approval (10.12)


async def test_halt_latch_alone_records_pending_without_trigger_until_release(make: Any) -> None:
    rig = await make(_faulted(latched=True))
    r = await rig.world.submit(wsg.ClearObstacle("B2_C2", "op-1"))
    rp = r.snapshot.units["unit1"].recovery_pending
    assert rp is not None and rp.causes == {RecoveryCause.HALT_LATCHED} and rp.blocking_unit is None
    assert r.triggers == ()  # 10.15: no RECOVERY_BLOCKED for a latch alone
    await _settle()
    assert rig.pub.recovers() == []
    await rig.world.submit(wsg.ReleaseHaltLatch(("unit1",), "op-1"))  # 10.16
    await _settle()
    assert len(rig.pub.recovers()) == 1
    assert rig.world.current().units["unit1"].recovery_pending is None


async def test_recovery_timeout_marked_after_wait_timeout(make: Any) -> None:
    rig = await make(_faulted(unit2_node="C2"))
    await rig.world.submit(wsg.ClearObstacle("B2_C2", "op-1"))
    await _settle()
    await rig.clock.advance_and_settle(59.9)
    assert not rig.world.current().units["unit1"].recovery_pending.timed_out  # type: ignore[union-attr]
    await rig.clock.advance_and_settle(0.2)
    await _settle()
    rp = rig.world.current().units["unit1"].recovery_pending
    assert rp is not None and rp.timed_out  # 10.11: still waiting
    assert rig.pub.recovers() == []


async def test_offline_faulted_unit_loses_pending(make: Any) -> None:
    rig = await make(_faulted(unit2_node="C2"))
    await rig.world.submit(wsg.ClearObstacle("B2_C2", "op-1"))
    await rig.world.submit(wsg.ApplyUnitMessage(StatusOffline(unit_id="unit1", lwt=True), 0.0))
    await _settle()
    u1 = rig.world.current().units["unit1"]
    assert u1.status is UnitStatus.OFFLINE and u1.recovery_pending is None
    assert "unit1" not in rig.coord.armed_units


async def test_cmd_rejected_for_recover_ends_automatic_recovery(make: Any) -> None:
    rig = await make(_faulted())
    await rig.world.submit(wsg.ClearObstacle("B2_C2", "op-1"))
    await _settle()
    (action,) = rig.pub.recovers()
    cid = action.command_ids[0]
    r = await rig.world.submit(wsg.CompensateCmdRejected("unit1", cid))
    assert r.ok
    await _settle()
    assert rig.world.current().units["unit1"].last_recover_rejection == cid  # 10.13
    # Later changes do not bring an automatic RECOVER back for this fault.
    await rig.world.submit(_tel("unit2", 1, "A3"))
    await _settle()
    assert len(rig.pub.recovers()) == 1
    assert "unit1" not in rig.coord.armed_units


async def test_unit_recover_removes_pending_and_reset_clears(make: Any) -> None:
    rig = await make(_faulted(unit2_node="C2"))
    await rig.world.submit(wsg.ClearObstacle("B2_C2", "op-1"))
    await _settle()
    assert "unit1" in rig.coord.armed_units
    await rig.world.submit(wsg.Reset())
    await _settle()
    assert rig.coord.armed_units == frozenset()
    assert all(u.recovery_pending is None for u in rig.world.current().units.values())


async def test_upsert_and_timeout_mutations_refuse_bad_targets() -> None:
    g = WorldStateGraph(FakeClock(), initial=_faulted())
    r = await g.submit(wsg.UpsertRecoveryPending("unit2", "C2", frozenset({RecoveryCause.HALT_LATCHED})))
    assert not r.ok  # unit2 is not FAULTED
    r = await g.submit(wsg.UpsertRecoveryPending("unit1", "C2", frozenset({RecoveryCause.HALT_LATCHED})))
    assert r.ok and r.committed
    since = g.current().units["unit1"].recovery_pending.since  # type: ignore[union-attr]
    assert not (await g.submit(wsg.MarkRecoveryTimeout("unit1", since + 1))).ok
    assert (await g.submit(wsg.MarkRecoveryTimeout("unit1", since))).committed
    assert (await g.submit(wsg.RemoveRecoveryPending("unit1"))).committed
    assert not (await g.submit(wsg.RemoveRecoveryPending("unit1"))).committed
    await g.aclose()


def test_settings_bounds_on_coordinator() -> None:
    with pytest.raises(ValueError):
        RecoveryCoordinator(None, None, FakeClock(), recovery_wait_timeout_s=5)  # type: ignore[arg-type]
