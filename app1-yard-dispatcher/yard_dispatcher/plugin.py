"""YardDispatcherPlugin: the App 1 (Yard_Dispatcher) entry point (Requirement 13.5).

The Core_Engine loads this class by name through the `boneyard.apps` entry point
`app1 = yard_dispatcher.plugin:YardDispatcherPlugin` (declared in `pyproject.toml`). It is
constructed as `YardDispatcherPlugin(settings)`, and the core never imports this package
directly (steering Rule 2).

What each `AppPlugin` member provides:

- `create_gate`: `PTCBlockSignalingGate` (14.3-14.9, 15.1, 15.5), sharing the core tool registry.
- `create_foreman`: `YardForemanAgent` (the App 1 prompt, tools, and domain context).
- `domain_tools`: `assign_manifest`, `handoff_manifest`, `complete_dock_delivery` (plus the
  Path_Planner-routed `dispatch_unit` effect that records Reserved_Edges).
- `world_state_extensions`: Manifests and Reserved_Edges. Their hooks release reservations on
  `NODE_REACHED`, `ROUTE_COMPLETE`, `HALTED`, `CMD_REJECTED`, `HALT_LATCHED` refusals, faults,
  offline, and Stale; they also cancel Manifests on Incident_Cancel (15.3-15.11, 24.4).
- `event_handlers`: creates one Manifest per new Incident (14.1).
- `battery_thresholds`: none. App 1 wakes the Foreman only on core triggers.
- `tickers`: none. The SLA elapsed time is view-only. `app_viewmodel(snapshot, now)` is rebuilt
  with the Core Clock on every hub tick, so a ticker would only commit no-op snapshots.
- `dashboard_extension`: the Yard Control Tower theme and the block-state and SLA panels, served
  from `ui/dist` (13.5).
- `validate_settings`: no App 1 settings (returns no errors).
- `scripted_fallback_policy`: `YardScriptedFallbackPolicy` (26.8, 26.14).
- `demo_scenarios`: `app1_presets()` from `yard_dispatcher/scenarios.py` (23.1, 23.2).
- `holding_unit`: `custody_holder`, the Concerned_Incident resolver the container reads as an
  attribute (4.1). It is set per instance, not as a class method, so it is not bound to the plugin.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import ClassVar, Final

from core_engine.actions.tools import ToolRegistry, ToolSpec
from core_engine.agent.fallback import ScriptedFallbackPolicy
from core_engine.agent.foreman import ForemanDeps
from core_engine.clock import Clock
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.plugin import (
    DashboardExtension,
    EventHandler,
    PanelSpec,
    Ticker,
)
from core_engine.scenarios.spec import DemoScenarioSpec
from core_engine.settings import BoneyardSettings
from core_engine.world_state.models import WorldStateExtension

from yard_dispatcher.fallback import YardScriptedFallbackPolicy
from yard_dispatcher.foreman import YardForemanAgent, custody_holder
from yard_dispatcher.gate import PTCBlockSignalingGate
from yard_dispatcher.handlers import create_manifest_handler
from yard_dispatcher.scenarios import app1_presets
from yard_dispatcher.state import ManifestsExtension, ReservedEdgesExtension
from yard_dispatcher.tools import yard_domain_tools
from yard_dispatcher.viewmodels import UNIT_ALIASES, app_viewmodel

__all__ = ["UI_DIST", "YardDispatcherPlugin"]

#: The built UI (`ui/dist`) that the Dashboard server mounts under `/app/`. The package sits at
#: `app1-yard-dispatcher/yard_dispatcher/`, so the UI is one level up (editable install).
UI_DIST: Final[Path] = Path(__file__).resolve().parents[1] / "ui" / "dist"

#: Panel custom elements defined in `ui/src/panels.ts`, with their shell slots.
_PANELS: Final[tuple[PanelSpec, ...]] = (
    PanelSpec(tag="by-block-state", module=str(UI_DIST / "panels.js"), slot="left"),
    PanelSpec(tag="by-sla-tracker", module=str(UI_DIST / "panels.js"), slot="right"),
)


class YardDispatcherPlugin:
    """The App 1 `AppPlugin`. Satisfies every member of the protocol in core_engine.plugin."""

    name: ClassVar[str] = "Yard_Dispatcher"

    def __init__(self, settings: BoneyardSettings) -> None:
        self.settings = settings
        # Concerned_Incident resolver for Unit triggers (design "Foreman_Agent state machine").
        # Set on the instance so the container's `getattr(plugin, "holding_unit")` receives a
        # plain function, not a bound method.
        self.holding_unit = custody_holder

    # --- identity -----------------------------------------------------------------------

    def aliases(self) -> Mapping[str, str]:
        """Display names for the two Units (D10)."""
        return dict(UNIT_ALIASES)

    # --- gate, Foreman, tools -----------------------------------------------------------

    def create_gate(
        self, settings: BoneyardSettings, clock: Clock, registry: ToolRegistry
    ) -> BasePolicyGate:
        return PTCBlockSignalingGate(
            clock=clock,
            vertical_conflict_band_ft=settings.VERTICAL_CONFLICT_BAND_FT,
            registry=registry,
        )

    def create_foreman(self, deps: ForemanDeps) -> YardForemanAgent:
        return YardForemanAgent(deps)

    def domain_tools(self) -> Sequence[ToolSpec]:
        return yard_domain_tools()

    def scripted_fallback_policy(self) -> ScriptedFallbackPolicy:
        return YardScriptedFallbackPolicy()

    # --- world state and events ---------------------------------------------------------

    def world_state_extensions(self) -> Sequence[WorldStateExtension]:
        return (ManifestsExtension(), ReservedEdgesExtension())

    def event_handlers(self) -> Sequence[EventHandler]:
        return (create_manifest_handler(),)

    def battery_thresholds(self) -> Sequence[int]:
        return ()

    def tickers(self) -> Sequence[Ticker]:
        return ()

    # --- dashboard and settings ---------------------------------------------------------

    def dashboard_extension(self) -> DashboardExtension:
        return DashboardExtension(
            theme_css=UI_DIST / "theme.css",
            panels=_PANELS,
            viewmodel=app_viewmodel,
            ui_dist=UI_DIST,
        )

    def validate_settings(self, settings: BoneyardSettings) -> list[str]:
        return []

    def demo_scenarios(self) -> Sequence[DemoScenarioSpec]:
        """The App 1 presets in registration order (23.1, 23.2)."""
        return app1_presets()
