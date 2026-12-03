"""ActionResolver: Tool_Call -> ProposedAction or NoRoute (design "Action pipeline").

Rules:

- Unregistered tool, a system tool proposed without `origin=SYSTEM`, arguments that fail the
  tool's schema, or arguments naming a Unit absent from the snapshot: the action is returned with
  no commands (and `parsed_args` None for the first three), so the gate rejects it with
  `INVALID_ACTION` (3.5, 5.6).
- Path_Planner-routed tools: the Route is computed on the given snapshot, excluding the Locked_Edges
  and the Nodes and Edges Occupied by another Unit in Vertical_Conflict with the commanded
  Flight_Level (3.2, D17 (a)). No Route -> `NoRoute` naming the start and destination; the caller
  publishes nothing and changes no state (3.4).
- Supplied-route tools: the `route` argument is copied verbatim into the `ROUTE` command.

The resolver allocates one command identifier per derived command as `f"{run_id}-{counter:06d}"`,
unique within the Core_Engine run (6.4). The identifiers are part of the action digest, and the
Command_Publisher reuses them, so the id an app records at approval (14.10) is the id published.
Unexpected exceptions from a tool's `derive_commands` propagate: an action must never reach the
gate with valid arguments but silently missing commands.
"""

from __future__ import annotations

import itertools
import json
import re
import uuid
from dataclasses import dataclass
from typing import Callable, Sequence

from pydantic import ValidationError

from core_engine.actions.models import Command, ProposedAction, ReasonCode, RouteCommand, ToolCall
from core_engine.actions.tools import (
    NoRouteFound,
    RouteBuilder,
    RoutingKind,
    ToolRegistry,
    ToolSpec,
    UnresolvableArgs,
)
from core_engine.grid import is_node
from core_engine.planning.path_planner import exclusions, plan
from core_engine.world_state.models import WorldSnapshot

__all__ = ["ActionResolver", "NoRoute"]

_RUN_ID = re.compile(r"^[A-Za-z0-9-]{1,57}$")  # leaves room for "-NNNNNN" within 64 chars


@dataclass(frozen=True)
class NoRoute:
    """Tool result for a Path_Planner tool with no Route (3.4). Nothing is published."""

    tool_call: ToolCall
    unit_id: str
    start: str
    destination: str

    @property
    def reason_code(self) -> ReasonCode:
        return ReasonCode.NO_ROUTE

    @property
    def message(self) -> str:
        return f"No route for {self.unit_id} from {self.start} to {self.destination}"


class _Routes(RouteBuilder):
    def __init__(self, spec: ToolSpec, snapshot: WorldSnapshot, band: int) -> None:
        self._spec = spec
        self._snapshot = snapshot
        self._band = band

    def _unit_node(self, unit_id: str) -> str:
        unit = self._snapshot.units.get(unit_id)  # type: ignore[call-overload]
        if unit is None:
            raise UnresolvableArgs(f"unit {unit_id!r} is not in the snapshot")
        return unit.node

    def planned(
        self,
        unit_id: str,
        destination: str,
        flight_level_ft: int | None = None,
        end_action: str = "HOLD",
    ) -> RouteCommand:
        if self._spec.routing is not RoutingKind.PATH_PLANNER:
            raise RuntimeError(f"tool {self._spec.name!r} is not Path_Planner-routed")
        start = self._unit_node(unit_id)
        if not is_node(destination):
            raise UnresolvableArgs(f"destination {destination!r} is not a Grid Node")
        ex = exclusions(self._snapshot, unit_id, flight_level_ft, self._band)  # type: ignore[arg-type]
        route = plan(start, destination, ex.nodes, ex.edges)  # type: ignore[arg-type]
        if route is None:
            raise NoRouteFound(unit_id, start, destination)
        return RouteCommand(
            unit_id=unit_id,
            waypoints=route,
            flight_level_ft=flight_level_ft,
            end_action=end_action,  # type: ignore[arg-type]
        )

    def supplied(
        self,
        unit_id: str,
        route: Sequence[str],
        flight_level_ft: int | None = None,
        end_action: str = "HOLD",
    ) -> RouteCommand:
        if self._spec.routing is not RoutingKind.SUPPLIED:
            raise RuntimeError(f"tool {self._spec.name!r} is not a supplied-route tool")
        if not route:
            raise UnresolvableArgs("route has no waypoints")
        return RouteCommand(
            unit_id=unit_id,
            waypoints=tuple(route),
            flight_level_ft=flight_level_ft,
            end_action=end_action,  # type: ignore[arg-type]
        )


class ActionResolver:
    """Resolves Tool_Calls against a snapshot. Holds the run's command-id counter."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        run_id: str,
        vertical_conflict_band_ft: int = 0,
        action_id_factory: Callable[[], str] | None = None,
    ) -> None:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"run_id {run_id!r} must match {_RUN_ID.pattern}")
        if not 0 <= vertical_conflict_band_ft <= 1_000:
            raise ValueError("vertical_conflict_band_ft must be 0..1000")
        self._registry = registry
        self._run_id = run_id
        self._band = vertical_conflict_band_ft
        self._counter = itertools.count(1)
        self._new_action_id = action_id_factory or (lambda: uuid.uuid4().hex)

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    def _allocate(self, n: int) -> tuple[str, ...]:
        return tuple(f"{self._run_id}-{next(self._counter):06d}" for _ in range(n))

    def resolve(
        self,
        tool_call: ToolCall,
        snapshot: WorldSnapshot,
        *,
        incident_id: str | None = None,
        session: str | None = None,
    ) -> ProposedAction | NoRoute:
        def action(parsed=None, commands: Sequence[Command] = ()) -> ProposedAction:
            return ProposedAction(
                action_id=self._new_action_id(),
                call_id=tool_call.call_id,
                tool=tool_call.tool,
                args=tool_call.args,
                parsed_args=parsed,
                commands=tuple(commands),
                command_ids=self._allocate(len(commands)),
                origin=tool_call.origin,
                incident_id=incident_id,
                session=session,
            )

        spec = self._registry.get(tool_call.tool)
        if spec is None or (spec.system and tool_call.origin != "SYSTEM"):
            return action()

        try:
            # JSON strict mode: no string-to-number coercion, arrays accepted for tuples.
            parsed = spec.args_model.model_validate_json(
                json.dumps(dict(tool_call.args)), strict=True
            )
        except ValidationError:
            return action()

        try:
            commands = spec.derive_commands(parsed, snapshot, _Routes(spec, snapshot, self._band))
        except NoRouteFound as e:
            return NoRoute(tool_call, e.unit_id, e.start, e.destination)
        except UnresolvableArgs:
            return action(parsed)
        return action(parsed, commands)
