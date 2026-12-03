"""App 1 domain tools (design "Tool catalog", Requirements 14.2, 14.4, 14.5, 14.7, 14.10-14.12).

Three tools belong to this app:

- `assign_manifest(manifest_id, unit_id)`: sets the Custody_Unit and the linked Incident's
  `IN_PROGRESS` status (14.2). No command.
- `handoff_manifest(manifest_id, from_unit, to_unit)`: moves custody in one update, logs the
  handoff with its cause and Clock time (14.5), and dispatches `to_unit` on the Path_Planner
  Route to D2. The custody move and the cleared Manifest_Route_Command happen here. The new
  record and the Reserved_Edges of `to_unit` come from the route hooks (state.py), once the
  derived `ROUTE` is approved.
- `complete_dock_delivery(zone_id)`: marks the Manifest delivered, records the elapsed time and
  the SLA result, sets the Incident `COMPLETE`, and derives the wayside `COMPLETE` to D2 (14.7).

`dispatch_unit` is built into the core and has no App 1 tool of its own. Its Reserved_Edges (15.2)
and Manifest_Route_Command (14.10) changes are made by the route hooks, which run for every
approved `ROUTE`.

The PTC_Gate rules (14.3, 14.4, 14.8, 14.9, 15.1, 15.5) are checked by the gate (task 18.3).
The effects here assume the gate approved the action, so they fail closed (GATE_ERROR, no
commit) when the state they need is missing. No tool unlocks an Edge (3.9).
"""

from __future__ import annotations

from typing import Any, Final, Literal, cast

from core_engine.actions.models import Command, ProposedAction, SectorCommand
from core_engine.actions.tools import RouteBuilder, RoutingKind, ToolSpec
from core_engine.grid import NodeName, UnitId
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.models import IncidentStatus, UnitState, UnitStatus, WorldSnapshot
from pydantic import BaseModel, ConfigDict, Field

from yard_dispatcher.state import (
    MANIFESTS_KEY,
    HandoffLog,
    Manifest,
    ManifestsState,
    undelivered_manifest,
    with_handoff,
    with_manifest,
)

__all__ = [
    "ASSIGN_MANIFEST",
    "COMPLETE_DOCK_DELIVERY",
    "HANDOFF_MANIFEST",
    "AssignManifestArgs",
    "CompleteDockDeliveryArgs",
    "HandoffCause",
    "HandoffManifestArgs",
    "handoff_cause",
    "yard_domain_tools",
]

ASSIGN_MANIFEST: Final = "assign_manifest"
HANDOFF_MANIFEST: Final = "handoff_manifest"
COMPLETE_DOCK_DELIVERY: Final = "complete_dock_delivery"

DOCK_NODE: Final = "D2"

HandoffCause = Literal["FAULT_OBSTACLE", "STATUS_OFFLINE", "STALE", "HALT_LATCHED"]


class _Args(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AssignManifestArgs(_Args):
    manifest_id: str = Field(pattern=r"^MAN-[1-9][0-9]*$")
    unit_id: UnitId


class HandoffManifestArgs(_Args):
    manifest_id: str = Field(pattern=r"^MAN-[1-9][0-9]*$")
    from_unit: UnitId
    to_unit: UnitId


class CompleteDockDeliveryArgs(_Args):
    zone_id: NodeName


def handoff_cause(unit: UnitState) -> HandoffCause | None:
    """The triggering condition of a handoff (14.5), read from the failed Unit's state at
    validation. The checks run in the order of 18.10: STATUS_OFFLINE, HALT_LATCHED,
    FAULT_OBSTACLE, then Stale. A Unit that is none of these is not a failed Unit (14.4)."""
    if unit.status is UnitStatus.OFFLINE:
        return "STATUS_OFFLINE"
    if unit.halt_latch:
        return "HALT_LATCHED"
    if unit.status is UnitStatus.FAULTED:
        return "FAULT_OBSTACLE"
    if unit.stale:
        return "STALE"
    return None


def _as[T: _Args](value: object, model: type[T]) -> T:
    """Return the parsed arguments as their model, or fail closed (the caller sees GATE_ERROR)."""
    if not isinstance(value, model):
        raise TypeError(f"parsed arguments are not {model.__name__}")
    return value


def _parsed[T: _Args](action: ProposedAction, model: type[T]) -> T:
    return _as(action.parsed_args, model)


def _manifests(draft: WorldDraft) -> ManifestsState:
    return cast(ManifestsState, draft.ext(MANIFESTS_KEY))


def _manifest_state(snapshot: WorldSnapshot) -> ManifestsState:
    return cast(ManifestsState, snapshot.ext[MANIFESTS_KEY])


def _manifest_by_id(state: ManifestsState, manifest_id: str) -> Manifest:
    target = state.manifests.get(manifest_id)
    if target is None:
        raise ValueError(f"unknown manifest {manifest_id!r}")
    return target


# --- assign_manifest ---------------------------------------------------------------------


def _assign_effects(draft: WorldDraft, action: ProposedAction) -> None:
    args = _parsed(action, AssignManifestArgs)
    state = _manifests(draft)
    target = _manifest_by_id(state, args.manifest_id)
    draft.set_ext(
        MANIFESTS_KEY,
        with_manifest(state, target.model_copy(update={"custody_unit": args.unit_id})),
    )
    draft.update_incident(target.incident_id, status=IncidentStatus.IN_PROGRESS)  # 14.2
    draft.log("MANIFEST_ASSIGNED", manifest_id=args.manifest_id, unit_id=args.unit_id)


# --- handoff_manifest --------------------------------------------------------------------


def _handoff_commands(
    args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder
) -> list[Command]:
    parsed = _as(args, HandoffManifestArgs)
    # The Path_Planner Route from the receiving Unit's current Node to D2 (14.5). No Flight_Level.
    return [routes.planned(parsed.to_unit, DOCK_NODE, None, "HOLD")]


def _handoff_effects(draft: WorldDraft, action: ProposedAction) -> None:
    args = _parsed(action, HandoffManifestArgs)
    state = _manifests(draft)
    target = _manifest_by_id(state, args.manifest_id)
    # The cause is read from the pre-approval snapshot, the failed Unit's state at validation.
    cause = handoff_cause(draft.base.units[args.from_unit])
    if cause is None:
        raise ValueError(f"{args.from_unit} is not a failed Unit (14.4)")
    (command_id,) = action.command_ids  # exactly one ROUTE, derived by _handoff_commands
    moved = target.model_copy(update={"custody_unit": args.to_unit, "manifest_route_command": None})
    log = HandoffLog(
        manifest_id=args.manifest_id,
        from_unit=args.from_unit,
        to_unit=args.to_unit,
        cause=cause,
        at=draft.now,
        command_id=command_id,
    )
    draft.set_ext(MANIFESTS_KEY, with_handoff(with_manifest(state, moved), log))
    draft.log(
        "MANIFEST_HANDOFF",
        manifest_id=args.manifest_id,
        from_unit=args.from_unit,
        to_unit=args.to_unit,
        cause=cause,
    )


def _handoff_compensate(draft: WorldDraft, action: ProposedAction, comp: Any) -> None:
    """Undo the custody move of a handoff whose command was not delivered or was refused.
    Custody is restored only while it still belongs to the receiving Unit, as 16.14 does, so a
    later handoff is never undone. The Manifest_Route_Command and the log entry are rolled back
    by the route hooks."""
    args = _parsed(action, HandoffManifestArgs)
    state = _manifests(draft)
    current = state.manifests.get(args.manifest_id)
    approved = _manifest_state(comp.approved).manifests.get(args.manifest_id)
    prior = _manifest_state(comp.before).manifests.get(args.manifest_id)
    if current is None or approved is None or prior is None:
        return
    if current.custody_unit != approved.custody_unit:
        return
    draft.set_ext(
        MANIFESTS_KEY,
        with_manifest(state, current.model_copy(update={"custody_unit": prior.custody_unit})),
    )


# --- complete_dock_delivery --------------------------------------------------------------


def _complete_commands(
    args: BaseModel, snapshot: WorldSnapshot, routes: RouteBuilder
) -> list[Command]:
    return [SectorCommand(cmd="COMPLETE", sector=DOCK_NODE)]  # 14.7: wayside COMPLETE to D2


def _complete_effects(draft: WorldDraft, action: ProposedAction) -> None:
    state = _manifests(draft)
    target = undelivered_manifest(state)
    if target is None:
        raise ValueError("no undelivered Manifest for the dock")
    incident = draft.incidents[target.incident_id]
    elapsed = draft.now - incident.created_at
    # 14.7: MET when the elapsed time is at most the 120 s target, MISSED otherwise.
    sla = "MET" if elapsed <= target.sla_target_s else "MISSED"
    done = target.model_copy(update={"delivered": True, "elapsed_s": elapsed, "sla_result": sla})
    draft.set_ext(MANIFESTS_KEY, with_manifest(state, done))
    draft.update_incident(target.incident_id, status=IncidentStatus.COMPLETE)
    draft.log(
        "DOCK_DELIVERY_COMPLETE",
        manifest_id=target.manifest_id,
        incident_id=target.incident_id,
        elapsed_s=elapsed,
        sla_result=sla,
    )


# --- registration ------------------------------------------------------------------------


def yard_domain_tools() -> tuple[ToolSpec, ...]:
    """The App 1 domain tools, for `YardDispatcherPlugin.domain_tools()` (wired in task 18.6)."""
    return (
        ToolSpec(
            name=ASSIGN_MANIFEST,
            args_model=AssignManifestArgs,
            description=(
                "Give a Manifest to a Loco as its Custody_Unit. The Incident becomes IN_PROGRESS."
            ),
            apply_effects=_assign_effects,
        ),
        ToolSpec(
            name=HANDOFF_MANIFEST,
            args_model=HandoffManifestArgs,
            routing=RoutingKind.PATH_PLANNER,
            description=(
                "Move a failed Loco's Manifest to another Loco and dispatch that Loco to D2 on "
                "the shortest Route that avoids Locked_Edges and other Locos."
            ),
            derive_commands=_handoff_commands,
            apply_effects=_handoff_effects,
            compensate=_handoff_compensate,
        ),
        ToolSpec(
            name=COMPLETE_DOCK_DELIVERY,
            args_model=CompleteDockDeliveryArgs,
            description=(
                "Mark the D2 Manifest delivered after the Custody_Unit has reached D2. Records "
                "the SLA result and turns the wayside LED green."
            ),
            derive_commands=_complete_commands,
            apply_effects=_complete_effects,
        ),
    )
