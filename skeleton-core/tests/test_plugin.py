"""Unit tests for the AppPlugin protocol, loader, and tool registry build (task 7.1).

Fake plugins and fake entry points only; the real app packages are never imported (Rule 2).
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib.metadata import EntryPoint
from typing import Any

import pytest
from pydantic import BaseModel

from core_engine.actions.builtins import BUILTIN_TOOL_NAMES, SYSTEM_ACTION_NAMES
from core_engine.actions.tools import ToolRegistry, ToolSpec
from core_engine.clock import Clock
from core_engine.gate import BasePolicyGate
from core_engine.plugin import (
    ENTRY_POINT_GROUP,
    AppPlugin,
    DashboardExtension,
    EventHandler,
    PanelSpec,
    PluginError,
    Ticker,
    build_tool_registry,
    load_plugin,
)
from core_engine.settings import BoneyardSettings
from boneyard_testkit.fake_policy import FakeFallbackPolicy


class _NoArgs(BaseModel):
    pass


def _settings(app: str = "app1") -> BoneyardSettings:
    return BoneyardSettings.load({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": app})


class FakePlugin:
    name = "Fake_App"
    tools: tuple[ToolSpec, ...] = ()

    def __init__(self, settings: BoneyardSettings) -> None:
        self.settings = settings

    def aliases(self) -> dict[str, str]:
        return {"unit1": "One", "unit2": "Two"}

    def create_gate(
        self, settings: BoneyardSettings, clock: Clock, registry: ToolRegistry
    ) -> BasePolicyGate:
        return BasePolicyGate(
            clock=clock,
            vertical_conflict_band_ft=settings.VERTICAL_CONFLICT_BAND_FT,
            registry=registry,
        )

    def create_foreman(self, deps: Any) -> Any:
        return None

    def domain_tools(self) -> tuple[ToolSpec, ...]:
        return self.tools

    def world_state_extensions(self) -> list[Any]:
        return []

    def battery_thresholds(self) -> list[int]:
        return []

    def event_handlers(self) -> list[EventHandler]:
        return []

    def tickers(self) -> list[Ticker]:
        return []

    def dashboard_extension(self) -> DashboardExtension:
        return DashboardExtension()

    def validate_settings(self, settings: BoneyardSettings) -> list[str]:
        return []

    def scripted_fallback_policy(self) -> Any:
        return FakeFallbackPolicy()

    def demo_scenarios(self) -> list[Any]:
        return list(self.scenarios)

    scenarios: tuple[Any, ...] = ()


@dataclass
class FakeEntryPoint:
    name: str
    target: Any
    group: str = ENTRY_POINT_GROUP

    def load(self) -> Any:
        if isinstance(self.target, Exception):
            raise self.target
        return self.target


def _plugin_with(*tools: ToolSpec) -> FakePlugin:
    p = FakePlugin(_settings())
    p.tools = tools
    return p


# --- loader ---------------------------------------------------------------------


def test_loads_plugin_named_by_boneyard_app_with_frozen_settings() -> None:
    class Other(FakePlugin):
        name = "Other"

    settings = _settings("app2")
    plugin = load_plugin(
        settings, [FakeEntryPoint("app1", FakePlugin), FakeEntryPoint("app2", Other)]
    )
    assert isinstance(plugin, Other)
    assert isinstance(plugin, AppPlugin)
    assert plugin.settings is settings


def test_missing_entry_point_is_a_startup_error_naming_the_app() -> None:
    with pytest.raises(PluginError, match="'app1'.*registered: app2"):
        load_plugin(_settings("app1"), [FakeEntryPoint("app2", FakePlugin)])


def test_duplicate_entry_points_are_rejected() -> None:
    eps = [FakeEntryPoint("app1", FakePlugin), FakeEntryPoint("app1", FakePlugin)]
    with pytest.raises(PluginError, match="2 entry points"):
        load_plugin(_settings(), eps)


def test_entry_point_import_failure_is_reported() -> None:
    ep = EntryPoint(name="app1", value="no_such_boneyard_module:Plugin", group=ENTRY_POINT_GROUP)
    with pytest.raises(PluginError, match="cannot load entry point.*ModuleNotFoundError"):
        load_plugin(_settings(), [ep])


def test_entry_point_must_name_a_class() -> None:
    with pytest.raises(PluginError, match="does not name a class"):
        load_plugin(_settings(), [FakeEntryPoint("app1", object())])


def test_plugin_constructor_failure_is_reported() -> None:
    class Broken(FakePlugin):
        def __init__(self, settings: BoneyardSettings) -> None:
            raise RuntimeError("boom")

    with pytest.raises(PluginError, match="Broken failed to start: RuntimeError: boom"):
        load_plugin(_settings(), [FakeEntryPoint("app1", Broken)])


def test_class_missing_hooks_does_not_implement_appplugin() -> None:
    class Incomplete:
        name = "x"

        def __init__(self, settings: BoneyardSettings) -> None:
            pass

    with pytest.raises(PluginError, match="missing: aliases, create_gate"):
        load_plugin(_settings(), [FakeEntryPoint("app1", Incomplete)])


def test_plugin_without_demo_scenarios_hook_is_rejected() -> None:
    members = {k: v for k, v in vars(FakePlugin).items() if k != "demo_scenarios"}
    no_scenarios = type("NoScenarios", (), members)
    with pytest.raises(PluginError, match="missing: demo_scenarios"):
        load_plugin(_settings(), [FakeEntryPoint("app1", no_scenarios)])


def test_scripted_fallback_policy_is_returned_by_the_loaded_plugin() -> None:
    plugin = load_plugin(_settings(), [FakeEntryPoint("app1", FakePlugin)])
    assert isinstance(plugin.scripted_fallback_policy(), FakeFallbackPolicy)


@pytest.mark.parametrize(
    ("result", "match"),
    [
        (None, "Active_App 'Fake_App' \\(BONEYARD_APP='app1'\\) registers no Scripted_Fallback_Policy"),
        (RuntimeError("nope"), "Active_App 'Fake_App'.*scripted_fallback_policy\\(\\) failed: RuntimeError: nope"),
        (object(), "Active_App 'Fake_App'.*has no propose"),
    ],
)
def test_missing_or_broken_fallback_policy_is_a_startup_error_naming_the_app(
    result: Any, match: str
) -> None:
    class NoPolicy(FakePlugin):
        def scripted_fallback_policy(self) -> Any:
            if isinstance(result, Exception):
                raise result
            return result

    with pytest.raises(PluginError, match=match):
        load_plugin(_settings(), [FakeEntryPoint("app1", NoPolicy)])


def test_installed_entry_points_resolve_both_apps() -> None:
    # Uses the real `boneyard.apps` group from the editable installs (task 25.1). The loader
    # resolves each entry point string at runtime; this file never imports an app package.
    from importlib import metadata

    names = {ep.name for ep in metadata.entry_points(group=ENTRY_POINT_GROUP)}
    assert {"app1", "app2"} <= names
    for app in ("app1", "app2"):
        plugin = load_plugin(_settings(app))
        assert isinstance(plugin.name, str) and plugin.name.strip()
        assert plugin.scripted_fallback_policy() is not None


def test_missing_entry_point_is_a_clean_error() -> None:
    with pytest.raises(PluginError, match="no entry point 'app1'"):
        load_plugin(_settings("app1"), [])


# --- registry build -----------------------------------------------------------------


def test_registry_contains_builtins_system_actions_and_domain_tools() -> None:
    reg = build_tool_registry(_plugin_with(ToolSpec(name="assign_thing", args_model=_NoArgs)))
    assert reg.names() == (*BUILTIN_TOOL_NAMES, *SYSTEM_ACTION_NAMES, "assign_thing")
    assert [t.name for t in reg.agent_tools()] == [*BUILTIN_TOOL_NAMES, "assign_thing"]


@pytest.mark.parametrize("dup", ["dispatch_unit", "get_world_state", "__halt__", "mine"])
def test_duplicate_tool_name_names_the_tool(dup: str) -> None:
    tools = [ToolSpec(name=dup, args_model=_NoArgs)]
    if dup == "mine":
        tools.append(ToolSpec(name="mine", args_model=_NoArgs))
    with pytest.raises(PluginError, match=f"duplicate tool name '{dup}'"):
        build_tool_registry(_plugin_with(*tools))


def test_no_registered_tool_unlocks_edges() -> None:
    assert build_tool_registry(_plugin_with()).unlocking_tools() == ()
    bad = ToolSpec(name="clear_edge", args_model=_NoArgs, unlocks_edges=True)
    with pytest.raises(PluginError, match="Locked_Edges: clear_edge"):
        build_tool_registry(_plugin_with(bad))


def test_non_toolspec_domain_tool_is_rejected() -> None:
    p = _plugin_with()
    p.tools = ("not a tool",)  # type: ignore[assignment]
    with pytest.raises(PluginError, match="not a ToolSpec"):
        build_tool_registry(p)


def test_gate_shares_the_built_registry() -> None:
    plugin = _plugin_with()
    reg = build_tool_registry(plugin)
    from boneyard_testkit.fake_clock import FakeClock

    gate = plugin.create_gate(plugin.settings, FakeClock(), reg)
    assert gate._registry is reg


# --- registration records ----------------------------------------------------------


def test_registration_record_validation() -> None:
    assert PanelSpec(tag="by-sla-tracker", module="ui/dist/panels.js").slot == "right"
    with pytest.raises(ValueError):
        PanelSpec(tag="nodash", module="m.js")
    with pytest.raises(ValueError):
        Ticker(key="app2.overwatch", period_s=0)
    h = EventHandler(name="h", handle=lambda d, e: None, event_types=frozenset({"HALTED"}))
    assert h.handles("HALTED") and not h.handles("ROUTE_COMPLETE")
    assert EventHandler(name="all", handle=lambda d, e: None).handles("ANY")
