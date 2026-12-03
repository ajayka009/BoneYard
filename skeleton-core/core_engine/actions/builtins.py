"""Built-in tools and core system actions (design "Tool catalog", Requirements 3, 6.7, 25.4).

Built-in tools, visible to the Foreman_Agent and the Scripted_Fallback_Policy:

- `get_world_state()`: read-only; no commands, no effects; its tool result is the snapshot JSON
  (3.1).
- `dispatch_unit(unit_id, destination)`: Path_Planner-routed `ROUTE` with no Flight_Level and
  `end_action` `HOLD` (3.2-3.4, 6.4). A Unit already at the destination gets the single-waypoint
  Route [destination] (14.12). Apps add their own effects (App 1 Reserved_Edges) in their plugin.
- `lock_corridor_edge(edge_id)`: locks the Edge with reason `lock_corridor_edge` if it is not
  locked; a locked Edge keeps its first reason (3.7, 3.8). No tool unlocks an Edge (3.9).

System actions (`origin=SYSTEM` only, hidden from the LLM and any Scripted_Fallback_Policy):

- `__recover__(unit_id)` -> `RECOVER` (RecoveryCoordinator 10.3, Unit_Recover 25.5); its approval
  removes the Unit's Recovery_Pending (10.12) and a `CMD_REJECTED` records
  `last_recover_rejection` (10.13)
- `__halt__(unit_id)` -> `HALT` (E-Stop 25.1, 25.2; decided by `_decide_halt`, 5.13)
- `__sector_complete__(sector)` -> sector `COMPLETE` to D2 (18.8, 24.6)
- `__pad_state__(pad, state)` -> `PAD_STATE` to A1 or A4 (8.9)

Every one of them still goes through `validate_action` and the Command_Publisher (6.7).
"""

from __future__ import annotations

from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict

from core_engine.actions.models import (
    Command,
    HaltCommand,
    ProposedAction,
    RecoverCommand,
    SectorCommand,
)
from core_engine.actions.tools import RouteBuilder, RoutingKind, ToolRegistry, ToolSpec
from core_engine.grid import EdgeId, NodeName, UnitId
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.models import LockReason, UnitStatus, WorldSnapshot

__all__ = [
    "BUILTIN_TOOL_NAMES",
    "DISPATCH_UNIT",
    "DispatchUnitArgs",
    "GET_WORLD_STATE",
    "GetWorldStateArgs",
    "HALT",
    "LOCK_CORRIDOR_EDGE",
    "LockCorridorEdgeArgs",
    "PAD_STATE",
    "PadStateArgs",
    "RECOVER",
    "SECTOR_COMPLETE",
    "SYSTEM_ACTION_NAMES",
    "SectorCompleteArgs",
    "UnitArgs",
    "builtin_registry",
    "builtin_tools",
    "system_actions",
]

GET_WORLD_STATE: Final = "get_world_state"
DISPATCH_UNIT: Final = "dispatch_unit"
LOCK_CORRIDOR_EDGE: Final = "lock_corridor_edge"
RECOVER: Final = "__recover__"
HALT: Final = "__halt__"
SECTOR_COMPLETE: Final = "__sector_complete__"
PAD_STATE: Final = "__pad_state__"

BUILTIN_TOOL_NAMES: Final = (GET_WORLD_STATE, DISPATCH_UNIT, LOCK_CORRIDOR_EDGE)
SYSTEM_ACTION_NAMES: Final = (RECOVER, HALT, SECTOR_COMPLETE, PAD_STATE)


class _Args(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- argument schemas -----------------------------------------------------------


class GetWorldStateArgs(_Args):
    pass


class DispatchUnitArgs(_Args):
    unit_id: UnitId
    destination: NodeName


class LockCorridorEdgeArgs(_Args):
    edge_id: EdgeId


class UnitArgs(_Args):
    """Arguments of `__recover__` and `__halt__`."""

    unit_id: UnitId


class SectorCompleteArgs(_Args):
    sector: Literal["D2"]  # COMPLETE is valid only for D2 (sector-cmd schema)


class PadStateArgs(_Args):
    pad: Literal["A1", "A4"]  # PAD_STATE is valid only for A1 or A4
    state: Literal["CLEAR", "INBOUND", "OCCUPIED"]


# --- built-in tools ---------------------------------------------------------------


def _world_state_json(args: BaseModel, snapshot: WorldSnapshot) -> str:
    return snapshot.to_json()


def _dispatch_commands(
    args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder
) -> list[Command]:
    assert isinstance(args, DispatchUnitArgs)
    # No Flight_Level and HOLD (6.4); Path_Planner returns [destination] when already there.
    return [routes.planned(args.unit_id, args.destination, None, "HOLD")]


def _lock_corridor_effects(draft: WorldDraft, action: ProposedAction) -> None:
    args = action.parsed_args
    assert isinstance(args, LockCorridorEdgeArgs)
    draft.lock_edge(args.edge_id, LockReason.LOCK_CORRIDOR)  # no-op if already locked (3.8)


def builtin_tools() -> tuple[ToolSpec, ...]:
    """The three built-in tools of 4.2, in registration order."""
    return (
        ToolSpec(
            name=GET_WORLD_STATE,
            args_model=GetWorldStateArgs,
            description="Return the current World_State_Graph snapshot as JSON. Read-only.",
            read_result=_world_state_json,
        ),
        ToolSpec(
            name=DISPATCH_UNIT,
            args_model=DispatchUnitArgs,
            routing=RoutingKind.PATH_PLANNER,
            description=(
                "Send a Unit from its current Node to a destination Node on the shortest Route "
                "that avoids Locked_Edges and other Units."
            ),
            derive_commands=_dispatch_commands,
        ),
        ToolSpec(
            name=LOCK_CORRIDOR_EDGE,
            args_model=LockCorridorEdgeArgs,
            description=(
                "Lock a corridor Edge so no Route uses it. Idempotent; only an Operator can "
                "unlock an Edge."
            ),
            apply_effects=_lock_corridor_effects,
        ),
    )


# --- system actions -----------------------------------------------------------------


def _recover_commands(args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder) -> list[Command]:
    assert isinstance(args, UnitArgs)
    return [RecoverCommand(unit_id=args.unit_id)]


def _recover_effects(draft: WorldDraft, action: ProposedAction) -> None:
    """10.12: an approved `RECOVER` handed to the Command_Publisher removes the Unit's
    Recovery_Pending, in the approval transaction (automatic RECOVER and Unit_Recover alike)."""
    args = action.parsed_args
    assert isinstance(args, UnitArgs)
    unit = draft.units.get(args.unit_id)
    if unit is not None and unit.recovery_pending is not None:
        draft.update_unit(args.unit_id, recovery_pending=None)
        draft.log("RECOVERY_PENDING_REMOVED", unit_id=args.unit_id, reason="RECOVER_APPROVED")


def _recover_compensate(draft: WorldDraft, action: ProposedAction, comp: Any) -> None:
    """`CMD_REJECTED` for a `RECOVER` records `last_recover_rejection` for the badge and trace
    (10.13; the RecoveryCoordinator then stops automatic recovery for the fault). A publish
    failure or `HALT_LATCHED` refusal delivered nothing, so a Recovery_Pending removed by the
    approval is restored while the Unit is still `FAULTED` without one."""
    args = action.parsed_args
    assert isinstance(args, UnitArgs)
    unit = draft.units.get(args.unit_id)
    if unit is None:
        return
    cause = getattr(comp, "cause", None)
    if cause == "CMD_REJECTED":
        command_id = getattr(comp, "command_id", None) or (action.command_ids[0] if action.command_ids else None)
        draft.update_unit(args.unit_id, last_recover_rejection=command_id)
        draft.log("RECOVER_REJECTED", unit_id=args.unit_id, command_id=command_id)
        return
    before = getattr(comp, "before", None)
    old = before.units.get(args.unit_id) if before is not None else None
    if (
        old is not None
        and old.recovery_pending is not None
        and unit.recovery_pending is None
        and unit.status is UnitStatus.FAULTED
        and unit.halted_edge == old.halted_edge
    ):
        draft.update_unit(args.unit_id, recovery_pending=old.recovery_pending)


def _halt_commands(args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder) -> list[Command]:
    assert isinstance(args, UnitArgs)
    return [HaltCommand(unit_id=args.unit_id)]


def _sector_complete_commands(
    args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder
) -> list[Command]:
    assert isinstance(args, SectorCompleteArgs)
    return [SectorCommand(cmd="COMPLETE", sector=args.sector)]


def _pad_state_commands(
    args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder
) -> list[Command]:
    assert isinstance(args, PadStateArgs)
    return [SectorCommand(cmd="PAD_STATE", sector=args.pad, state=args.state)]


def system_actions() -> tuple[ToolSpec, ...]:
    """Core-originated actions: `system=True`, so accepted only with `origin=SYSTEM`."""
    return (
        ToolSpec(
            name=RECOVER,
            args_model=UnitArgs,
            description="Finish a FAULTED Unit's halted Edge to its far Node.",
            derive_commands=_recover_commands,
            apply_effects=_recover_effects,
            compensate=_recover_compensate,
            system=True,
        ),
        ToolSpec(
            name=HALT,
            args_model=UnitArgs,
            description="Operator E-Stop for one Unit.",
            derive_commands=_halt_commands,
            system=True,
        ),
        ToolSpec(
            name=SECTOR_COMPLETE,
            args_model=SectorCompleteArgs,
            description="Turn the Sector's wayside LED green.",
            derive_commands=_sector_complete_commands,
            system=True,
        ),
        ToolSpec(
            name=PAD_STATE,
            args_model=PadStateArgs,
            description="Set a Vertiport_Pad LED state.",
            derive_commands=_pad_state_commands,
            system=True,
        ),
    )


def builtin_registry() -> ToolRegistry:
    """A registry holding the built-in tools and the system actions. App domain tools are added
    to it by the plugin loader (task 7.1)."""
    return ToolRegistry((*builtin_tools(), *system_actions()))
