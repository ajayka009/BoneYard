"""Unit tests for the WorldStateGraph actor and StalenessMonitor (task 4.4).

The property tests for the reducer (Property 4), Incident uniqueness (Property 5), and staleness
(Property 6) are tasks 4.7-4.9; these are example tests of the actor's transaction, commit,
subscription, mutation, and staleness rules.
"""

from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from contracts.codec import MessageCodec
from contracts.messages import (
    FaultObstacle,
    NodeReached,
    SectorAlert,
    Telemetry,
)
from core_engine.mqtt.transport import SubscribeOnlyTransport
from core_engine.world_state.graph import (
    ApplySectorAlert,
    ApplyUnitMessage,
    AppTick,
    MarkStale,
    Reset,
    SetIncidentStatus,
    WorldStateGraph,
)
from core_engine.world_state.ingress import MqttIngress
from core_engine.world_state.models import (
    AgentTimeoutCause,
    IncidentStatus,
    LockReason,
    UnitStatus,
    WorldSnapshot,
    WorldStateExtension,
)
from core_engine.world_state.staleness import StalenessMonitor
from pydantic import BaseModel, ConfigDict

CODEC = MessageCodec()


def _tel(seq: int, unit: str = "unit1", node: str = "A2", status: str = "MOVING") -> Telemetry:
    return Telemetry(
        unit_id=unit,
        seq=seq,
        ts_ms=seq,
        node=node,
        edge_id="",
        status=status,
        battery_pct=90,
        flight_level_ft=None,
    )


def _alert(trigger: str = "SHORT") -> SectorAlert:
    return SectorAlert(sector="D2", trigger=trigger, ts_ms=1)


def _fault(seq: int, edge: str = "B2_C2", node: str = "B2") -> FaultObstacle:
    return FaultObstacle(
        unit_id="unit1",
        seq=seq,
        ts_ms=seq,
        edge_id=edge,
        node=node,
        flight_level_ft=None,
        cause="SIM_OBSTACLE",
    )


class _CountState(BaseModel):
    model_config = ConfigDict(frozen=True)
    events: int = 0
    status_changes: tuple[str, ...] = ()
    ticks: int = 0
    resets: int = 0


class _CountingExt(WorldStateExtension):
    key: ClassVar[str] = "test.count"
    state_model: ClassVar[type[BaseModel]] = _CountState

    def __init__(self) -> None:
        self.seen_versions: list[int] = []

    def initial(self) -> BaseModel:
        return _CountState()

    def _state(self, draft) -> _CountState:
        return draft.ext(self.key)  # type: ignore[return-value]

    def on_unit_event(self, draft, event) -> None:
        # Hooks see the reducer's changes on the same draft, before the commit.
        self.seen_versions.append(draft.base.version)
        s = self._state(draft)
        draft.set_ext(self.key, s.model_copy(update={"events": s.events + 1}))

    def on_unit_status(self, draft, unit_id, old, new) -> None:
        s = self._state(draft)
        tag = f"{unit_id}:{old.status}->{new.status}:stale={new.stale}"
        draft.set_ext(self.key, s.model_copy(update={"status_changes": (*s.status_changes, tag)}))

    def on_tick(self, draft, now) -> None:
        s = self._state(draft)
        draft.set_ext(self.key, s.model_copy(update={"ticks": s.ticks + 1}))

    def on_reset(self, draft) -> None:
        s = self._state(draft)
        draft.set_ext(self.key, s.model_copy(update={"resets": s.resets + 1}))


class _BrokenExt(WorldStateExtension):
    key: ClassVar[str] = "test.broken"
    state_model: ClassVar[type[BaseModel]] = _CountState

    def initial(self) -> BaseModel:
        return _CountState()

    def on_unit_event(self, draft, event) -> None:
        draft.set_ext(self.key, _CountState(events=99))
        draft.lock_edge("A1_A2", LockReason.LOCK_CORRIDOR)
        raise RuntimeError("boom")


@pytest.fixture
async def world():
    clock = FakeClock(100.0)
    ext = _CountingExt()
    g = WorldStateGraph(clock, [ext], run_id="r1")
    g.start()
    yield g, clock, ext
    await g.aclose()


async def test_each_applied_message_is_one_commit(world):
    g, _, _ = world
    changes = g.subscribe_changes()
    r = await g.submit(ApplyUnitMessage(_tel(1, node="B2"), 100.0))
    assert r.committed and r.version == 1 and g.current().version == 1
    assert g.current().units["unit1"].node == "B2"
    change = await changes.__anext__()
    assert change.version == 1 and change.snapshot is g.current()


async def test_discarded_message_commits_nothing(world):
    g, _, _ = world
    await g.submit(ApplyUnitMessage(_tel(5), 100.0))
    before = g.current()
    r = await g.submit(ApplyUnitMessage(_tel(5, node="C2"), 101.0))
    assert not r.committed and r.ok and g.current() is before
    assert r.logs[0].event == "MESSAGE_DISCARDED"


async def test_every_subscriber_gets_every_commit_in_order(world):
    g, _, _ = world
    a, b = g.subscribe_changes(), g.subscribe_changes()
    for seq in range(1, 6):
        await g.submit(ApplyUnitMessage(_tel(seq), 100.0 + seq))
    for sub in (a, b):
        versions = [(await sub.__anext__()).version for _ in range(5)]
        assert versions == [1, 2, 3, 4, 5]
    a.close()
    with pytest.raises(StopAsyncIteration):
        await a.__anext__()


async def test_triggers_are_published_after_commit(world):
    g, _, _ = world
    triggers = g.subscribe_triggers()
    await g.submit(ApplyUnitMessage(_fault(1), 100.0))
    t = await triggers.__anext__()
    assert t.kind == "FAULT_OBSTACLE" and t.unit_id == "unit1"
    s = g.current()
    assert s.units["unit1"].status is UnitStatus.FAULTED
    assert s.locked_edges == {"B2_C2": LockReason.FAULT_OBSTACLE}


async def test_extension_hooks_run_on_the_same_draft(world):
    g, _, ext = world
    await g.submit(ApplyUnitMessage(_tel(1), 100.0))  # MOVING
    r = await g.submit(ApplyUnitMessage(_fault(2), 101.0))
    assert r.version == 2  # reducer change and hook changes in one commit
    state = g.current().ext["test.count"]
    assert state.events == 1  # telemetry is not an event; the fault is
    assert state.status_changes[-1] == "unit1:MOVING->FAULTED:stale=False"
    assert ext.seen_versions == [1]


async def test_failing_hook_is_rolled_back_but_core_change_commits():
    g = WorldStateGraph(FakeClock(), [_CountingExt(), _BrokenExt()])
    g.start()
    try:
        r = await g.submit(ApplyUnitMessage(_fault(1), 1.0))
        s = g.current()
        assert r.committed and s.locked_edges == {"B2_C2": LockReason.FAULT_OBSTACLE}
        assert s.ext["test.broken"].events == 0  # rolled back
        assert s.ext["test.count"].events == 1  # other hooks kept
        assert any(log.event == "EXTENSION_HOOK_FAILED" for log in r.logs)
    finally:
        await g.aclose()


async def test_incident_ids_stay_unique_across_reset(world):
    g, _, _ = world
    r1 = await g.submit(ApplySectorAlert(_alert(), 100.0))
    dup = await g.submit(ApplySectorAlert(_alert("LONG"), 101.0))
    assert not dup.committed  # 1.8: one Open_Incident per Sector
    await g.submit(Reset())
    r2 = await g.submit(ApplySectorAlert(_alert(), 102.0))
    assert list(r1.snapshot.incidents) == ["INC-r1-1"]
    assert list(r2.snapshot.incidents) == ["INC-r1-2"]


async def test_reset_restores_canonical_state_and_clears_latches(world):
    g, _, _ = world
    await g.submit(ApplyUnitMessage(_fault(1), 100.0))
    await g.submit(ApplySectorAlert(_alert(), 100.0))
    # Simulate a latch set by a later task's SetHaltLatch mutation.
    s = g.current()
    latched = s.model_copy(
        update={
            "units": {
                **s.units,
                "unit2": s.units["unit2"].model_copy(update={"halt_latch": True}),
            }
        }
    )
    g._snapshot = latched  # test-only: SetHaltLatch arrives in task 11.6
    r = await g.submit(Reset())
    s = g.current()
    assert r.committed and s.version == latched.version + 1
    assert s.locked_edges == {} and s.incidents == {}
    assert {
        u: (st.node, st.status, st.halt_latch, st.recovery_pending) for u, st in s.units.items()
    } == {
        "unit1": ("A1", UnitStatus.IDLE, False, None),
        "unit2": ("A4", UnitStatus.IDLE, False, None),
    }
    assert s.ext["test.count"].resets == 1 and s.ext["test.count"].events == 0
    assert g.reset_count == 1


async def test_set_incident_status_rules(world):
    g, _, _ = world
    await g.submit(ApplySectorAlert(_alert(), 100.0))
    iid = "INC-r1-1"
    bad = await g.submit(SetIncidentStatus(iid, IncidentStatus.AGENT_TIMEOUT))
    assert not bad.ok and not bad.committed
    r = await g.submit(
        SetIncidentStatus(iid, IncidentStatus.AGENT_TIMEOUT, AgentTimeoutCause.LLM_TIMEOUT)
    )
    inc = g.current().incidents[iid]
    assert r.committed and (inc.status, inc.timeout_cause) == (
        IncidentStatus.AGENT_TIMEOUT,
        AgentTimeoutCause.LLM_TIMEOUT,
    )
    r = await g.submit(SetIncidentStatus(iid, IncidentStatus.IN_PROGRESS))
    assert g.current().incidents[iid].timeout_cause is None
    for status in (IncidentStatus.COMPLETE, IncidentStatus.CANCELLED):
        assert not (await g.submit(SetIncidentStatus(iid, status))).ok
    assert not (await g.submit(SetIncidentStatus("INC-nope", IncidentStatus.OPEN))).ok


async def test_terminal_incident_is_never_changed():
    s0 = WorldStateGraph(FakeClock()).current()
    from core_engine.world_state.models import Incident

    done = Incident(
        incident_id="INC-x-1",
        sector="D2",
        trigger="SHORT",
        created_at=0.0,
        status=IncidentStatus.COMPLETE,
    )
    g = WorldStateGraph(FakeClock(), initial=s0.model_copy(update={"incidents": {"INC-x-1": done}}))
    g.start()
    try:
        r = await g.submit(SetIncidentStatus("INC-x-1", IncidentStatus.OPEN))
        assert not r.ok and g.current().incidents["INC-x-1"].status is IncidentStatus.COMPLETE
    finally:
        await g.aclose()


async def test_app_tick_routes_to_extension(world):
    g, _, _ = world
    r = await g.submit(AppTick("test.count", 101.0))
    assert r.committed and g.current().ext["test.count"].ticks == 1
    assert not (await g.submit(AppTick("nope", 101.0))).ok


async def test_mark_stale_skips_when_telemetry_arrived_meanwhile(world):
    g, _, _ = world
    await g.submit(ApplyUnitMessage(_tel(1), 100.0))
    r = await g.submit(MarkStale("unit1", observed_telemetry_at=99.0))
    assert not r.committed and not g.current().units["unit1"].stale


async def test_ingress_feeds_the_actor(world):
    g, clock, _ = world
    ingress = MqttIngress(SubscribeOnlyTransport(InMemoryBroker().client()), CODEC, g.ingest, clock)
    payload = CODEC.serialize(
        "fleet/units/unit2/event", NodeReached(unit_id="unit2", seq=1, ts_ms=1, node="A3")
    )
    await ingress.handle("fleet/units/unit2/event", payload)
    await ingress.handle(
        "fleet/sectors/D2/alert", CODEC.serialize("fleet/sectors/D2/alert", _alert())
    )
    s = g.current()
    assert s.units["unit2"].node == "A3" and len(s.incidents) == 1 and s.version == 2


# --- StalenessMonitor --------------------------------------------------------


async def _staleness_setup():
    clock = FakeClock(0.0)
    ext = _CountingExt()
    g = WorldStateGraph(clock, [ext])
    g.start()
    mon = StalenessMonitor(g, clock)
    triggers = g.subscribe_triggers()
    return clock, g, mon, triggers


async def test_unit_goes_stale_after_3s_and_status_is_unchanged():
    clock, g, mon, triggers = await _staleness_setup()
    mon.start()
    try:
        await g.submit(ApplyUnitMessage(_tel(1), 0.0))
        await g.submit(ApplyUnitMessage(_tel(1, unit="unit2", status="IDLE", node="A4"), 0.0))
        await clock.advance_and_settle(3.0, step=0.25)
        assert not g.current().units["unit1"].stale  # exactly 3 s: not Stale yet
        await clock.advance_and_settle(0.5, step=0.25)
        u = g.current().units["unit1"]
        assert u.stale and u.status is UnitStatus.MOVING
        kinds = {(t.kind, t.unit_id) for t in [await triggers.__anext__() for _ in range(2)]}
        assert kinds == {("STALE", "unit1"), ("STALE", "unit2")}
        assert "unit1:MOVING->MOVING:stale=True" in g.current().ext["test.count"].status_changes
        # Telemetry clears Stale (1.9), and the Unit goes Stale again only after another 3 s.
        await g.submit(ApplyUnitMessage(_tel(2), clock.now()))
        assert not g.current().units["unit1"].stale
        await clock.advance_and_settle(2.9, step=0.25)
        assert not g.current().units["unit1"].stale
        await clock.advance_and_settle(0.6, step=0.25)
        assert g.current().units["unit1"].stale
    finally:
        await mon.aclose()
        await g.aclose()


async def test_never_heard_unit_goes_stale_and_baseline_restarts_on_reset():
    clock, g, mon, _ = await _staleness_setup()
    try:
        await mon.check()  # baseline at t=0
        clock.advance(3.1)
        assert set(await mon.check()) == {"unit1", "unit2"}
        await g.submit(Reset())
        assert not g.current().units["unit1"].stale
        assert await mon.check() == []  # new baseline at t=3.1
        clock.advance(2.0)
        assert await mon.check() == []
        clock.advance(1.5)
        assert set(await mon.check()) == {"unit1", "unit2"}
    finally:
        await g.aclose()


async def test_closed_graph_rejects_submit():
    g = WorldStateGraph(FakeClock())
    g.start()
    await g.aclose()
    with pytest.raises(RuntimeError):
        await g.submit(Reset())
    assert isinstance(g.current(), WorldSnapshot)
    await asyncio.sleep(0)
