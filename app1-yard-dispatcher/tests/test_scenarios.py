"""App 1 demo presets (task 19.1; Requirements 23.1, 23.2, 23.6, 21.15).

Two groups of checks:

- Catalogue validity: the plugin's `demo_scenarios()` returns the two presets in registration
  order, every one passes the core `validate_catalogue`, and every timeout follows 23.6.
- End to end: each preset runs through the real engine (`ScenarioHarness`, SIM mode, `FakeClock`,
  `InMemoryBroker`, and no chat model, so the App 1 Scripted_Fallback_Policy drives the Foreman).
  The run starts with `sim.run_scenario` over the Dashboard WebSocket, the way the Judge_Control_Bar
  starts it. Each run must reach `COMPLETED` with the Scenario_Incident `COMPLETE` and no
  `UNGATED_ACTION` logged. Each also checks the preset's own outcome.

No LLM, network, or device is used (21.8).
"""

from __future__ import annotations

import pytest
from boneyard_testkit.scenario import ScenarioHarness, harness_settings
from core_engine.scenarios.spec import DemoScenarioSpec, RunStatus
from core_engine.scenarios.validation import validate_catalogue
from core_engine.settings import BoneyardSettings
from yard_dispatcher.plugin import YardDispatcherPlugin
from yard_dispatcher.scenarios import D2_OBSTACLE_FAILOVER, LWT_POWER_LOSS, WAIT_TIMEOUT_S
from yard_dispatcher.state import manifests_of

EXPECTED_IDS = ("d2_obstacle_failover", "lwt_power_loss")


def _plugin(settings: BoneyardSettings) -> YardDispatcherPlugin:
    return YardDispatcherPlugin(settings)


# --- catalogue -------------------------------------------------------------------------------


def test_plugin_returns_both_presets_in_registration_order() -> None:
    catalogue = tuple(_plugin(harness_settings()).demo_scenarios())
    assert tuple(spec.id for spec in catalogue) == EXPECTED_IDS
    assert catalogue == (D2_OBSTACLE_FAILOVER, LWT_POWER_LOSS)


def test_catalogue_passes_core_validation() -> None:
    catalogue = _plugin(harness_settings()).demo_scenarios()
    assert validate_catalogue(catalogue) == []


def test_titles_and_descriptions_match_the_design() -> None:
    by_id = {spec.id: spec for spec in _plugin(harness_settings()).demo_scenarios()}
    assert by_id["d2_obstacle_failover"].title == "D2 Heavy Manifest & Obstacle Failover"
    assert by_id["lwt_power_loss"].title == "LWT Power-Loss Failover"
    for spec in by_id.values():
        assert spec.description.strip()


@pytest.mark.parametrize("spec", [D2_OBSTACLE_FAILOVER, LWT_POWER_LOSS], ids=lambda s: s.id)
def test_step_labels_actions_and_timeouts(spec: DemoScenarioSpec) -> None:
    # Three steps each, after the runner's own reset (23.1, 23.2).
    assert len(spec.steps) == 3
    for step in spec.steps:
        assert 1 <= len(step.label) <= 80
        if step.wait_for is not None:
            assert step.timeout_s == WAIT_TIMEOUT_S  # 23.6: 120 s for every wait step
        else:
            assert step.action is not None
    assert spec.steps[-1].wait_for is not None  # last step waits for delivery


def test_preset_labels_are_the_design_labels() -> None:
    assert [s.label for s in D2_OBSTACLE_FAILOVER.steps] == [
        "Trigger HEAVY manifest alert at D2",
        "Place obstacle on B2_C2",
        "Wait for delivery to complete",
    ]
    assert [s.label for s in LWT_POWER_LOSS.steps] == [
        "Trigger STANDARD manifest alert at D2",
        "Cut power to Loco-01",
        "Wait for delivery to complete",
    ]


# --- end to end ------------------------------------------------------------------------------


async def _run_preset(spec: DemoScenarioSpec) -> ScenarioHarness:
    """Start `spec` over the Dashboard WebSocket and wait for the run to finish."""
    harness = ScenarioHarness(_plugin, settings=harness_settings())
    await harness.start()
    client = await harness.connect_ws()
    client.send({"type": "sim.run_scenario", "scenario_id": spec.id})
    await harness.wait_until(
        lambda _s: harness.engine.scenarios.status().is_terminal,
        timeout_s=WAIT_TIMEOUT_S * 3,
        what=f"scenario {spec.id} to finish",
    )
    await client.close()
    return harness


@pytest.mark.parametrize("spec", [D2_OBSTACLE_FAILOVER, LWT_POWER_LOSS], ids=lambda s: s.id)
async def test_preset_runs_to_completed(spec: DemoScenarioSpec) -> None:
    harness = await _run_preset(spec)
    try:
        status = harness.engine.scenarios.status()
        assert status.status is RunStatus.COMPLETED, status
        assert status.scenario_id == spec.id
        assert status.step_index == status.total_steps == 1 + len(spec.steps)

        incident = harness.incidents()[-1]
        assert str(incident.status) == "COMPLETE"
        assert harness.ungated_entries() == []
    finally:
        await harness.close()


async def test_d2_obstacle_failover_hands_custody_to_unit2_over_the_fault() -> None:
    harness = await _run_preset(D2_OBSTACLE_FAILOVER)
    try:
        snapshot = harness.snapshot()
        assert snapshot.locked_edges.get("B2_C2") == "FAULT_OBSTACLE"
        manifest = next(iter(manifests_of(snapshot).manifests.values()))
        assert manifest.custody_unit == "unit2"
        assert manifest.delivered
        assert manifest.cls == "HEAVY"
    finally:
        await harness.close()


async def test_lwt_power_loss_hands_custody_to_unit2_after_offline() -> None:
    harness = await _run_preset(LWT_POWER_LOSS)
    try:
        snapshot = harness.snapshot()
        manifest = next(iter(manifests_of(snapshot).manifests.values()))
        assert manifest.custody_unit == "unit2"
        assert manifest.delivered
        assert manifest.cls == "STANDARD"
        # unit1 was killed, so its last Node is the one it reached before the cut (A2 or B2).
        assert snapshot.units["unit1"].status == "OFFLINE"
    finally:
        await harness.close()
