"""App 2 demo presets (task 22.1; Requirements 23.3-23.6, 21.15).

Two groups of checks:

- Catalogue validity: the plugin's `demo_scenarios()` returns the three presets in registration
  order, every one passes the core `validate_catalogue`, and every timeout follows 23.6.
- End to end: each preset runs through the real engine (`ScenarioHarness`, SIM mode, `FakeClock`,
  `InMemoryBroker`, and no chat model, so the App 2 Scripted_Fallback_Policy drives the Foreman).
  The run starts with `sim.run_scenario` over the Dashboard WebSocket, the way the Judge_Control_Bar
  starts it. Each run must reach `COMPLETED` with the Scenario_Incident `COMPLETE` and no
  `UNGATED_ACTION` logged. Each also checks the preset's own outcome.

The end-to-end runs use the design's test settings: a 0.5 s step interval and a 5 s
Overwatch_Duration. No LLM, network, or device is used (21.8).
"""

from __future__ import annotations

import pytest
from boneyard_testkit.scenario import ScenarioHarness, harness_settings
from core_engine.scenarios.actions import Kill, PlaceObstacle, SetBattery
from core_engine.scenarios.spec import DemoScenarioSpec, RunStatus
from core_engine.scenarios.validation import validate_catalogue
from core_engine.settings import BoneyardSettings
from drone_dfr_utm.plugin import DroneDfrUtmPlugin
from drone_dfr_utm.scenarios import (
    DAA_EDGE,
    WAIT_TIMEOUT_S,
    drone_dfr_presets,
)
from drone_dfr_utm.state import flight_plans_of, tfrs_of

#: The test Overwatch_Duration (21.15, design "Scenario tests").
TEST_OVERWATCH_S = 5.0

EXPECTED_IDS = ("d2_daa_failover", "lwt_c2_failover", "bingo_fuel_relief")


def _settings(overwatch_s: float = TEST_OVERWATCH_S) -> BoneyardSettings:
    return harness_settings({"APP": "app2", "OVERWATCH_DURATION_S": str(overwatch_s)})


def _plugin(settings: BoneyardSettings) -> DroneDfrUtmPlugin:
    return DroneDfrUtmPlugin(settings)


def _catalogue(overwatch_s: float = TEST_OVERWATCH_S) -> tuple[DemoScenarioSpec, ...]:
    return tuple(_plugin(_settings(overwatch_s)).demo_scenarios())


# --- catalogue -------------------------------------------------------------------------------


def test_plugin_returns_three_presets_in_registration_order() -> None:
    assert tuple(spec.id for spec in _catalogue()) == EXPECTED_IDS


def test_plugin_presets_match_the_builders() -> None:
    assert _catalogue(TEST_OVERWATCH_S) == drone_dfr_presets(TEST_OVERWATCH_S)


def test_catalogue_passes_core_validation() -> None:
    assert validate_catalogue(_catalogue()) == []


def test_titles_and_descriptions_match_the_requirements() -> None:
    by_id = {spec.id: spec for spec in _catalogue()}
    assert by_id["d2_daa_failover"].title == "DFR Sortie & DAA Conflict Failover"
    assert by_id["lwt_c2_failover"].title == "C2-Link Loss (LWT) Overwatch Failover"
    assert by_id["bingo_fuel_relief"].title == "Bingo-Fuel Planned Relief"
    for spec in by_id.values():
        assert spec.description.strip()


@pytest.mark.parametrize("spec_id", EXPECTED_IDS)
def test_step_labels_and_actions(spec_id: str) -> None:
    (spec,) = [s for s in _catalogue() if s.id == spec_id]
    # Three steps after the runner's own reset: alert, fault, completion (23.3-23.5).
    assert len(spec.steps) == 3
    alert, fault, finish = spec.steps
    assert alert.wait_for is None and alert.action is not None
    assert fault.wait_for is not None and fault.action is not None
    assert finish.wait_for is not None and finish.action is None
    assert alert.label == "Trigger CAD_911 alert at D2"
    assert finish.label == "Wait for overwatch to complete"


def test_preset_fault_labels_and_actions_match_the_requirements() -> None:
    by_id = {spec.id: spec for spec in _catalogue()}
    daa = by_id["d2_daa_failover"].steps[1]
    assert daa.label == "Injecting DAA conflict on B2_C2"
    assert daa.action == PlaceObstacle(DAA_EDGE)
    cut = by_id["lwt_c2_failover"].steps[1]
    assert cut.label == "Cut C2 link to DFR-Scout-01"
    assert cut.action == Kill("unit1")
    bingo = by_id["bingo_fuel_relief"].steps[1]
    assert bingo.label == "Drop DFR-Scout-01 to bingo fuel"
    assert bingo.action == SetBattery("unit1", 34)


@pytest.mark.parametrize("spec_id", EXPECTED_IDS)
def test_wait_timeouts_follow_23_6(spec_id: str) -> None:
    (spec,) = [s for s in _catalogue(overwatch_s=120.0) if s.id == spec_id]
    fault, finish = spec.steps[1], spec.steps[2]
    assert fault.timeout_s == WAIT_TIMEOUT_S == 120.0
    # The final step waits for the Overwatch_Duration plus 120 s (23.6).
    assert finish.timeout_s == 120.0 + 120.0


def test_final_timeout_uses_the_configured_overwatch_duration() -> None:
    (spec,) = [s for s in _catalogue(overwatch_s=300.0) if s.id == "bingo_fuel_relief"]
    assert spec.steps[2].timeout_s == 300.0 + 120.0


# --- end to end ------------------------------------------------------------------------------


async def _run_preset(spec_id: str) -> ScenarioHarness:
    """Start the preset over the Dashboard WebSocket and wait until the run is terminal."""
    settings = _settings()
    harness = ScenarioHarness(_plugin, settings=settings)
    await harness.start()
    client = await harness.connect_ws()
    client.send({"type": "sim.run_scenario", "scenario_id": spec_id})
    await harness.wait_until(
        lambda _s: harness.engine.scenarios.status().is_terminal,
        timeout_s=WAIT_TIMEOUT_S * 3,
        what=f"scenario {spec_id} to finish",
    )
    await client.close()
    return harness


@pytest.mark.parametrize("spec_id", EXPECTED_IDS)
async def test_preset_runs_to_completed(spec_id: str) -> None:
    harness = await _run_preset(spec_id)
    try:
        status = harness.engine.scenarios.status()
        assert status.status is RunStatus.COMPLETED, status
        assert status.scenario_id == spec_id
        spec = next(s for s in _catalogue() if s.id == spec_id)
        assert status.step_index == status.total_steps == 1 + len(spec.steps)

        incident = harness.incidents()[-1]
        assert str(incident.status) == "COMPLETE"
        assert harness.ungated_entries() == []
    finally:
        await harness.close()


def _handoffs(harness: ScenarioHarness) -> list[dict[str, object]]:
    """The `overwatch_handoff` log entries, in order: relief Unit and cause (18.10)."""
    return [e for e in harness.logs if e.get("event") == "overwatch_handoff"]


async def test_d2_daa_failover_locks_the_edge_and_hands_over_the_station() -> None:
    harness = await _run_preset("d2_daa_failover")
    try:
        snapshot = harness.snapshot()
        # The DAA conflict faulted unit1 on B2_C2. The fault locked the Edge first, so its reason
        # is kept (1.6, 3.8), and the TFR is recorded on the same Edge (D12).
        assert snapshot.locked_edges.get(DAA_EDGE) == "FAULT_OBSTACLE"
        assert DAA_EDGE in tfrs_of(snapshot).active
        # The station moved from unit1 to unit2 as a failover, and the completion cleared it.
        handoffs = _handoffs(harness)
        assert [(e["relief_unit"], e["cause"]) for e in handoffs] == [("unit2", "FAULT_OBSTACLE")]
        assert harness.incidents()[-1].status == "COMPLETE"
    finally:
        await harness.close()


async def test_lwt_c2_failover_takes_the_station_after_the_last_will() -> None:
    harness = await _run_preset("lwt_c2_failover")
    try:
        snapshot = harness.snapshot()
        assert snapshot.units["unit1"].status == "OFFLINE"
        # The Last Will moved the station to unit2 as a failover (18.10).
        handoffs = _handoffs(harness)
        assert [(e["relief_unit"], e["cause"]) for e in handoffs] == [("unit2", "STATUS_OFFLINE")]
        # The lost Unit's Flight_Plan was cleared when it went OFFLINE (16.12).
        assert "unit1" not in flight_plans_of(snapshot).by_unit
    finally:
        await harness.close()


async def test_bingo_fuel_relief_returns_scout_to_base() -> None:
    harness = await _run_preset("bingo_fuel_relief")
    try:
        snapshot = harness.snapshot()
        # Battery only falls after the 34% set (Airborne_Drain), so it is at most 34 now.
        assert snapshot.units["unit1"].battery_pct <= 34
        # The RTH was approved for unit1, and the planned relief took the station (18.4, 16.6).
        rth = [v for v in harness.approved_tool_calls() if v["tool"] == "execute_bingo_fuel_rth"]
        assert rth, "execute_bingo_fuel_rth was not approved"
        handoffs = _handoffs(harness)
        assert [(e["relief_unit"], e["cause"]) for e in handoffs] == [
            ("unit2", "PLANNED_RELIEF")
        ]
    finally:
        await harness.close()
