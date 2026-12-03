"""DroneDfrUtmPlugin: the App 2 (Drone_DFR_UTM) entry point (Requirements 13.5, 18.9, 26.8).

The Core_Engine loads this class through the `boneyard.apps` entry point
`app2 = drone_dfr_utm.plugin:DroneDfrUtmPlugin` (declared in `pyproject.toml`), and constructs it
as `DroneDfrUtmPlugin(settings)`. The core never imports this package by name (steering Rule 2).

What each `AppPlugin` member provides:

- `aliases`: the DFR call signs for the two Units (D11).
- `create_gate`: `UTMAirspacePolicyGate` (16.2-18.4) with the configured Vertical_Conflict_Band.
- `create_foreman`: `DfrForemanAgent` (the App 2 prompt, tools, and domain context).
- `domain_tools`: `launch_dfr_sortie`, `execute_bingo_fuel_rth`, `declare_tfr_airspace`,
  `handoff_overwatch_station`.
- `world_state_extensions`: Flight_Plans, TFRs, Overwatch_Stations, and approval effects.
- `event_handlers`: one Overwatch_Station per new Incident, created in the same update (16.1).
- `tickers`: the 250 ms overwatch accumulation and completion ticker (18.7, 18.8).
- `battery_thresholds`: the 35% Bingo_Threshold (17.8).
- `dashboard_extension`: the Tactical Aviation theme, the disclaimer banner and console panels
  from `ui/dist`, the Judge bar label for DAA injection, and the overwatch view model bound to the
  configured Overwatch_Duration (13.5, 19.8).
- `validate_settings`: Overwatch_Duration must be 5 to 3,600 s (18.9).
- `scripted_fallback_policy`: `DfrScriptedFallbackPolicy` with the gate's band (26.8, 26.14).
- `demo_scenarios`: the three App 2 presets (`scenarios.drone_dfr_presets`, task 22.1).
- `holding_unit`: `station_holder`, the Concerned_Incident resolver the container reads as an
  attribute (4.1). It is set per instance, so the container receives a plain function.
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

from drone_dfr_utm.fallback import DfrScriptedFallbackPolicy
from drone_dfr_utm.foreman import DfrForemanAgent, station_holder
from drone_dfr_utm.gate import BINGO_THRESHOLD_PCT, UTMAirspacePolicyGate
from drone_dfr_utm.handlers import create_station_handler
from drone_dfr_utm.overwatch import OverwatchAccumulation, overwatch_ticker
from drone_dfr_utm.scenarios import drone_dfr_presets
from drone_dfr_utm.state import (
    ApprovalEffectsExtension,
    FlightPlansExtension,
    TfrExtension,
)
from drone_dfr_utm.tools import domain_tools as dfr_domain_tools
from drone_dfr_utm.viewmodels import UNIT_ALIASES, make_app_viewmodel

__all__ = [
    "BINGO_THRESHOLD_PCT",
    "OVERWATCH_DURATION_RANGE_S",
    "UI_DIST",
    "DroneDfrUtmPlugin",
]

#: Allowed Overwatch_Duration in seconds (18.9, glossary Overwatch_Duration).
OVERWATCH_DURATION_RANGE_S: Final[tuple[float, float]] = (5.0, 3600.0)

#: The built UI (`ui/dist`) that the Dashboard server mounts under `/app/`. The package sits at
#: `app2-drone-dfr-utm/drone_dfr_utm/`, so the UI is one level up (editable install).
UI_DIST: Final[Path] = Path(__file__).resolve().parents[1] / "ui" / "dist"

#: Panel custom elements defined in `ui/src/panels.ts`, with their shell slots. The disclaimer
#: banner sits in the header so it is visible in both Run_Modes (19.8).
_PANELS: Final[tuple[PanelSpec, ...]] = (
    PanelSpec(tag="by-disclaimer-banner", module=str(UI_DIST / "panels.js"), slot="header"),
    PanelSpec(tag="by-tactical-console", module=str(UI_DIST / "panels.js"), slot="right"),
)

#: Judge_Control_Bar labels for core controls. App 2 names the obstacle as a DAA conflict (12.4).
_CONTROL_LABELS: Final[Mapping[str, str]] = {"sim.place_obstacle": "Inject DAA conflict"}


class DroneDfrUtmPlugin:
    """The App 2 `AppPlugin`. Satisfies every member of the protocol in core_engine.plugin."""

    name: ClassVar[str] = "Drone_DFR_UTM"

    def __init__(self, settings: BoneyardSettings) -> None:
        self.settings = settings
        # Concerned_Incident resolver for Unit triggers (4.1). Set on the instance so the
        # container's `getattr(plugin, "holding_unit")` receives a plain function.
        self.holding_unit = station_holder

    # --- identity -----------------------------------------------------------------------

    def aliases(self) -> Mapping[str, str]:
        """Display names for the two Units (D11)."""
        return dict(UNIT_ALIASES)

    # --- gate, Foreman, tools -----------------------------------------------------------

    def create_gate(
        self, settings: BoneyardSettings, clock: Clock, registry: ToolRegistry
    ) -> BasePolicyGate:
        return UTMAirspacePolicyGate(
            clock=clock,
            vertical_conflict_band_ft=settings.VERTICAL_CONFLICT_BAND_FT,
            registry=registry,
        )

    def create_foreman(self, deps: ForemanDeps) -> DfrForemanAgent:
        return DfrForemanAgent(deps)

    def domain_tools(self) -> Sequence[ToolSpec]:
        return dfr_domain_tools()

    def scripted_fallback_policy(self) -> ScriptedFallbackPolicy:
        # The band must equal the gate's band, or the fallback could plan a Route the gate rejects.
        return DfrScriptedFallbackPolicy(self.settings.VERTICAL_CONFLICT_BAND_FT)

    # --- world state and events ---------------------------------------------------------

    def world_state_extensions(self) -> Sequence[WorldStateExtension]:
        return (
            FlightPlansExtension(),
            TfrExtension(),
            OverwatchAccumulation(self.settings.OVERWATCH_DURATION_S),
            ApprovalEffectsExtension(),
        )

    def event_handlers(self) -> Sequence[EventHandler]:
        return (create_station_handler(),)

    def battery_thresholds(self) -> Sequence[int]:
        """The Foreman wakes when a Unit's battery falls below this level (4.1, 17.8)."""
        return [BINGO_THRESHOLD_PCT]

    def tickers(self) -> Sequence[Ticker]:
        """The 250 ms overwatch ticker (18.7, 18.8). Its key is the overwatch extension key."""
        return (overwatch_ticker(),)

    # --- dashboard, settings, scenarios -------------------------------------------------

    def dashboard_extension(self) -> DashboardExtension:
        return DashboardExtension(
            theme_css=UI_DIST / "theme.css",
            panels=_PANELS,
            viewmodel=make_app_viewmodel(self.settings.OVERWATCH_DURATION_S),
            ui_dist=UI_DIST,
            control_labels=_CONTROL_LABELS,
        )

    def validate_settings(self, settings: BoneyardSettings) -> list[str]:
        """18.9: an Overwatch_Duration outside 5 to 3,600 s stops startup. The core accepts any
        number, so the range is checked here and the error names the setting."""
        low, high = OVERWATCH_DURATION_RANGE_S
        value = settings.OVERWATCH_DURATION_S
        if not low <= value <= high:
            return [
                f"BONEYARD_OVERWATCH_DURATION_S must be from {low:g} to {high:g} seconds "
                f"(got {value:g})"
            ]
        return []

    def demo_scenarios(self) -> Sequence[DemoScenarioSpec]:
        """The three App 2 presets in registration order (23.3-23.5). The final-step timeouts use
        the configured Overwatch_Duration (23.6)."""
        return drone_dfr_presets(self.settings.OVERWATCH_DURATION_S)
