"""App 2 boundary and wiring tests (task 21.7; Requirements 13.5, 20.5, 26.8).

Three checks, none of which needs an LLM, a network connection, or a device:

1. The core AST Boundary_Check finds no violation in the repository (20.5). Any violation is
   listed with its file path and line number.
2. The app loads through the real `boneyard.apps` entry point, the same way the Core_Engine does
   at startup. Its tool registry builds, its Scripted_Fallback_Policy is registered (26.8), and
   its dashboard assets exist.
3. The composition root `build_engine` wires this app's Policy_Gate and Foreman_Agent. This runs
   the full SIM stack on an InMemoryBroker with a FakeClock and no chat model.

Check 2 fails when the package is not registered under `boneyard.apps` in the active environment.
Regenerate the install metadata (for example `uv sync`) when that happens.
"""

from __future__ import annotations

from pathlib import Path

from boneyard_testkit.scenario import ScenarioHarness
from core_engine.agent.fallback import AgentMode
from core_engine.boundary.check import run_boundary_check
from core_engine.plugin import (
    AppPlugin,
    build_tool_registry,
    demo_scenarios_of,
    fallback_policy_of,
    load_plugin,
)
from core_engine.settings import BoneyardSettings
from drone_dfr_utm.fallback import DfrScriptedFallbackPolicy
from drone_dfr_utm.foreman import DfrForemanAgent, station_holder
from drone_dfr_utm.gate import UTMAirspacePolicyGate
from drone_dfr_utm.plugin import DroneDfrUtmPlugin

REPO_ROOT = Path(__file__).resolve().parents[2]

DFR_TOOLS = frozenset(
    {
        "launch_dfr_sortie",
        "execute_bingo_fuel_rth",
        "declare_tfr_airspace",
        "handoff_overwatch_station",
    }
)


def _app2_settings(**extra: str) -> BoneyardSettings:
    env = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app2", **extra}
    return BoneyardSettings.load(env)


def test_repository_has_no_boundary_violations() -> None:
    violations = run_boundary_check(REPO_ROOT)
    assert not violations, "Boundary_Check violations:\n" + "\n".join(str(v) for v in violations)


def test_app2_loads_through_the_boneyard_apps_entry_point() -> None:
    plugin = load_plugin(_app2_settings())
    assert type(plugin) is DroneDfrUtmPlugin
    assert isinstance(plugin, AppPlugin)
    assert plugin.name == "Drone_DFR_UTM"
    assert dict(plugin.aliases()) == {"unit1": "DFR-Scout-01", "unit2": "DFR-Relief-02"}
    assert plugin.holding_unit is station_holder


def test_app2_registry_adds_its_tools_without_unlocking_edges() -> None:
    registry = build_tool_registry(load_plugin(_app2_settings()))
    assert set(registry.names()) >= DFR_TOOLS
    assert registry.unlocking_tools() == ()


def test_app2_registers_its_fallback_policy_with_the_gate_band() -> None:
    plugin = load_plugin(_app2_settings(BONEYARD_VERTICAL_CONFLICT_BAND_FT="25"))
    policy = fallback_policy_of(plugin, app="app2")
    assert isinstance(policy, DfrScriptedFallbackPolicy)
    # The fallback plans Routes against the same band the gate enforces (26.9).
    assert policy.vertical_conflict_band_ft == 25


def test_app2_registers_its_three_demo_presets_in_order() -> None:
    catalogue = demo_scenarios_of(load_plugin(_app2_settings()))
    assert tuple(spec.id for spec in catalogue) == (
        "d2_daa_failover",
        "lwt_c2_failover",
        "bingo_fuel_relief",
    )


def test_app2_overwatch_duration_setting_is_range_checked() -> None:
    plugin = DroneDfrUtmPlugin(_app2_settings(BONEYARD_OVERWATCH_DURATION_S="4"))
    errors = plugin.validate_settings(plugin.settings)
    assert errors and "BONEYARD_OVERWATCH_DURATION_S" in errors[0]


def test_app2_dashboard_extension_points_at_the_built_ui() -> None:
    ext = load_plugin(_app2_settings()).dashboard_extension()
    assert ext.ui_dist is not None and (ext.ui_dist / "panels.js").is_file()
    assert ext.theme_css is not None and ext.theme_css.is_file()
    assert {p.tag for p in ext.panels} == {"by-disclaimer-banner", "by-tactical-console"}
    assert dict(ext.control_labels) == {"sim.place_obstacle": "Inject DAA conflict"}
    assert ext.viewmodel is not None


async def test_build_engine_wires_the_app2_gate_and_foreman() -> None:
    async with ScenarioHarness(plugin=DroneDfrUtmPlugin) as h:
        engine = h.engine
        assert engine.plugin.name == "Drone_DFR_UTM"
        assert isinstance(engine.gate, UTMAirspacePolicyGate)
        assert isinstance(engine.foreman, DfrForemanAgent)
        assert "launch_dfr_sortie" in engine.registry
        # No chat model, no network: SIM starts on the app's fallback policy (26.6).
        assert h.chat_model is None
        assert h.runner.agent_mode is AgentMode.SCRIPTED_FALLBACK
        assert h.engine.budget.run_used == 0
