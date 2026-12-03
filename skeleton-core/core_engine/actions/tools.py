"""Tool specifications and the tool registry (design "Tool catalog", "AppPlugin registration").

A `ToolSpec` describes one tool: its argument schema, how its Route is obtained, how it derives
device commands, and the World_State_Graph effects of an approval. Apps register domain tools as
`ToolSpec`s; they never publish (steering Rule 1): the core resolves, gates, and publishes the
commands that `derive_commands` returns.

`derive_commands(args, snapshot, routes)` receives a `RouteBuilder`. Path_Planner-routed tools
call `routes.planned(...)`; supplied-route tools call `routes.supplied(...)`. The builder is
created by the `ActionResolver` (resolver.py), which turns `NoRouteFound` into a `NO_ROUTE`
result (3.4) and `UnresolvableArgs` into an action with no commands that the gate rejects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Protocol, Sequence

from pydantic import BaseModel

from core_engine.actions.models import Command, ProposedAction, RouteCommand
from core_engine.world_state.models import WorldSnapshot

if TYPE_CHECKING:
    from core_engine.world_state.draft import WorldDraft

__all__ = [
    "DuplicateToolError",
    "NoRouteFound",
    "RouteBuilder",
    "RoutingKind",
    "ToolRegistry",
    "ToolSpec",
    "UnresolvableArgs",
]


class RoutingKind(StrEnum):
    NONE = "NONE"  # no ROUTE command (lock_corridor_edge, assign_manifest, ...)
    PATH_PLANNER = "PATH_PLANNER"  # dispatch_unit, handoff_manifest, execute_bingo_fuel_rth
    SUPPLIED = "SUPPLIED"  # launch_dfr_sortie: the route argument is copied verbatim


class NoRouteFound(Exception):
    """Raised by `RouteBuilder.planned` when the Path_Planner finds no Route (3.4)."""

    def __init__(self, unit_id: str, start: str, destination: str) -> None:
        super().__init__(f"no route for {unit_id} from {start} to {destination}")
        self.unit_id = unit_id
        self.start = start
        self.destination = destination


class UnresolvableArgs(Exception):
    """The arguments name something absent from the snapshot; the action gets no commands and
    the gate rejects it with `INVALID_ACTION` (5.6)."""


class RouteBuilder(Protocol):
    """Builds `ROUTE` commands for `derive_commands`."""

    def planned(
        self,
        unit_id: str,
        destination: str,
        flight_level_ft: int | None = None,
        end_action: str = "HOLD",
    ) -> RouteCommand:
        """Path_Planner Route from the Unit's current Node, avoiding the 3.2 exclusions computed
        for `flight_level_ft`. Raises `NoRouteFound` or `UnresolvableArgs`."""
        ...

    def supplied(
        self,
        unit_id: str,
        route: Sequence[str],
        flight_level_ft: int | None = None,
        end_action: str = "HOLD",
    ) -> RouteCommand:
        """The supplied route copied verbatim; the gate checks start, adjacency, locks, and
        occupancy (16.3)."""
        ...


DeriveCommands = Callable[[BaseModel, WorldSnapshot, RouteBuilder], Sequence[Command]]
ApplyEffects = Callable[["WorldDraft", ProposedAction], None]
Compensate = Callable[["WorldDraft", ProposedAction, Any], None]
ReadResult = Callable[[BaseModel, WorldSnapshot], str]


def _no_commands(args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder) -> list[Command]:
    return []


def _no_effects(draft: WorldDraft, action: ProposedAction) -> None:
    return None


def _no_compensation(draft: WorldDraft, action: ProposedAction, before: Any) -> None:
    return None


@dataclass(frozen=True)
class ToolSpec:
    """One tool. `system=True` marks a core-originated action (`__halt__`, `__recover__`, ...):
    accepted only with `origin=SYSTEM` and hidden from the LLM and the Scripted_Fallback_Policy.
    `unlocks_edges` must be False for every registered tool (3.9). `read_result`, when set,
    renders the tool result of an approved read-only tool from the snapshot it was approved
    against (`get_world_state`, 3.1); it must not change state."""

    name: str
    args_model: type[BaseModel]
    routing: RoutingKind = RoutingKind.NONE
    description: str = ""
    derive_commands: DeriveCommands = field(default=_no_commands)
    apply_effects: ApplyEffects = field(default=_no_effects)
    compensate: Compensate = field(default=_no_compensation)
    read_result: ReadResult | None = None
    unlocks_edges: bool = False
    system: bool = False

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("tool name must be non-empty")
        if not (isinstance(self.args_model, type) and issubclass(self.args_model, BaseModel)):
            raise TypeError(f"tool {self.name!r}: args_model must be a Pydantic model class")


class DuplicateToolError(ValueError):
    """Two tools with the same name (4.10); the message names the tool."""

    def __init__(self, name: str) -> None:
        super().__init__(f"duplicate tool name {name!r}")
        self.name = name


class ToolRegistry:
    """Registered tools by name, in registration order."""

    def __init__(self, specs: Iterable[ToolSpec] = ()) -> None:
        self._specs: dict[str, ToolSpec] = {}
        for s in specs:
            self.register(s)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise DuplicateToolError(spec.name)
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._specs

    def __iter__(self) -> Iterator[ToolSpec]:
        return iter(self._specs.values())

    def __len__(self) -> int:
        return len(self._specs)

    def names(self) -> tuple[str, ...]:
        return tuple(self._specs)

    def agent_tools(self) -> tuple[ToolSpec, ...]:
        """Tools visible to the LLM and the Scripted_Fallback_Policy (no system actions)."""
        return tuple(s for s in self._specs.values() if not s.system)

    def unlocking_tools(self) -> tuple[str, ...]:
        """Names of tools flagged `unlocks_edges` (must be empty after startup, 3.9)."""
        return tuple(s.name for s in self._specs.values() if s.unlocks_edges)
