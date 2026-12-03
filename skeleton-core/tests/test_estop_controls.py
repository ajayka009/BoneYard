"""Tests for the E-Stop, Unit_Recover, and Unit_Release controls and the Halt_Latch mutations
(task 11.6; Requirements 1.14, 10.16, 25.1-25.5, 25.8-25.12, 25.16, 25.17).

The mutation tests drive the WorldStateGraph actor directly. The control tests run the full SIM
stack (InMemoryBroker, FakeClock, no LLM) through `ScenarioHarness`.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import BaseModel

from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scenario import ScenarioHarness
from core_engine.actions.models import ReasonCode
from core_engine.operator.controls import ControlService
from core_engine.settings import RunMode
from core_engine.world_state import graph as wsg
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.graph import WorldStateGraph
from core_engine.world_state.models import (
    RecoveryCause,
    RecoveryPending,
    UnitStatus,
    initial_snapshot,
)
from ui_components.protocol import CONTROL_MODELS
from ui_components.server import ControlSession

SIM = ControlSession("op-1", RunMode.SIM, False)


def _control(ctype: str, **args: Any) -> BaseModel:
    return CONTROL_MODELS[ctype](type=ctype, **args)


def _cmds(h: ScenarioHarness, unit: str) -> list[dict[str, Any]]:
    return [json.loads(r.payload) for r in h.cmd_messages(f"fleet/units/{unit}/cmd")]


# --- mutations --------------------------------------------------------------------------------


async def test_set_halt_latch_sets_once_and_keeps_it_set() -> None:
    g = WorldStateGraph(FakeClock())
    r = await g.submit(wsg.SetHaltLatch(("unit1", "unit2"), "op-1"))
    assert r.ok and r.committed
    assert all(u.halt_latch for u in g.current().units.values())
    assert any(l.event == "HALT_LATCH_SET" and l.fields["session"] == "op-1" for l in r.logs)
    again = await g.submit(wsg.SetHaltLatch(("unit1",), "op-2"))
    assert again.ok and not again.committed  # kept set, nothing to commit
    assert not (await g.submit(wsg.SetHaltLatch(("unit9",), "op"))).ok  # type: ignore[arg-type]
    await g.aclose()


async def test_release_halt_latch_clears_drops_cause_and_raises_unit_released() -> None:
    snap = initial_snapshot([])
    pending = RecoveryPending(
        far_node="C2",
        blocking_unit="unit2",
        blocking_status=UnitStatus.IDLE,
        causes=frozenset({RecoveryCause.HALT_LATCHED, RecoveryCause.BLOCKED_FAR_NODE}),
        since=0.0,
    )
    units = dict(snap.units)
    units["unit1"] = units["unit1"].model_copy(
        update={"halt_latch": True, "status": UnitStatus.FAULTED, "recovery_pending": pending}
    )
    g = WorldStateGraph(FakeClock(), initial=snap.model_copy(update={"units": units}))
    triggers = g.subscribe_triggers()
    r = await g.submit(wsg.ReleaseHaltLatch(("unit1", "unit2"), "op-1"))  # unit2 not latched
    assert r.ok and r.committed
    u1 = g.current().units["unit1"]
    assert not u1.halt_latch
    assert u1.recovery_pending is not None
    assert u1.recovery_pending.causes == frozenset({RecoveryCause.BLOCKED_FAR_NODE})
    assert [(t.kind, t.unit_id) for t in r.triggers] == [("UNIT_RELEASED", "unit1")]
    assert (await anext(triggers)).kind == "UNIT_RELEASED"
    # nothing latched any more: no commit, no trigger
    none = await g.submit(wsg.ReleaseHaltLatch(("unit1", "unit2"), "op-1"))
    assert none.ok and not none.committed and none.triggers == ()
    triggers.close()
    await g.aclose()


def test_draft_still_refuses_halt_latch_changes() -> None:
    draft = WorldDraft(initial_snapshot([]), 0.0)
    with pytest.raises(ValueError):
        draft.update_unit("unit1", halt_latch=True)


# --- controls through the full SIM stack -------------------------------------------------------


async def test_unit_halt_latches_publishes_halt_and_traces_it() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        out = await svc.handle(_control("unit.halt", unit_id="unit1"), SIM)
        assert out.accepted, out.message
        assert h.snapshot().units["unit1"].halt_latch
        assert not h.snapshot().units["unit2"].halt_latch
        halts = [c for c in _cmds(h, "unit1") if c["cmd"] == "HALT"]
        assert len(halts) == 1
        entries = [e for e in h.engine.hub.trace_buffer if e.kind == "halt"]
        assert len(entries) == 1
        data = entries[0].data
        assert (data["unit_id"], data["session"], data["command_id"]) == (
            "unit1",
            "op-1",
            halts[0]["command_id"],
        )
        # HALT again on a latched Unit: always approved and published (5.13).
        assert (await svc.handle(_control("unit.halt", unit_id="unit1"), SIM)).accepted
        assert len([c for c in _cmds(h, "unit1") if c["cmd"] == "HALT"]) == 2


async def test_estop_does_not_wait_for_the_control_lock() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        await svc.control_lock.acquire()  # e.g. a slow Judge reset
        try:
            start = h.clock.now()
            out = await asyncio.wait_for(svc.handle(_control("fleet.halt_all"), SIM), timeout=5)
            assert out.accepted, out.message
            assert h.clock.now() - start <= 0.2
            for unit in ("unit1", "unit2"):
                assert h.snapshot().units[unit].halt_latch
                assert [c["cmd"] for c in _cmds(h, unit)].count("HALT") == 1
            # Unit_Release waits for the lock like every other non-E-Stop control.
            release = asyncio.get_running_loop().create_task(
                svc.handle(_control("fleet.release_all"), SIM)
            )
            await h.settle()
            assert not release.done()
        finally:
            svc.control_lock.release()
        assert (await release).accepted
        assert not any(u.halt_latch for u in h.snapshot().units.values())


async def test_halt_all_shows_release_all_until_no_latch_is_set() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        hub = h.engine.hub
        assert (await svc.handle(_control("fleet.halt_all"), SIM)).accepted
        assert hub._release_all_shown  # noqa: SLF001
        assert (await svc.handle(_control("unit.release", unit_id="unit1"), SIM)).accepted
        hub.refresh()
        assert hub._release_all_shown  # unit2 still latched  # noqa: SLF001
        assert (await svc.handle(_control("unit.release", unit_id="unit2"), SIM)).accepted
        hub.refresh()
        assert not hub._release_all_shown  # noqa: SLF001


async def test_release_validation_and_noop_release_all() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        before = h.snapshot()
        out = await svc.handle(_control("unit.release", unit_id="unit1"), SIM)
        assert (out.accepted, out.reason_code) == (False, ReasonCode.BAD_ARGUMENT)
        assert "unit1 has no Halt_Latch set" in out.message
        noop = await svc.handle(_control("fleet.release_all"), SIM)
        assert noop.accepted
        assert h.snapshot().version == before.version
        assert h.cmd_messages() == []


async def test_bad_unit_ids_are_bad_argument_and_publish_nothing() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        before = h.snapshot()
        for ctype in ("unit.halt", "unit.recover", "unit.release"):
            control = CONTROL_MODELS[ctype].model_construct(type=ctype, unit_id="unit9")
            out = await svc.handle(control, SIM)
            assert out.reason_code is ReasonCode.BAD_ARGUMENT, ctype
            assert "unit9" in out.message
        assert h.snapshot().version == before.version
        assert h.cmd_messages() == []


async def test_unit_recover_returns_gate_rejection_codes() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        idle = await svc.handle(_control("unit.recover", unit_id="unit2"), SIM)
        assert (idle.accepted, idle.reason_code) == (False, ReasonCode.UNIT_UNAVAILABLE)
        assert (await svc.handle(_control("unit.halt", unit_id="unit2"), SIM)).accepted
        latched = await svc.handle(_control("unit.recover", unit_id="unit2"), SIM)
        assert (latched.accepted, latched.reason_code) == (False, ReasonCode.HALT_LATCHED)
        assert [c["cmd"] for c in _cmds(h, "unit2")] == ["HALT"]


async def test_halt_on_an_edge_then_release_and_unit_recover() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        await h.advance(1.0)
        assert (await svc.handle(_control("sim.trigger_alert", trigger="SHORT"), SIM)).accepted
        await h.wait_until(lambda s: s.units["unit1"].edge is not None, what="unit1 moving")
        assert (await svc.handle(_control("unit.halt", unit_id="unit1"), SIM)).accepted
        snap = await h.wait_until(
            lambda s: s.units["unit1"].status is UnitStatus.FAULTED, what="unit1 halted on an Edge"
        )
        u1 = snap.units["unit1"]
        assert u1.halt_latch and u1.halted_edge is not None
        assert u1.halted_edge not in snap.locked_edges  # a HALT adds no Locked_Edge
        # No non-HALT command reaches unit1 while latched.
        await h.advance(3.0)
        halt_idx = [c["cmd"] for c in _cmds(h, "unit1")].index("HALT")
        assert all(c["cmd"] == "HALT" for c in _cmds(h, "unit1")[halt_idx:])

        assert (await svc.handle(_control("unit.release", unit_id="unit1"), SIM)).accepted
        assert not h.snapshot().units["unit1"].halt_latch
        out = await svc.handle(_control("unit.recover", unit_id="unit1"), SIM)
        assert out.accepted, out.message
        assert "RECOVER" in [c["cmd"] for c in _cmds(h, "unit1")]
        await h.wait_until(lambda s: s.units["unit1"].status is not UnitStatus.FAULTED, what="recovered")
