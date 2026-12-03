"""Unit tests for the DemoScenarioRunner (task 13.2; Requirements 22.3, 22.5-22.11, 22.16,
22.18, 22.19).

The runner is driven with a recording fake `ScenarioActionPort`, a FakeClock, and either a
small fake change source or the real WorldStateGraph.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import SectorAlert
from core_engine.scenarios.actions import Kill, PlaceObstacle, Reset, ScenarioAction, TriggerAlert
from core_engine.scenarios.port import ControlResult
from core_engine.scenarios.predicates import incident_is
from core_engine.scenarios.runner import DemoScenarioRunner
from core_engine.scenarios.spec import (
    RESET_STEP_LABEL,
    DemoScenarioSpec,
    RunStatus,
    ScenarioStatus,
    ScenarioStep,
)
from core_engine.world_state import graph as wsg
from core_engine.world_state.models import Incident, IncidentStatus, WorldSnapshot, initial_snapshot


async def settle(rounds: int = 10) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


@dataclass(frozen=True)
class _Change:
    snapshot: WorldSnapshot


class FakeWorld:
    """Commits whole snapshots and delivers each one to every change subscriber in order."""

    def __init__(self) -> None:
        self._snap = initial_snapshot()
        self._subs: list[wsg.Subscription[Any]] = []

    def current(self) -> WorldSnapshot:
        return self._snap

    def subscribe_changes(self) -> wsg.Subscription[Any]:
        return wsg.Subscription(self._subs)

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    def commit(self, snap: WorldSnapshot) -> None:
        self._snap = snap.model_copy(update={"version": self._snap.version + 1})
        for s in list(self._subs):
            s._put(_Change(self._snap))

    def set_incident(self, status: IncidentStatus, iid: str = "INC-1") -> None:
        inc = Incident(incident_id=iid, sector="D2", trigger="SHORT", created_at=1.0, status=status)
        self.commit(self._snap.model_copy(update={"incidents": {iid: inc}}))

    def move_unit1(self, node: str) -> None:
        u = self._snap.units["unit1"].model_copy(update={"node": node, "edge": None})
        self.commit(self._snap.model_copy(update={"units": {**self._snap.units, "unit1": u}}))

    def reset(self) -> None:
        self.commit(initial_snapshot())


class RecordingPort:
    """Records executed actions with the generation guard state; a `Reset` resets the world."""

    def __init__(self, world: FakeWorld | None = None) -> None:
        self.world = world
        self.calls: list[ScenarioAction] = []
        self.skipped: list[ScenarioAction] = []
        self.results: dict[type, ControlResult] = {}
        self.block: asyncio.Event | None = None
        self.raise_on: type | None = None
        self.last_guard: Callable[[], bool] | None = None

    async def execute(
        self, action: ScenarioAction, *, origin: str, guard: Callable[[], bool]
    ) -> ControlResult:
        assert origin == "RUNNER"
        self.last_guard = guard
        if self.block is not None:
            await self.block.wait()  # stands in for waiting on the control lock
        if not guard():
            self.skipped.append(action)
            return ControlResult.skip()
        if self.raise_on is not None and isinstance(action, self.raise_on):
            raise RuntimeError("boom")
        self.calls.append(action)
        if isinstance(action, Reset) and self.world is not None:
            self.world.reset()
        return self.results.get(type(action), ControlResult.ok())


def at_b2(s: WorldSnapshot) -> bool:
    return s.units["unit1"].node == "B2"


def make_spec(*steps: ScenarioStep, sid: str = "demo") -> DemoScenarioSpec:
    return DemoScenarioSpec(id=sid, title=f"Title {sid}", description="d", steps=steps)


DEMO = make_spec(
    ScenarioStep("Trigger alert", action=TriggerAlert("SHORT")),
    ScenarioStep("Place obstacle", wait_for=at_b2, action=PlaceObstacle("B2_C2"), timeout_s=120),
    ScenarioStep("Wait for completion", wait_for=lambda s: incident_is(s, "COMPLETE"), timeout_s=120),
)


@pytest.fixture
def env() -> tuple[FakeWorld, FakeClock, RecordingPort]:
    world = FakeWorld()
    return world, FakeClock(), RecordingPort(world)


def runner_for(env: Any, *specs: DemoScenarioSpec) -> DemoScenarioRunner:
    world, clock, port = env
    return DemoScenarioRunner(specs or (DEMO,), world, clock, port)


# --- controls -----------------------------------------------------------------


async def test_idle_until_first_run(env: Any) -> None:
    r = runner_for(env)
    assert r.status() == ScenarioStatus.idle()
    assert r.cancel() == ScenarioStatus.idle()  # no-op when nothing runs (22.12)
    assert [s.id for s in r.catalogue()] == ["demo"]


async def test_reset_status_returns_to_idle_after_a_reset(env: Any) -> None:
    r = runner_for(env)
    assert r.start("demo").accepted
    await settle()
    assert r.cancel().status is RunStatus.CANCELLED
    r.reset_status()
    assert r.status() == ScenarioStatus.idle()
    assert r.cancel() == ScenarioStatus.idle()


@pytest.mark.parametrize("bad", [None, 42, "nope"])
async def test_bad_scenario_ids_rejected(env: Any, bad: object) -> None:
    r = runner_for(env)
    res = r.start(bad)
    assert not res.accepted and res.reason_code == "BAD_ARGUMENT"
    assert r.status() == ScenarioStatus.idle()
    assert env[2].calls == []


async def test_disabled_without_port(env: Any) -> None:
    world, clock, _ = env
    r = DemoScenarioRunner([DEMO], world, clock, None)
    res = r.start("demo")
    assert res.reason_code == "SIM_DISABLED"
    assert r.status() == ScenarioStatus.idle()


# --- happy path ---------------------------------------------------------------


async def test_full_run_completes_in_order(env: Any) -> None:
    world, clock, port = env
    r = runner_for(env)
    sub = r.subscribe_status()
    assert r.start("demo").accepted
    assert r.status().status is RunStatus.RUNNING
    assert (r.status().step_index, r.status().step_label) == (1, RESET_STEP_LABEL)
    await settle()
    assert port.calls == [Reset(), TriggerAlert("SHORT")]
    assert r.status().step_index == 3  # waiting for unit1 at B2
    world.move_unit1("A2")
    await settle()
    assert port.calls == [Reset(), TriggerAlert("SHORT")]
    world.move_unit1("B2")
    await settle()
    assert port.calls[-1] == PlaceObstacle("B2_C2")  # no Clock advance needed (22.5)
    world.set_incident(IncidentStatus.IN_PROGRESS)
    world.set_incident(IncidentStatus.WAITING_FOR_UNIT)  # never fails fast (D17 (b))
    await settle()
    assert r.status().status is RunStatus.RUNNING
    world.set_incident(IncidentStatus.COMPLETE)
    await settle()
    final = r.status()
    assert final.status is RunStatus.COMPLETED and final.error is None
    assert (final.step_index, final.total_steps) == (4, 4)
    seen = []
    while sub.pending():
        seen.append(await sub.__anext__())
    assert [(s.status, s.step_index) for s in seen] == [
        (RunStatus.RUNNING, 1), (RunStatus.RUNNING, 2), (RunStatus.RUNNING, 3),
        (RunStatus.RUNNING, 4), (RunStatus.COMPLETED, 4),
    ]
    await settle()
    assert world.subscribers == 0  # waits and watcher released their subscriptions
    # Each action executed exactly once (22.18); terminal status kept (22.19).
    assert len(port.calls) == 3
    assert r.cancel().status is RunStatus.COMPLETED


async def test_wait_for_holding_on_current_snapshot(env: Any) -> None:
    world, _, port = env
    spec = make_spec(ScenarioStep("Already true", wait_for=lambda s: True, action=Kill("unit1")))
    r = runner_for(env, spec)
    r.start("demo")
    await settle()
    assert port.calls == [Reset(), Kill("unit1")]
    assert r.status().status is RunStatus.COMPLETED


# --- failure paths ------------------------------------------------------------


async def test_step_timeout_fails_run(env: Any) -> None:
    world, clock, port = env
    r = runner_for(env)
    r.start("demo")
    await settle()
    await clock.advance_and_settle(119.9)
    assert r.status().status is RunStatus.RUNNING
    await clock.advance_and_settle(0.2)
    st = r.status()
    assert st.status is RunStatus.FAILED
    assert st.error == "Step 3 'Place obstacle': timed out after 120 s"
    world.move_unit1("B2")
    await settle()
    assert PlaceObstacle("B2_C2") not in port.calls


async def test_rejected_action_fails_run(env: Any) -> None:
    _, _, port = env
    port.results[TriggerAlert] = ControlResult.rejected("BAD_ARGUMENT", "wayside is red")
    r = runner_for(env)
    r.start("demo")
    await settle()
    st = r.status()
    assert st.status is RunStatus.FAILED
    assert st.error == "Step 2 'Trigger alert': BAD_ARGUMENT wayside is red"


async def test_predicate_error_fails_run(env: Any) -> None:
    def bad(_: WorldSnapshot) -> bool:
        raise KeyError("unit9")

    r = runner_for(env, make_spec(ScenarioStep("Broken", wait_for=bad)))
    r.start("demo")
    await settle()
    st = r.status()
    assert st.status is RunStatus.FAILED
    assert st.error is not None and st.error.startswith("Step 2 'Broken': wait_for raised KeyError")


@pytest.mark.parametrize(
    "status",
    [IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT, IncidentStatus.CANCELLED],
)
async def test_fail_fast_on_scenario_incident(env: Any, status: IncidentStatus) -> None:
    world, _, port = env
    r = runner_for(env)
    r.start("demo")
    await settle()
    world.set_incident(status)
    await settle()
    st = r.status()
    assert st.status is RunStatus.FAILED
    assert st.error == f"Step 3 'Place obstacle': Scenario_Incident entered {status.value}"
    world.move_unit1("B2")
    await settle()
    assert PlaceObstacle("B2_C2") not in port.calls


async def test_stale_incident_before_reset_does_not_fail(env: Any) -> None:
    world, _, port = env
    world.set_incident(IncidentStatus.NEEDS_OPERATOR)  # left over from an earlier run
    r = runner_for(env)
    r.start("demo")
    await settle()
    assert r.status().status is RunStatus.RUNNING  # reset cleared it; watcher armed after step 1


async def test_unexpected_port_error_fails_run(env: Any) -> None:
    _, _, port = env
    port.raise_on = TriggerAlert
    r = runner_for(env)
    r.start("demo")
    await settle()
    st = r.status()
    assert st.status is RunStatus.FAILED
    assert st.error is not None and "RuntimeError" in st.error


# --- cancellation ---------------------------------------------------------------


async def test_cancel_during_wait_executes_nothing_more(env: Any) -> None:
    world, _, port = env
    r = runner_for(env)
    r.start("demo")
    await settle()
    st = r.cancel()
    assert st.status is RunStatus.CANCELLED and st.step_index == 3
    world.move_unit1("B2")
    await settle()
    assert port.calls == [Reset(), TriggerAlert("SHORT")]
    assert r.status().status is RunStatus.CANCELLED


async def test_cancel_while_action_waits_for_lock_skips_it(env: Any) -> None:
    world, _, port = env
    r = runner_for(env)
    r.start("demo")
    await settle()
    port.block = asyncio.Event()
    world.move_unit1("B2")  # predicate holds; action is now waiting for the "lock"
    await settle()
    guard = port.last_guard
    assert guard is not None and guard()
    r.cancel()
    # The guard is false as soon as cancel() returns, even before the task's CancelledError
    # is delivered, so a port evaluating it under the control lock executes nothing (22.11).
    assert not guard()
    port.block.set()
    await settle()
    assert PlaceObstacle("B2_C2") not in port.calls
    assert r.status().status is RunStatus.CANCELLED


async def test_new_run_cancels_and_replaces_running_run(env: Any) -> None:
    world, _, port = env
    other = make_spec(ScenarioStep("Kill", wait_for=at_b2, action=Kill("unit1")), sid="other")
    r = runner_for(env, DEMO, other)
    sub = r.subscribe_status()
    r.start("demo")
    await settle()
    assert r.start("other").accepted
    statuses = []
    while sub.pending():
        statuses.append(await sub.__anext__())
    cancelled = [s for s in statuses if s.status is RunStatus.CANCELLED]
    assert len(cancelled) == 1 and cancelled[0].scenario_id == "demo"
    assert statuses.index(cancelled[0]) < statuses.index(
        next(s for s in statuses if s.scenario_id == "other")
    )
    await settle()
    world.move_unit1("B2")
    await settle()
    # Only the new run acted on the change: Kill, not PlaceObstacle.
    assert PlaceObstacle("B2_C2") not in port.calls
    assert port.calls[-1] == Kill("unit1")
    assert r.status().scenario_id == "other" and r.status().status is RunStatus.COMPLETED


# --- real WorldStateGraph -------------------------------------------------------


class GraphPort:
    """Applies Reset and TriggerAlert to a real WorldStateGraph."""

    def __init__(self, graph: wsg.WorldStateGraph, clock: FakeClock) -> None:
        self.graph = graph
        self.clock = clock
        self.calls: list[ScenarioAction] = []

    async def execute(
        self, action: ScenarioAction, *, origin: str, guard: Callable[[], bool]
    ) -> ControlResult:
        if not guard():
            return ControlResult.skip()
        self.calls.append(action)
        if isinstance(action, Reset):
            await self.graph.submit(wsg.Reset())
        elif isinstance(action, TriggerAlert):
            msg = SectorAlert(sector="D2", trigger=action.trigger, ts_ms=1)
            await self.graph.submit(wsg.ApplySectorAlert(msg, self.clock.now()))
        return ControlResult.ok()


async def test_runner_against_real_world_state_graph() -> None:
    clock = FakeClock(start=10.0)
    graph = wsg.WorldStateGraph(clock)
    graph.start()
    try:
        port = GraphPort(graph, clock)
        spec = make_spec(
            ScenarioStep("Trigger alert", action=TriggerAlert("LONG")),
            ScenarioStep("Incident open", wait_for=lambda s: incident_is(s, "OPEN"), timeout_s=5),
        )
        r = DemoScenarioRunner([spec], graph, clock, port)
        r.start("demo")
        for _ in range(50):
            await asyncio.sleep(0)
            if r.status().is_terminal:
                break
        assert r.status().status is RunStatus.COMPLETED
        assert port.calls == [Reset(), TriggerAlert("LONG")]
    finally:
        await graph.aclose()
