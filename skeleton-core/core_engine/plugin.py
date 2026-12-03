"""AppPlugin protocol, plugin loader, and tool registry build (design "AppPlugin registration
interface", Requirements 3.9, 4.2, 4.10, 13.5).

The Core_Engine talks to the Active_App only through `AppPlugin` (steering Rule 2). It never
imports an app package by name: `load_plugin` resolves the entry point named by
`BONEYARD_APP` (`settings.APP`) in the `boneyard.apps` group and instantiates the class with
the frozen settings (`plugin_cls(settings)`).

`build_tool_registry` builds the Foreman_Agent tool registry from the built-in tools, the core
system actions, and `plugin.domain_tools()`. A duplicate tool name is a startup error naming the
tool (4.10), and so is any tool flagged `unlocks_edges` (3.9).

`scripted_fallback_policy()` is required: `load_plugin` fails with an error naming the
Active_App when it returns None or raises (26.8).

`demo_scenarios()` returns the app's Demo_Scenario_Specs in registration order (22.1).
`demo_scenarios_of` calls it and runs `validate_catalogue`; any defect is a startup error naming
the scenario and step (22.2). The catalogue is validated in both Run_Modes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from core_engine.actions.builtins import builtin_registry
from core_engine.actions.tools import DuplicateToolError, ToolRegistry, ToolSpec
from core_engine.agent.fallback import ScriptedFallbackPolicy
from core_engine.clock import Clock
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.scenarios.spec import DemoScenarioSpec
from core_engine.scenarios.validation import validate_catalogue
from core_engine.settings import BoneyardSettings
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.models import WorldSnapshot, WorldStateExtension

if TYPE_CHECKING:
    from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps

__all__ = [
    "ENTRY_POINT_GROUP",
    "AppPlugin",
    "DashboardExtension",
    "EventHandler",
    "PanelSpec",
    "PluginError",
    "Ticker",
    "build_tool_registry",
    "demo_scenarios_of",
    "fallback_policy_of",
    "load_plugin",
    "resolve_plugin_class",
]

ENTRY_POINT_GROUP: Final = "boneyard.apps"


class PluginError(Exception):
    """A startup error from plugin loading or registry build. The Core_Engine reports it and
    exits non-zero before connecting to the Broker or opening the Dashboard."""


# --- registration records ----------------------------------------------------------


@dataclass(frozen=True)
class PanelSpec:
    """One app Dashboard panel: a custom element `tag` defined in the JS `module` (relative to
    the app's `ui/dist`, served under `/app/`), placed in a shell `slot`."""

    tag: str
    module: str
    slot: Literal["left", "right", "header", "footer"] = "right"

    def __post_init__(self) -> None:
        if "-" not in self.tag:
            raise ValueError(f"panel tag {self.tag!r} must be a custom-element name (with '-')")
        if not self.module:
            raise ValueError("panel module must be non-empty")


@dataclass(frozen=True)
class DashboardExtension:
    """App theme and panels, registered without editing Skeleton_Core files (13.5).
    `viewmodel(snapshot, now)` returns the app's extra view-model values (JSON-serializable)."""

    theme_css: Path | None = None
    panels: tuple[PanelSpec, ...] = ()
    viewmodel: Callable[[WorldSnapshot, float], Mapping[str, Any]] | None = None
    ui_dist: Path | None = None  # mounted under /app/ by the Dashboard server
    # Labels for core controls keyed by control type, sent in `hello.control_labels`
    # (for example {"sim.place_obstacle": "Inject DAA conflict"} in App 2, 12.4).
    control_labels: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EventHandler:
    """App reaction to a core event, run on the World_State_Graph draft in the same
    transaction as the event. `event_types` are event or trigger type names (for example
    `"CMD_REJECTED"`, `"HALTED"`); empty means every event."""

    name: str
    handle: Callable[[WorldDraft, Any], None]
    event_types: frozenset[str] = field(default_factory=frozenset)

    def handles(self, event_type: str) -> bool:
        return not self.event_types or event_type in self.event_types


@dataclass(frozen=True)
class Ticker:
    """App periodic task: the core submits `AppTick(key, now)` every `period_s` on the Clock
    (for example the App 2 overwatch accumulation every 250 ms)."""

    key: str
    period_s: float

    def __post_init__(self) -> None:
        if not self.key:
            raise ValueError("ticker key must be non-empty")
        if not self.period_s > 0:
            raise ValueError(f"ticker {self.key!r}: period_s must be positive")


# --- the protocol --------------------------------------------------------------------


@runtime_checkable
class AppPlugin(Protocol):
    """The only interface between Skeleton_Core and the Active_App. Plugin classes are
    constructed as `plugin_cls(settings)` with the frozen `BoneyardSettings`."""

    name: str

    def aliases(self) -> Mapping[str, str]:
        """Display alias per Unit ID, e.g. `{"unit1": "Loco-01", "unit2": "Loco-02"}`."""
        ...

    def create_gate(
        self, settings: BoneyardSettings, clock: Clock, registry: ToolRegistry
    ) -> BasePolicyGate:
        """Return the app's `BasePolicyGate` subclass instance. `registry` is the registry from
        `build_tool_registry`; the gate and the World_State_Graph must share it."""
        ...

    def create_foreman(self, deps: ForemanDeps) -> BaseForemanAgent:
        """Return the app's `BaseForemanAgent` subclass instance built from `deps`."""
        ...

    def domain_tools(self) -> Sequence[ToolSpec]:
        """App tools added to the built-ins (4.2). Names must not collide (4.10)."""
        ...

    def world_state_extensions(self) -> Sequence[WorldStateExtension]:
        ...

    def battery_thresholds(self) -> Sequence[int]:
        """Battery levels whose downward crossing wakes the Foreman_Agent (4.1)."""
        ...

    def event_handlers(self) -> Sequence[EventHandler]:
        ...

    def tickers(self) -> Sequence[Ticker]:
        ...

    def dashboard_extension(self) -> DashboardExtension:
        ...

    def validate_settings(self, settings: BoneyardSettings) -> list[str]:
        """App setting errors (for example Overwatch_Duration, 18.9); empty when valid."""
        ...

    def scripted_fallback_policy(self) -> ScriptedFallbackPolicy:
        """The app's deterministic, LLM-free Foreman policy (26.6, 26.8, 26.9). Required: the
        loader rejects a plugin whose hook returns None or raises."""
        ...

    def demo_scenarios(self) -> Sequence[DemoScenarioSpec]:
        """The app's one-click Demo_Scenario_Specs, in registration order (22.1, 22.13).
        Validated at startup in both Run_Modes (22.2); runnable only in SIM."""
        ...


# --- loader ----------------------------------------------------------------------------

_PLUGIN_MEMBERS: Final = (
    "name",
    "aliases",
    "create_gate",
    "create_foreman",
    "domain_tools",
    "world_state_extensions",
    "battery_thresholds",
    "event_handlers",
    "tickers",
    "dashboard_extension",
    "validate_settings",
    "scripted_fallback_policy",
    "demo_scenarios",
)


class _EntryPointLike(Protocol):
    name: str

    def load(self) -> Any: ...


def _group_entry_points() -> Iterable[_EntryPointLike]:
    return metadata.entry_points(group=ENTRY_POINT_GROUP)


def resolve_plugin_class(
    app: str, entry_points: Iterable[_EntryPointLike] | None = None
) -> type:
    """Resolve the plugin class registered as `app` in the `boneyard.apps` group."""
    eps = list(_group_entry_points() if entry_points is None else entry_points)
    matches = [ep for ep in eps if ep.name == app]
    if not matches:
        known = ", ".join(sorted({ep.name for ep in eps})) or "none"
        raise PluginError(
            f"BONEYARD_APP={app!r}: no entry point {app!r} in group {ENTRY_POINT_GROUP!r} "
            f"(registered: {known})"
        )
    if len(matches) > 1:
        raise PluginError(
            f"BONEYARD_APP={app!r}: {len(matches)} entry points named {app!r} in group "
            f"{ENTRY_POINT_GROUP!r}"
        )
    try:
        target = matches[0].load()
    except Exception as exc:  # import error inside the app package
        raise PluginError(
            f"BONEYARD_APP={app!r}: cannot load entry point: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(target, type):
        raise PluginError(f"BONEYARD_APP={app!r}: entry point does not name a class")
    return target


def load_plugin(
    settings: BoneyardSettings, entry_points: Iterable[_EntryPointLike] | None = None
) -> AppPlugin:
    """Load and instantiate the Active_App plugin named by `settings.APP`."""
    app = str(settings.APP)  # AppId is a StrEnum: "app1" / "app2"
    cls = resolve_plugin_class(app, entry_points)
    try:
        plugin = cls(settings)
    except Exception as exc:
        raise PluginError(
            f"BONEYARD_APP={app!r}: plugin {cls.__name__} failed to start: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    missing = [n for n in _PLUGIN_MEMBERS if not hasattr(plugin, n)]
    if missing or not isinstance(plugin, AppPlugin):
        raise PluginError(
            f"BONEYARD_APP={app!r}: {cls.__name__} does not implement AppPlugin "
            f"(missing: {', '.join(missing)})"
        )
    fallback_policy_of(plugin, app=app)
    return plugin


def fallback_policy_of(plugin: AppPlugin, *, app: str | None = None) -> ScriptedFallbackPolicy:
    """The plugin's Scripted_Fallback_Policy. Raises `PluginError` naming the Active_App when
    the hook raises, returns None, or returns an object without a callable `propose` (26.8)."""
    label = f"Active_App {plugin.name!r}" + (f" (BONEYARD_APP={app!r})" if app else "")
    try:
        policy = plugin.scripted_fallback_policy()
    except Exception as exc:
        raise PluginError(
            f"{label}: scripted_fallback_policy() failed: {type(exc).__name__}: {exc}"
        ) from exc
    if policy is None:
        raise PluginError(f"{label} registers no Scripted_Fallback_Policy")
    if not callable(getattr(policy, "propose", None)):
        raise PluginError(
            f"{label}: scripted_fallback_policy() returned {type(policy).__name__}, "
            "which has no propose(trigger, snapshot, results)"
        )
    return policy


def demo_scenarios_of(plugin: AppPlugin) -> tuple[DemoScenarioSpec, ...]:
    """The plugin's validated Demo_Scenario_Spec catalogue, in registration order.

    Raises `PluginError` when the hook raises or returns a non-iterable, or when the catalogue
    fails `validate_catalogue`; the message lists every defect, one per line (22.2).
    """
    label = f"Active_App {plugin.name!r}"
    try:
        catalogue = tuple(plugin.demo_scenarios())
    except Exception as exc:
        raise PluginError(
            f"{label}: demo_scenarios() failed: {type(exc).__name__}: {exc}"
        ) from exc
    errors = validate_catalogue(catalogue)
    if errors:
        raise PluginError("\n".join(f"{label}: Demo_Scenario_Spec {e}" for e in errors))
    return catalogue


# --- registry build ---------------------------------------------------------------------


def build_tool_registry(plugin: AppPlugin) -> ToolRegistry:
    """Built-in tools and system actions plus `plugin.domain_tools()` (4.2).

    Raises `PluginError` naming a duplicated tool (4.10) or any tool that removes Locked_Edges
    (3.9).
    """
    registry = builtin_registry()
    for spec in plugin.domain_tools():
        if not isinstance(spec, ToolSpec):
            raise PluginError(f"app {plugin.name!r}: domain tool {spec!r} is not a ToolSpec")
        try:
            registry.register(spec)
        except DuplicateToolError as exc:
            raise PluginError(
                f"app {plugin.name!r}: duplicate tool name {exc.name!r}"
            ) from exc
    unlocking = registry.unlocking_tools()
    if unlocking:
        raise PluginError(
            f"app {plugin.name!r}: tools may not remove Locked_Edges: {', '.join(unlocking)}"
        )
    return registry
