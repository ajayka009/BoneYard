"""Tests for wiring the Demo_Scenario_Runner into ControlService and the composition root
(task 13.3; Requirements 22.3, 22.4, 22.11, 22.12, 22.15, 22.17, 11.5).

The SIM tests run the full stack through `ScenarioHarness` (InMemoryBroker, FakeClock, no LLM,
so the test plugin's Scripted_Fallback_Policy drives the Foreman).
"""

from __future__ import annotations

from collections.abc import Callable

from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scenario import ScenarioHarness
from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.actions.models import ReasonCode
from core_engine.container import build_engine
from core_engine.operator.controls import ControlService
from core_engine.scenarios.actions import Kill, PlaceObstacle, Reset, TriggerAlert
from core_engine.scenarios.port import ScenarioActionPort
from core_engine.scenarios.spec import DemoScenarioSpec, RunStatus, ScenarioStatus, ScenarioStep
from core_engine.settings import BoneyardSettings, RunMode
from ui_components.server import ControlSession

ALERT = DemoScenarioSpec(
    id="alert_then_incident",
    title="Alert creates an Incident",
    description="Raise a SHORT alert and wait for the Incident.",
    steps=(
        ScenarioStep("Trigger D2 alert", action=TriggerAlert("SHORT")),
        ScenarioStep("Wait for the Incident", wait_for=lambda s: len(s.incidents) == 1),
    ),
)

NEVER = DemoScenarioSpec(
    id="never",
    title="Waits forever",
    description="Second step never holds.",
    steps=(
        ScenarioStep("Never holds", wait_for=lambda s: False, action=PlaceObstacle("B2_C2"),
                     timeout_s=7200),
    ),
)

CATALOGUE = (ALERT, NEVER)


def _plugin(settings: BoneyardSettings) -> CoreTestPlugin:
    return CoreTestPlugin(settings, demo_scenarios=CATALOGUE)


async def _until(h: ScenarioHarness, pred: Callable[[ScenarioStatus], bool], what: str) -> ScenarioStatus:
    for _ in range(400):
        status = h.engine.scenarios.status()
        if pred(status):
            return status
        await h.advance(0.05)
    raise AssertionError(f"timed out waiting for {what}; last status {h.engine.scenarios.status()}")


async def test_engine_wires_one_shared_runner_with_controlservice_as_port() -> None:
    async with ScenarioHarness(_plugin) as h:
        svc: ControlService = h.engine.controls
        assert isinstance(svc, ScenarioActionPort)
        assert svc.scenarios is h.engine.scenarios
        assert h.engine.scenarios.enabled
        assert [s.id for s in h.engine.scenarios.catalogue()] == ["alert_then_incident", "never"]
        assert svc.scenario_status().status is RunStatus.IDLE


async def test_run_scenario_completes_through_the_judge_handlers() -> None:
    async with ScenarioHarness(_plugin) as h:
        svc: ControlService = h.engine.controls
        await h.advance(1.0)
        out = await svc.run_scenario("alert_then_incident", session="judge-1")
        assert (out.accepted, out.reason_code) == (True, ReasonCode.ACCEPTED)
        status = await _until(h, lambda s: s.status is not RunStatus.RUNNING, "terminal status")
        assert status.status is RunStatus.COMPLETED, status
        assert len(h.snapshot().incidents) == 1
        assert h.simulator.wayside.led == "RED"


async def test_bad_scenario_ids_are_rejected_and_change_nothing() -> None:
    async with ScenarioHarness(_plugin) as h:
        svc: ControlService = h.engine.controls
        before = h.snapshot()
        for sid in (None, 42, "nope"):
            out = await svc.run_scenario(sid, session="judge-1")
            assert (out.accepted, out.reason_code) == (False, ReasonCode.BAD_ARGUMENT), sid
        assert svc.scenario_status().status is RunStatus.IDLE
        assert h.snapshot().version == before.version


async def test_cancel_with_nothing_running_is_a_noop() -> None:
    async with ScenarioHarness(_plugin) as h:
        svc: ControlService = h.engine.controls
        out = await svc.cancel_scenario(session="judge-1")
        assert out.accepted and out.reason_code is ReasonCode.ACCEPTED
        assert svc.scenario_status() == ScenarioStatus.idle()


async def test_cancel_and_replace_and_judge_reset_cancel_a_running_run() -> None:
    async with ScenarioHarness(_plugin) as h:
        svc: ControlService = h.engine.controls
        sub = h.engine.scenarios.subscribe_status()
        assert (await svc.run_scenario("never", session="j1")).accepted
        await _until(h, lambda s: s.step_index == 2, "step 2 waiting")

        # A new run (from another session) cancels and replaces the running one (22.11, 22.17).
        assert (await svc.run_scenario("never", session="j2")).accepted
        await _until(h, lambda s: s.step_index == 2, "replacement at step 2")
        seen: list[ScenarioStatus] = []
        while sub.pending():
            seen.append(await sub.__anext__())
        assert RunStatus.CANCELLED in [s.status for s in seen]

        # A Judge reset cancels the running scenario first.
        out = await svc.apply(Reset(), session="j1", origin="JUDGE")
        assert out.accepted
        assert svc.scenario_status().status is RunStatus.CANCELLED
        await h.advance(1.0)
        assert svc.scenario_status().status is RunStatus.CANCELLED
        assert h.simulator.placed_obstacles == frozenset()

        # Explicit cancel of a run.
        assert (await svc.run_scenario("never", session="j1")).accepted
        await _until(h, lambda s: s.step_index == 2, "step 2 again")
        out = await svc.cancel_scenario(session="j1")
        assert out.accepted and "cancelled" in out.message
        assert svc.scenario_status().status is RunStatus.CANCELLED
        sub.close()


async def test_execute_checks_the_guard_inside_the_lock_and_uses_judge_validation() -> None:
    async with ScenarioHarness(_plugin) as h:
        svc: ControlService = h.engine.controls
        skipped = await svc.execute(PlaceObstacle("B2_C2"), origin="RUNNER", guard=lambda: False)
        assert skipped.skipped and not skipped.accepted
        assert h.simulator.placed_obstacles == frozenset()

        def guard() -> bool:
            assert svc.control_lock.locked()  # evaluated while the control lock is held
            return True

        ok = await svc.execute(PlaceObstacle("B2_C2"), origin="RUNNER", guard=guard)
        assert ok.accepted and not ok.skipped
        assert h.simulator.placed_obstacles == frozenset({"B2_C2"})

        bad = await svc.execute(Kill("unit9"), origin="RUNNER", guard=lambda: True)
        judge = await svc.apply(Kill("unit9"), session="j", origin="JUDGE")
        assert (bad.accepted, bad.reason_code) == (False, judge.reason_code.value)
        assert bad.message == judge.message


async def test_runner_reset_does_not_cancel_its_run() -> None:
    async with ScenarioHarness(_plugin) as h:
        svc: ControlService = h.engine.controls
        assert (await svc.run_scenario("never", session="j1")).accepted
        await _until(h, lambda s: s.step_index == 2, "past the runner's reset")
        assert svc.scenario_status().status is RunStatus.RUNNING


async def test_hardware_runner_has_no_port_and_scenario_controls_are_sim_disabled() -> None:
    settings = BoneyardSettings.load(
        {"BONEYARD_RUN_MODE": "HARDWARE", "BONEYARD_APP": "app1", "BONEYARD_OPERATOR_TOKEN": "x" * 40}
    )
    engine = build_engine(settings, _plugin(settings), InMemoryBroker().client, FakeClock(), None,
                          web_dist=None)
    assert engine.settings.RUN_MODE is RunMode.HARDWARE
    assert not engine.scenarios.enabled
    assert [s.id for s in engine.scenarios.catalogue()] == ["alert_then_incident", "never"]
    session = ControlSession("op", RunMode.HARDWARE, True)
    run = await engine.controls.run_scenario("never", session=session.session_id)
    cancel = await engine.controls.cancel_scenario(session=session.session_id)
    assert run.reason_code is ReasonCode.SIM_DISABLED
    assert cancel.reason_code is ReasonCode.SIM_DISABLED
    assert engine.scenarios.status().status is RunStatus.IDLE
    await engine.scenarios.aclose()
    await engine.world.aclose()
