"""App 1 (Yard_Dispatcher) world-state extensions (design "App 1 extensions", Requirements 14,
15, 24.4).
Two extensions hold app state in `WorldSnapshot.ext`:
- `app1.manifests` (`ManifestsState`): one Manifest per Incident, its Custody_Unit, its
  Manifest_Route_Command, delivery and cancellation, and the handoff log.
- `app1.reserved_edges` (`ReservedEdgesState`): each Unit's Reserved_Edges and the command id of
  the last `ROUTE` sent to it, which matches a `CMD_REJECTED` against the last route (15.10).
Both extensions use only the public core API (`WorldStateExtension`, `WorldDraft`). Reservation
releases run inside the World_State_Graph transaction of the event that causes them, so no
snapshot shows a released Unit with stale reservations. Locked_Edges are never touched here
(15.3, 15.4, 15.8, 15.10, 15.11).
Approval-time changes to these extensions come from two places. The domain tools in `tools.py`
change custody, the handoff log, and Delivery state. Every approved `ROUTE`, including the one
from the built-in `dispatch_unit`, reaches the route hooks (`on_route_approved` and
`on_route_compensated`), which set or roll back Reserved_Edges and Manifest_Route_Command. The
helpers below are pure so the tools and the hooks reuse them.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import pairwise
from typing import TYPE_CHECKING, ClassVar, Literal, cast

from contracts.messages import CmdRejected, Halted, NodeReached, RouteComplete
from core_engine.grid import EdgeId, NodeName, UnitId, edge_id, is_adjacent
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.models import UnitState, UnitStatus, WorldSnapshot, WorldStateExtension
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from core_engine.actions.models import RouteCommand
    from core_engine.world_state.graph import Compensation

__all__ = [
    "MANIFESTS_KEY",
    "RESERVED_KEY",
    "HandoffLog",
    "Manifest",
    "ManifestsExtension",
    "ManifestsState",
    "ReservedEdgesExtension",
    "ReservedEdgesState",
    "custody_manifest",
    "manifests_of",
    "reserved_of",
    "forget_route_command",
    "release_all",
    "release_edge",
    "replace_reservations",
    "reserved_for",
    "route_edges",
    "undelivered_manifest",
    "with_handoff",
    "with_manifest",
    "with_new_manifest",
]

MANIFESTS_KEY: Literal["app1.manifests"] = "app1.manifests"
RESERVED_KEY: Literal["app1.reserved_edges"] = "app1.reserved_edges"

_UNITS: tuple[UnitId, ...] = ("unit1", "unit2")


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- Manifests -------------------------------------------------------------------------


class Manifest(_Frozen):
    """A priority dispatch order to Dock D2 (Requirement 14.1). Created with its Incident."""

    manifest_id: str = Field(pattern=r"^MAN-[1-9][0-9]*$")  # "MAN-{n}"
    incident_id: str
    dock: Literal["D2"] = "D2"
    cls: Literal["STANDARD", "HEAVY"]  # LONG trigger -> HEAVY, SHORT -> STANDARD
    sla_target_s: int = 120
    custody_unit: UnitId | None = None
    manifest_route_command: str | None = None  # Manifest_Route_Command (14.10-14.12)
    delivered: bool = False
    cancelled: bool = False
    elapsed_s: float | None = None
    sla_result: Literal["MET", "MISSED"] | None = None


class HandoffLog(_Frozen):
    """One logged custody handoff (14.5)."""

    manifest_id: str
    from_unit: UnitId
    to_unit: UnitId
    cause: Literal["FAULT_OBSTACLE", "STATUS_OFFLINE", "STALE", "HALT_LATCHED"]
    at: float  # Clock time of the approval
    command_id: str | None = None  # the handoff's ROUTE; a rolled-back handoff drops its entry


class ManifestsState(_Frozen):
    manifests: Mapping[str, Manifest] = Field(default_factory=dict)
    next_seq: int = Field(default=1, ge=1)  # next "MAN-{n}" number; restarts on reset
    handoffs: tuple[HandoffLog, ...] = ()


def with_new_manifest(
    state: ManifestsState, incident_id: str, trigger: Literal["SHORT", "LONG"]
) -> ManifestsState:
    """Add the Manifest for a new Incident (14.1). Idempotent: an Incident that already has a
    Manifest keeps it, so a repeated event cannot create a second one."""
    if any(m.incident_id == incident_id for m in state.manifests.values()):
        return state
    seq = state.next_seq
    manifest = Manifest(
        manifest_id=f"MAN-{seq}",
        incident_id=incident_id,
        cls="HEAVY" if trigger == "LONG" else "STANDARD",
    )
    return state.model_copy(
        update={
            "manifests": {**state.manifests, manifest.manifest_id: manifest},
            "next_seq": seq + 1,
        }
    )


def with_manifest(state: ManifestsState, manifest: Manifest) -> ManifestsState:
    """Replace one Manifest by its identifier."""
    return state.model_copy(
        update={"manifests": {**state.manifests, manifest.manifest_id: manifest}}
    )


def with_handoff(state: ManifestsState, log: HandoffLog) -> ManifestsState:
    """Append one handoff log entry (14.5)."""
    return state.model_copy(update={"handoffs": (*state.handoffs, log)})


def custody_manifest(state: ManifestsState, unit_id: UnitId) -> Manifest | None:
    """The undelivered, uncancelled Manifest whose Custody_Unit is `unit_id`, if any."""
    return next(
        (
            m
            for m in state.manifests.values()
            if m.custody_unit == unit_id and not m.delivered and not m.cancelled
        ),
        None,
    )


def undelivered_manifest(state: ManifestsState) -> Manifest | None:
    """The undelivered, uncancelled Manifest for Dock D2, if any (at most one, 1.7)."""
    return next((m for m in state.manifests.values() if not m.delivered and not m.cancelled), None)


class ManifestsExtension(WorldStateExtension):
    key: ClassVar[str] = MANIFESTS_KEY
    state_model: ClassVar[type[BaseModel]] = ManifestsState

    def initial(self) -> ManifestsState:
        return ManifestsState()

    def on_incident_cancel(self, draft: WorldDraft, incident_id: str) -> None:
        """24.4: mark the linked Manifest cancelled and clear its Custody_Unit and
        Manifest_Route_Command. Reserved_Edges are left unchanged (reservations are owned by
        `ReservedEdgesExtension`)."""
        state = _manifests(draft, self.key)
        target = next((m for m in state.manifests.values() if m.incident_id == incident_id), None)
        if target is None or target.delivered or target.cancelled:
            return
        cancelled = target.model_copy(
            update={"cancelled": True, "custody_unit": None, "manifest_route_command": None}
        )
        draft.set_ext(self.key, with_manifest(state, cancelled))

    def on_route_approved(self, draft: WorldDraft, command_id: str, command: RouteCommand) -> None:
        """14.10: an approved `ROUTE` with final Node D2 for the Custody_Unit of an undelivered
        Manifest records its command id as the Manifest_Route_Command, replacing any earlier
        one. The record is written in the approval transaction, before the command is
        published."""
        if command.waypoints[-1] != "D2":
            return
        state = _manifests(draft, self.key)
        target = custody_manifest(state, cast(UnitId, command.unit_id))
        if target is None:
            return
        draft.set_ext(
            self.key,
            with_manifest(state, target.model_copy(update={"manifest_route_command": command_id})),
        )

    def on_route_compensated(
        self,
        draft: WorldDraft,
        command_id: str,
        command: RouteCommand,
        compensation: Compensation,
    ) -> None:
        """Roll back what an approved route of this command id set. A record is restored to its
        pre-approval value only while it still holds this command id, as 16.14 does. The handoff
        log entry of a rolled-back handoff is removed."""
        state = _manifests(draft, self.key)
        before = cast(ManifestsState, compensation.before.ext[self.key])
        manifests = dict(state.manifests)
        for m in state.manifests.values():
            if m.manifest_route_command != command_id:
                continue
            prior = before.manifests.get(m.manifest_id)
            restored = prior.manifest_route_command if prior is not None else None
            manifests[m.manifest_id] = m.model_copy(update={"manifest_route_command": restored})
        handoffs = tuple(h for h in state.handoffs if h.command_id != command_id)
        new = state.model_copy(update={"manifests": manifests, "handoffs": handoffs})
        if new != state:
            draft.set_ext(self.key, new)


def _manifests(draft: WorldDraft, key: str) -> ManifestsState:
    return cast(ManifestsState, draft.ext(key))


# --- Reserved_Edges --------------------------------------------------------------------


class ReservedEdgesState(_Frozen):
    by_unit: Mapping[UnitId, frozenset[EdgeId]] = Field(
        default_factory=lambda: {u: frozenset() for u in _UNITS}
    )
    last_route_command: Mapping[UnitId, str] = Field(default_factory=dict)


def reserved_for(state: ReservedEdgesState, unit_id: UnitId) -> frozenset[EdgeId]:
    return state.by_unit.get(unit_id, frozenset())


def route_edges(waypoints: Sequence[str]) -> frozenset[EdgeId]:
    """The Edges of a Route, in order (15.2). A single-waypoint Route has none."""
    return frozenset(edge_id(cast(NodeName, a), cast(NodeName, b)) for a, b in pairwise(waypoints))


def release_all(state: ReservedEdgesState, unit_id: UnitId) -> ReservedEdgesState:
    """Release every Reserved_Edge of `unit_id` (15.4, 15.8, 15.10, 15.11)."""
    if not reserved_for(state, unit_id):
        return state
    return state.model_copy(update={"by_unit": {**state.by_unit, unit_id: frozenset()}})


def release_edge(state: ReservedEdgesState, unit_id: UnitId, e: EdgeId) -> ReservedEdgesState:
    """Release one Edge of `unit_id` and keep its other reservations (15.3)."""
    current = reserved_for(state, unit_id)
    if e not in current:
        return state
    return state.model_copy(update={"by_unit": {**state.by_unit, unit_id: current - {e}}})


def replace_reservations(
    state: ReservedEdgesState, unit_id: UnitId, edges: frozenset[EdgeId], command_id: str
) -> ReservedEdgesState:
    """Replace `unit_id`'s Reserved_Edges with `edges` and record `command_id` as its last ROUTE
    (15.2, 15.10)."""
    return state.model_copy(
        update={
            "by_unit": {**state.by_unit, unit_id: edges},
            "last_route_command": {**state.last_route_command, unit_id: command_id},
        }
    )


def forget_route_command(
    state: ReservedEdgesState, unit_id: UnitId, command_id: str
) -> ReservedEdgesState:
    """Drop `command_id` as the last ROUTE of `unit_id`, if it still is."""
    if state.last_route_command.get(unit_id) != command_id:
        return state
    rest = {u: c for u, c in state.last_route_command.items() if u != unit_id}
    return state.model_copy(update={"last_route_command": rest})


class ReservedEdgesExtension(WorldStateExtension):
    key: ClassVar[str] = RESERVED_KEY
    state_model: ClassVar[type[BaseModel]] = ReservedEdgesState

    def initial(self) -> ReservedEdgesState:
        return ReservedEdgesState()

    def on_unit_event(self, draft: WorldDraft, event: object) -> None:
        """Release reservations on the Unit events of 15.3, 15.8, 15.10, and 15.11.
        `draft.base` is the snapshot from before the message, so the Unit's previous Node is
        still readable when `NODE_REACHED` arrives.
        """
        state = _reserved(draft, self.key)
        if isinstance(event, NodeReached):
            prev = draft.base.units[event.unit_id].node
            if prev == event.node or not is_adjacent(prev, event.node):
                return
            # 15.3: only the Edge from the previous Node to the reached Node is finished.
            new = release_edge(state, event.unit_id, edge_id(prev, event.node))
        elif isinstance(event, RouteComplete):
            new = release_all(state, event.unit_id)  # 15.8
        elif isinstance(event, Halted):
            new = release_all(state, event.unit_id)  # 15.11
        elif isinstance(event, CmdRejected):
            # 15.10: only the rejection of the last ROUTE sent to this Unit releases its Edges.
            if state.last_route_command.get(event.unit_id) != event.command_id:
                return
            new = release_all(state, event.unit_id)
        else:
            return
        if new is not state:
            draft.set_ext(self.key, new)

    def on_unit_status(
        self, draft: WorldDraft, unit_id: UnitId, old: UnitState, new: UnitState
    ) -> None:
        """15.4: a Unit that becomes FAULTED, OFFLINE, or Stale releases all its reservations
        before the next reasoning cycle. The check runs on every status or Stale change, and
        releasing an empty set changes nothing."""
        if new.status not in {UnitStatus.FAULTED, UnitStatus.OFFLINE} and not new.stale:
            return
        state = _reserved(draft, self.key)
        released = release_all(state, unit_id)
        if released is not state:
            draft.set_ext(self.key, released)

    def on_route_approved(self, draft: WorldDraft, command_id: str, command: RouteCommand) -> None:
        """15.2: an approved `ROUTE` replaces its Unit's Reserved_Edges with the Edges of the
        approved Route, in the approval transaction, before the command is published. It also
        records the command id that a later `CMD_REJECTED` is matched against (15.10)."""
        state = _reserved(draft, self.key)
        new = replace_reservations(
            state, cast(UnitId, command.unit_id), route_edges(command.waypoints), command_id
        )
        if new != state:
            draft.set_ext(self.key, new)

    def on_route_compensated(
        self,
        draft: WorldDraft,
        command_id: str,
        command: RouteCommand,
        compensation: Compensation,
    ) -> None:
        """Roll back the reservations of a route that was not delivered or was refused.

        A newer approved `ROUTE` for the same Unit owns the reservations, so nothing changes
        unless this command is still the Unit's last ROUTE. A publish failure restores the
        pre-approval reservations: the Unit may still be flying an earlier Route, and releasing
        its Edges would open a block it still occupies. A `HALT_LATCHED` refusal (6.8) and a
        `CMD_REJECTED` (15.10) release the Unit's reservations.
        """
        state = _reserved(draft, self.key)
        unit_id = cast(UnitId, command.unit_id)
        if state.last_route_command.get(unit_id) != command_id:
            return
        if compensation.cause == "PUBLISH_FAILED":
            before = cast(ReservedEdgesState, compensation.before.ext[self.key])
            restored = replace_reservations(
                state, unit_id, reserved_for(before, unit_id), command_id
            )
            prior = before.last_route_command.get(unit_id)
            new = (
                forget_route_command(restored, unit_id, command_id)
                if prior is None
                else restored.model_copy(
                    update={"last_route_command": {**restored.last_route_command, unit_id: prior}}
                )
            )
        else:
            new = forget_route_command(release_all(state, unit_id), unit_id, command_id)
        if new != state:
            draft.set_ext(self.key, new)


def _reserved(draft: WorldDraft, key: str) -> ReservedEdgesState:
    return cast(ReservedEdgesState, draft.ext(key))


# --- read-only accessors --------------------------------------------------------------
# Used by the Foreman prompt and the Scripted_Fallback_Policy, which read the snapshot only.


def manifests_of(snapshot: WorldSnapshot) -> ManifestsState:
    """The Manifest extension of `snapshot`, typed. Raises TypeError if it is missing."""
    state = snapshot.ext.get(MANIFESTS_KEY)
    if not isinstance(state, ManifestsState):
        raise TypeError(f"snapshot extension {MANIFESTS_KEY!r} is not ManifestsState")
    return state


def reserved_of(snapshot: WorldSnapshot) -> ReservedEdgesState:
    """The Reserved_Edges extension of `snapshot`, typed. Raises TypeError if it is missing."""
    state = snapshot.ext.get(RESERVED_KEY)
    if not isinstance(state, ReservedEdgesState):
        raise TypeError(f"snapshot extension {RESERVED_KEY!r} is not ReservedEdgesState")
    return state
