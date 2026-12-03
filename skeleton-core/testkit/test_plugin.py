"""A minimal `AppPlugin` for core tests (task 9.3).

`CoreTestPlugin` uses the plain `BasePolicyGate` (core rules only), a `CoreTestForeman` with a
fixed system prompt, and the stub `FakeFallbackPolicy` (task 7.6) as its
Scripted_Fallback_Policy. Every hook can be overridden through keyword arguments, so a test can
add domain tools, world-state extensions, event handlers, tickers, battery thresholds, a
Dashboard extension, or a Holding_Unit resolver without writing a new plugin class.

It is constructed like a real plugin, `CoreTestPlugin(settings)`, and is not an app: it lives in
Skeleton_Core and imports nothing from the app folders.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from core_engine.actions.tools import ToolRegistry, ToolSpec
from core_engine.agent.fallback import ScriptedFallbackPolicy
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.agent.triggers import HoldingUnitResolver
from core_engine.clock import Clock
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.plugin import DashboardExtension, EventHandler, Ticker
from core_engine.scenarios.spec import DemoScenarioSpec
from core_engine.settings import BoneyardSettings
from core_engine.world_state.models import WorldStateExtension

from boneyard_testkit.fake_policy import FakeFallbackPolicy

__all__ = ["CORE_TEST_ALIASES", "CoreTestForeman", "CoreTestPlugin"]

CORE_TEST_ALIASES: Mapping[str, str] = {"unit1": "Test-01", "unit2": "Test-02"}


class CoreTestForeman(BaseForemanAgent):
    """Foreman with no domain hooks beyond a fixed prompt."""

    def system_prompt(self) -> str:
        return "BONE-YARD core test Foreman. Dispatch an available Unit to the alert Sector."


class CoreTestPlugin:
    """Minimal Active_App for Skeleton_Core tests."""

    def __init__(
        self,
        settings: BoneyardSettings | None = None,
        *,
        name: str = "Core_Test_App",
        aliases: Mapping[str, str] | None = None,
        domain_tools: Sequence[ToolSpec] = (),
        extensions: Sequence[WorldStateExtension] = (),
        event_handlers: Sequence[EventHandler] = (),
        tickers: Sequence[Ticker] = (),
        battery_thresholds: Sequence[int] = (),
        dashboard: DashboardExtension | None = None,
        fallback_policy: ScriptedFallbackPolicy | None = None,
        holding_unit: HoldingUnitResolver | None = None,
        gate_factory: Any | None = None,
        setting_errors: Sequence[str] = (),
        demo_scenarios: Sequence[DemoScenarioSpec] = (),
    ) -> None:
        self.settings = settings
        self.name = name
        self._aliases = dict(aliases or CORE_TEST_ALIASES)
        self._tools = tuple(domain_tools)
        self._extensions = tuple(extensions)
        self._handlers = tuple(event_handlers)
        self._tickers = tuple(tickers)
        self._thresholds = tuple(battery_thresholds)
        self._dashboard = dashboard or DashboardExtension()
        self.fallback = fallback_policy if fallback_policy is not None else FakeFallbackPolicy()
        if holding_unit is not None:
            self.holding_unit = holding_unit
        self._gate_factory = gate_factory
        self._setting_errors = list(setting_errors)
        self._scenarios = tuple(demo_scenarios)

    def aliases(self) -> Mapping[str, str]:
        return dict(self._aliases)

    def create_gate(
        self, settings: BoneyardSettings, clock: Clock, registry: ToolRegistry
    ) -> BasePolicyGate:
        if self._gate_factory is not None:
            return self._gate_factory(settings, clock, registry)
        return BasePolicyGate(
            clock=clock,
            vertical_conflict_band_ft=settings.VERTICAL_CONFLICT_BAND_FT,
            registry=registry,
        )

    def create_foreman(self, deps: ForemanDeps) -> BaseForemanAgent:
        return CoreTestForeman(deps)

    def domain_tools(self) -> Sequence[ToolSpec]:
        return self._tools

    def world_state_extensions(self) -> Sequence[WorldStateExtension]:
        return self._extensions

    def battery_thresholds(self) -> Sequence[int]:
        return self._thresholds

    def event_handlers(self) -> Sequence[EventHandler]:
        return self._handlers

    def tickers(self) -> Sequence[Ticker]:
        return self._tickers

    def dashboard_extension(self) -> DashboardExtension:
        return self._dashboard

    def validate_settings(self, settings: BoneyardSettings) -> list[str]:
        return list(self._setting_errors)

    def scripted_fallback_policy(self) -> ScriptedFallbackPolicy:
        return self.fallback

    def demo_scenarios(self) -> Sequence[DemoScenarioSpec]:
        return self._scenarios
