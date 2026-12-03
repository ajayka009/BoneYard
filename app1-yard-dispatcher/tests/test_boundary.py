"""App 1 boundary and wiring tests (task 18.6; Requirements 13.5, 20.5, 26.8).

Three checks, none of which needs an LLM, a network connection, or a device:

1. The core AST Boundary_Check finds no violation in the repository (20.5). Any violation is
   listed with its file path and line number.
2. The app loads through the real `boneyard.apps` entry point, the same way the Core_Engine does
   at startup. Its tool registry builds, its Scripted_Fallback_Policy is registered (26.8), and its
   demo catalogue validates.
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
from yard_dispatcher.foreman import YardForemanAgent
from yard_dispatcher.gate import PTCBlockSignalingGate
from yard_dispatcher.plugin import YardDispatcherPlugin

REPO_ROOT = Path(__file__).resolve().parents[2]

YARD_TOOLS = frozenset({"assign_manifest", "handoff_manifest", "complete_dock_delivery"})


def _app1_settings() -> BoneyardSettings:
    return BoneyardSettings.load({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"})


def test_repository_has_no_boundary_violations() -> None:
    violations = run_boundary_check(REPO_ROOT)
    assert not violations, "Boundary_Check violations:\n" + "\n".join(str(v) for v in violations)


def test_app1_loads_through_the_boneyard_apps_entry_point() -> None:
    plugin = load_plugin(_app1_settings())
    assert type(plugin) is YardDispatcherPlugin
    assert isinstance(plugin, AppPlugin)
    assert plugin.name == "Yard_Dispatcher"
    assert dict(plugin.aliases()) == {"unit1": "Loco-01", "unit2": "Loco-02"}


def test_app1_registry_adds_its_tools_without_unlocking_edges() -> None:
    plugin = load_plugin(_app1_settings())
    registry = build_tool_registry(plugin)
    assert set(registry.names()) >= YARD_TOOLS
    assert registry.unlocking_tools() == ()


def test_app1_registers_policy_and_its_two_demo_presets() -> None:
    plugin = load_plugin(_app1_settings())
    assert fallback_policy_of(plugin, app="app1") is not None
    # Task 19.1: the catalogue holds the two App 1 presets, in registration order, and is valid.
    catalogue = demo_scenarios_of(plugin)
    assert [spec.id for spec in catalogue] == ["d2_obstacle_failover", "lwt_power_loss"]


def test_app1_dashboard_extension_points_at_the_built_ui() -> None:
    ext = load_plugin(_app1_settings()).dashboard_extension()
    assert ext.ui_dist is not None and (ext.ui_dist / "panels.js").is_file()
    assert ext.theme_css is not None and ext.theme_css.is_file()
    assert {p.tag for p in ext.panels} == {"by-block-state", "by-sla-tracker"}


async def test_build_engine_wires_the_app1_gate_and_foreman() -> None:
    async with ScenarioHarness(plugin=YardDispatcherPlugin) as h:
        engine = h.engine
        assert engine.plugin.name == "Yard_Dispatcher"
        assert isinstance(engine.gate, PTCBlockSignalingGate)
        assert isinstance(engine.foreman, YardForemanAgent)
        assert "assign_manifest" in engine.registry
        # No chat model, no network: SIM starts on the app's fallback policy (26.6).
        assert h.chat_model is None
        assert h.runner.agent_mode is AgentMode.SCRIPTED_FALLBACK
        assert h.engine.budget.run_used == 0
