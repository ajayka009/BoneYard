"""App 2 (Drone_DFR_UTM) world-state extensions (design "App 2 extensions", Requirements 16-19,
24.5).

Four extensions hold app state in `WorldSnapshot.ext`:

- `app2.flight_plans` (`FlightPlansState`): each Unit's Flight_Plan, the Nodes and Edges of its
  approved Route that it has not finished yet, at the Route's Flight_Level (16.10-16.12).
- `app2.tfrs` (`TfrState`): the active TFRs keyed by Edge, with their reason text and time
  (17.2, 17.3). The TFR lock itself lives in the core Locked_Edges with reason `TFR`.
- `app2.overwatch` (`OverwatchState`): one Overwatch_Station per Incident, with the Unit assigned
  to it and the accumulated overwatch time (16.1, 16.5, 18.5-18.7).
- `app2.approval_effects` (`ApprovalEffectsState`): for each approved ROUTE, the Flight_Plan and
  the station assignment and Incident status that the approval changed, keyed by command id. A
  publish failure, a `HALT_LATCHED` refusal, or a `CMD_REJECTED` rolls back exactly these values
  (16.13, 16.14). It is a separate extension because the design names `ApprovalEffectsState` as
  its own model.

Extension hooks run inside the World_State_Graph transaction and use only the public core API
(`WorldStateExtension`, `WorldDraft`). Every hook that changes an Incident's status uses
`WorldDraft.update_incident`, so the terminal-status rule (1.13) still applies.

Approval-time state (the Flight_Plan replacement and the rollback records) is written from the
`on_route_approved` and `on_route_compensated` hooks. Tool-level effects (choosing the station,
declaring a TFR, changing the Incident status) belong to the domain tools in task 21.2.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from itertools import pairwise
from typing import TYPE_CHECKING, ClassVar, Final, Literal, cast

from contracts.messages import (
    CmdRejected,
    EdgeId,
    Halted,
    NodeName,
    NodeReached,
    RouteComplete,
    UnitId,
)
from core_engine.grid import edge_id
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.models import (
    TERMINAL,
    IncidentStatus,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    WorldStateExtension,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from core_engine.actions.models import RouteCommand
    from core_engine.world_state.graph import Compensation

__all__ = [
    "APPROVAL_EFFECTS_KEY",
    "FLIGHT_PLANS_KEY",
    "OVERWATCH_KEY",
    "TFRS_KEY",
    "ApprovalEffect",
    "ApprovalEffectsExtension",
    "ApprovalEffectsState",
    "FlightPlan",
    "FlightPlansExtension",
    "FlightPlansState",
    "IncidentClass",
    "OverwatchExtension",
    "OverwatchState",
    "OverwatchStation",
    "Tfr",
    "TfrExtension",
    "TfrState",
    "approval_effects_of",
    "flight_plans_of",
    "overwatch_of",
    "plan_from_route",
    "release_reached",
    "route_edges",
    "tfrs_of",
    "with_station",
    "with_tfr",
    "without_tfr",
]

FLIGHT_PLANS_KEY: Final[Literal["app2.flight_plans"]] = "app2.flight_plans"
TFRS_KEY: Final[Literal["app2.tfrs"]] = "app2.tfrs"
OVERWATCH_KEY: Final[Literal["app2.overwatch"]] = "app2.overwatch"
APPROVAL_EFFECTS_KEY: Final[Literal["app2.approval_effects"]] = "app2.approval_effects"

#: Unit statuses that end a Flight_Plan (16.12): a faulted, offline, or restoring Unit is not
#: flying the Route any more, and a Stale Unit cannot be trusted to be.
_PLAN_ENDING_STATUSES: Final = frozenset(
    {UnitStatus.FAULTED, UnitStatus.OFFLINE, UnitStatus.AWAITING_RESTORE}
)


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def route_edges(nodes: Sequence[str]) -> frozenset[EdgeId]:
    """The Edges joining consecutive Nodes of a Route. A single-Node Route has none."""
    return frozenset(edge_id(cast(NodeName, a), cast(NodeName, b)) for a, b in pairwise(nodes))


# --- Flight_Plans (16.10-16.12) -------------------------------------------------------


class FlightPlan(_Frozen):
    """The unfinished part of an approved sortie or RTH Route (16.10).

    `nodes` starts at the Node the Unit was last at, followed by the Nodes it still has to reach.
    `edges` are the Edges joining consecutive `nodes`, so the plan's separation from other
    Units' plans (17.9) can be checked from either field.
    """

    nodes: tuple[NodeName, ...] = Field(min_length=1, max_length=16)
    edges: frozenset[EdgeId]
    flight_level_ft: int = Field(ge=0, le=10_000)
    command_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def _edges_join_nodes(self) -> FlightPlan:
        if self.edges != route_edges(self.nodes):
            raise ValueError("edges must be the Edges joining consecutive nodes")
        return self


def plan_from_route(
    waypoints: Sequence[str], flight_level_ft: int, command_id: str
) -> FlightPlan:
    """The Flight_Plan an approved `ROUTE` at `flight_level_ft` creates (16.10)."""
    nodes = tuple(cast(NodeName, n) for n in waypoints)
    return FlightPlan(
        nodes=nodes,
        edges=route_edges(nodes),
        flight_level_ft=flight_level_ft,
        command_id=command_id,
    )


def release_reached(plan: FlightPlan, previous: str, reached: str) -> FlightPlan:
    """Finish the previous Node and the Edge joining it to the reached Node (16.11).

    Every other part of the plan is kept. A `NODE_REACHED` that does not follow the plan's next
    step returns the same plan object, so callers can detect "nothing released" with `is`.
    """
    if len(plan.nodes) < 2 or plan.nodes[0] != previous or plan.nodes[1] != reached:
        return plan
    return plan.model_copy(
        update={
            "nodes": plan.nodes[1:],
            "edges": plan.edges - {edge_id(cast(NodeName, previous), cast(NodeName, reached))},
        }
    )


class FlightPlansState(_Frozen):
    by_unit: Mapping[UnitId, FlightPlan] = Field(default_factory=dict)
    # The command id of the last ROUTE sent to each Unit. A CMD_REJECTED for it ends the plan
    # (16.12), so it is kept after the plan itself is cleared.
    last_route_command: Mapping[UnitId, str] = Field(default_factory=dict)


def plan_of(state: FlightPlansState, unit_id: str) -> FlightPlan | None:
    return state.by_unit.get(unit_id)  # type: ignore[arg-type]


def with_plan(state: FlightPlansState, unit_id: str, plan: FlightPlan | None) -> FlightPlansState:
    """Replace (or remove, when `plan` is None) one Unit's Flight_Plan."""
    by_unit = {u: p for u, p in state.by_unit.items() if u != unit_id}
    if plan is not None:
        by_unit[cast(UnitId, unit_id)] = plan
    return state.model_copy(update={"by_unit": by_unit})


def with_last_route(
    state: FlightPlansState, unit_id: str, command_id: str | None
) -> FlightPlansState:
    last = {u: c for u, c in state.last_route_command.items() if u != unit_id}
    if command_id is not None:
        last[cast(UnitId, unit_id)] = command_id
    return state.model_copy(update={"last_route_command": last})


class FlightPlansExtension(WorldStateExtension):
    key: ClassVar[str] = FLIGHT_PLANS_KEY
    state_model: ClassVar[type[BaseModel]] = FlightPlansState

    def initial(self) -> FlightPlansState:
        return FlightPlansState()

    def on_unit_event(self, draft: WorldDraft, event: object) -> None:
        """16.11, 16.12: release the Flight_Plan on the Unit events that end or advance it."""
        state = _flight_plans(draft, self.key)
        if isinstance(event, NodeReached):
            plan = plan_of(state, event.unit_id)
            if plan is None:
                return
            # draft.base is the snapshot from before this message, so it still has the Node the
            # Unit was at when the plan was last advanced.
            previous = draft.base.units[event.unit_id].node
            released = release_reached(plan, previous, event.node)
            if released is not plan:
                draft.set_ext(self.key, with_plan(state, event.unit_id, released))
        elif isinstance(event, (RouteComplete, Halted)):
            _clear_plan(draft, self.key, state, event.unit_id)
        elif isinstance(event, CmdRejected) and _is_last_route(state, event):
            # 16.12: only the rejection of the last ROUTE sent to the Unit ends its plan.
            _clear_plan(draft, self.key, state, event.unit_id)

    def on_unit_status(
        self, draft: WorldDraft, unit_id: UnitId, old: UnitState, new: UnitState
    ) -> None:
        """16.12: a Unit that becomes FAULTED, OFFLINE, AWAITING_RESTORE, or Stale clears its
        Flight_Plan. The Station assignment of that Unit is kept (18.11), and the assignment is
        not part of this hook."""
        if new.status not in _PLAN_ENDING_STATUSES and not new.stale:
            return
        _clear_plan(draft, self.key, _flight_plans(draft, self.key), unit_id)

    def on_route_approved(self, draft: WorldDraft, command_id: str, command: RouteCommand) -> None:
        """16.10: an approved sortie or RTH replaces the Unit's Flight_Plan with the Route at the
        command's Flight_Level, in the approval transaction, before the ROUTE is published. A
        ROUTE without a Flight_Level clears the plan, because App 2 flies only at a level."""
        state = _flight_plans(draft, self.key)
        unit_id = command.unit_id
        plan = (
            plan_from_route(command.waypoints, command.flight_level_ft, command_id)
            if command.flight_level_ft is not None
            else None
        )
        new = with_last_route(with_plan(state, unit_id, plan), unit_id, command_id)
        if new != state:
            draft.set_ext(self.key, new)

    def on_route_compensated(
        self,
        draft: WorldDraft,
        command_id: str,
        command: RouteCommand,
        compensation: Compensation,
    ) -> None:
        """16.13, 16.14: roll back the Flight_Plan this approval set.

        A publish failure or a HALT_LATCHED refusal restores the plan the Unit held before the
        approval. A CMD_REJECTED only clears the plan. Either way the rollback applies only while
        this command still owns the plan, so a newer approval is never undone.
        """
        state = _flight_plans(draft, self.key)
        unit_id = command.unit_id
        current = plan_of(state, unit_id)
        if current is None or current.command_id != command_id:
            return
        if compensation.cause == "CMD_REJECTED":
            new = with_plan(state, unit_id, None)
        else:
            effect = approval_effects_of(compensation.approved).by_command.get(command_id)
            before_plan = effect.before_plan if effect is not None else None
            prior = flight_plans_of(compensation.before).last_route_command.get(unit_id)  # type: ignore[arg-type]
            new = with_last_route(
                with_plan(state, unit_id, before_plan), unit_id, prior
            )
        if new != state:
            draft.set_ext(self.key, new)


def _is_last_route(state: FlightPlansState, event: CmdRejected) -> bool:
    """True when the rejected command is the last ROUTE sent to the Unit (16.12)."""
    return state.last_route_command.get(event.unit_id) == event.command_id  # type: ignore[arg-type]


def _clear_plan(draft: WorldDraft, key: str, state: FlightPlansState, unit_id: str) -> None:
    if plan_of(state, unit_id) is None:
        return
    draft.set_ext(key, with_plan(state, unit_id, None))


# --- TFRs (17.2, 17.3, 17.5) -----------------------------------------------------------


class Tfr(_Frozen):
    """An active Temporary Flight Restriction on one Edge (D12)."""

    edge_id: EdgeId
    reason: str = Field(min_length=1, max_length=200)
    declared_at: float


class TfrState(_Frozen):
    active: Mapping[EdgeId, Tfr] = Field(default_factory=dict)


def with_tfr(state: TfrState, edge: str, reason: str, at: float) -> TfrState:
    """Record a TFR on `edge`. An Edge that already has one keeps its original reason and time
    (17.3, idempotence)."""
    key = cast(EdgeId, edge)
    if key in state.active:
        return state
    tfr = Tfr(edge_id=key, reason=reason, declared_at=at)
    return state.model_copy(update={"active": {**state.active, key: tfr}})


def without_tfr(state: TfrState, edge: str) -> TfrState:
    """Remove the TFR on `edge`, if any (17.5)."""
    key = cast(EdgeId, edge)
    if key not in state.active:
        return state
    return state.model_copy(update={"active": {e: t for e, t in state.active.items() if e != key}})


class TfrExtension(WorldStateExtension):
    key: ClassVar[str] = TFRS_KEY
    state_model: ClassVar[type[BaseModel]] = TfrState

    def initial(self) -> TfrState:
        return TfrState()

    def on_obstacle_cleared(
        self, draft: WorldDraft, edge_id: EdgeId, reason: object, session: str
    ) -> None:
        """17.5: Clear_Obstacle closes the TFR on the Edge in the same update that unlocks it,
        and logs the Edge, the Operator session, and the Clock time."""
        state = cast(TfrState, draft.ext(self.key))
        if edge_id not in state.active:
            return
        draft.set_ext(self.key, without_tfr(state, edge_id))
        draft.log("TFR_CLOSED", edge_id=edge_id, session=session, at=draft.now)


# --- Overwatch stations (16.1, 16.5, 18.5-18.7, 24.5) -----------------------------------


class IncidentClass(StrEnum):
    """Incident classification (16.1): SHORT is a 911 CAD emergency, LONG an infrastructure
    thermal anomaly."""

    CAD_911 = "CAD_911"
    THERMAL_ANOMALY = "THERMAL_ANOMALY"


class OverwatchStation(_Frozen):
    """The Overwatch_Station of one Incident (16.1). `accumulating` is cleared by completion
    (18.8, `completed_at` records when, task 21.4) and by cancellation (24.5)."""

    incident_id: str
    sector: Literal["D2"] = "D2"
    incident_class: IncidentClass
    assigned_unit: UnitId | None = None
    accumulated_s: float = Field(default=0.0, ge=0)
    first_established_at: float | None = None  # freezes the response stopwatch (19.5)
    stopped_at: float | None = None  # cancellation time when never established (19.9)
    accumulating: bool = True
    last_tick_at: float | None = None  # Clock time of the last overwatch tick (task 21.4)
    completed_at: float | None = None  # Clock time of completion under 18.8


class OverwatchState(_Frozen):
    stations: Mapping[str, OverwatchStation] = Field(default_factory=dict)  # by incident id


def with_station(state: OverwatchState, station: OverwatchStation) -> OverwatchState:
    return state.model_copy(update={"stations": {**state.stations, station.incident_id: station}})


class OverwatchExtension(WorldStateExtension):
    key: ClassVar[str] = OVERWATCH_KEY
    state_model: ClassVar[type[BaseModel]] = OverwatchState

    def initial(self) -> OverwatchState:
        return OverwatchState()

    def on_incident_cancel(self, draft: WorldDraft, incident_id: str) -> None:
        """24.5: an Incident_Cancel vacates the station and stops its accumulation. The
        stopwatch stops at the cancellation time when the station was never established (19.9).
        Flight_Plans are not touched."""
        state = cast(OverwatchState, draft.ext(self.key))
        station = state.stations.get(incident_id)
        if station is None:
            return
        update: dict[str, object] = {"assigned_unit": None, "accumulating": False}
        if station.first_established_at is None and station.stopped_at is None:
            update["stopped_at"] = draft.now
        draft.set_ext(self.key, with_station(state, station.model_copy(update=update)))

    def on_route_compensated(
        self,
        draft: WorldDraft,
        command_id: str,
        command: RouteCommand,
        compensation: Compensation,
    ) -> None:
        """16.13, 16.14: restore the station assignment and the Incident status that the
        approval changed. Only an open Incident is touched (1.13). A CMD_REJECTED restores the
        values only while they still hold what the approval set. A publish failure or a
        HALT_LATCHED refusal restores the values unconditionally (16.13). Accumulated overwatch
        time is never changed here."""
        # Only a record that is still current may roll back. A newer ROUTE for the same Unit drops
        # the older record (see ApprovalEffectsExtension), so a late rejection of the older command
        # leaves the station alone. This extension runs before ApprovalEffectsExtension in the
        # hook order, so the record is still present in the draft while this hook runs.
        current = cast(ApprovalEffectsState, draft.ext(APPROVAL_EFFECTS_KEY))
        effect = current.by_command.get(command_id)
        if effect is None or effect.incident_id is None or effect.before_status is None:
            return
        incident = draft.incidents.get(effect.incident_id)
        state = cast(OverwatchState, draft.ext(self.key))
        station = state.stations.get(effect.incident_id)
        if incident is None or station is None or incident.status in TERMINAL:
            return
        if compensation.cause == "CMD_REJECTED" and not (
            station.assigned_unit == effect.after_assigned
            and incident.status == effect.after_status
        ):
            return
        if station.assigned_unit != effect.before_assigned:
            draft.set_ext(
                self.key,
                with_station(
                    state,
                    station.model_copy(update={"assigned_unit": effect.before_assigned}),
                ),
            )
        if incident.status != effect.before_status:
            draft.update_incident(effect.incident_id, status=effect.before_status)


# --- approval effects (16.13, 16.14) ----------------------------------------------------


class ApprovalEffect(_Frozen):
    """What one approved ROUTE changed, for compensation (design "Data Models").

    `incident_id` names the Incident whose station assignment or status the approval changed,
    or is None when it changed neither. The `before_*` and `after_*` fields then hold that
    Incident's values from before and right after the approval.
    """

    command_id: str
    unit_id: UnitId
    incident_id: str | None = None
    before_plan: FlightPlan | None = None
    before_assigned: UnitId | None = None
    before_status: IncidentStatus | None = None
    after_assigned: UnitId | None = None
    after_status: IncidentStatus | None = None

    @model_validator(mode="after")
    def _incident_values_present(self) -> ApprovalEffect:
        has_incident = self.incident_id is not None
        if has_incident and (self.before_status is None or self.after_status is None):
            raise ValueError("an effect on an Incident records its status before and after")
        return self


class ApprovalEffectsState(_Frozen):
    by_command: Mapping[str, ApprovalEffect] = Field(default_factory=dict)


def _station_change(
    draft: WorldDraft,
) -> tuple[str | None, UnitId | None, IncidentStatus | None, UnitId | None, IncidentStatus | None]:
    """The first Incident (by id) whose station assignment or status differs between the start of
    the transaction and now. An approval changes at most one station (16.5, 16.8)."""
    before = overwatch_of(draft.base)
    after = cast(OverwatchState, draft.ext(OVERWATCH_KEY))
    for incident_id in sorted(after.stations):
        b_station = before.stations.get(incident_id)
        a_station = after.stations[incident_id]
        b_inc = draft.base.incidents.get(incident_id)
        a_inc = draft.incidents.get(incident_id)
        if b_station is None or b_inc is None or a_inc is None:
            continue
        if b_station.assigned_unit != a_station.assigned_unit or b_inc.status != a_inc.status:
            return (
                incident_id,
                b_station.assigned_unit,
                b_inc.status,
                a_station.assigned_unit,
                a_inc.status,
            )
    return None, None, None, None, None


class ApprovalEffectsExtension(WorldStateExtension):
    key: ClassVar[str] = APPROVAL_EFFECTS_KEY
    state_model: ClassVar[type[BaseModel]] = ApprovalEffectsState

    def initial(self) -> ApprovalEffectsState:
        return ApprovalEffectsState()

    def on_route_approved(self, draft: WorldDraft, command_id: str, command: RouteCommand) -> None:
        """Record what this approval changed, against the values from before the transaction.

        Earlier records of the same Unit are dropped: the newer ROUTE replaces the Unit's plan,
        so an older approval can no longer be rolled back safely.
        """
        state = cast(ApprovalEffectsState, draft.ext(self.key))
        unit_id = command.unit_id
        incident_id, before_assigned, before_status, after_assigned, after_status = _station_change(
            draft
        )
        effect = ApprovalEffect(
            command_id=command_id,
            unit_id=unit_id,
            incident_id=incident_id,
            before_plan=plan_of(flight_plans_of(draft.base), unit_id),
            before_assigned=before_assigned,
            before_status=before_status,
            after_assigned=after_assigned,
            after_status=after_status,
        )
        kept = {c: e for c, e in state.by_command.items() if e.unit_id != unit_id}
        draft.set_ext(self.key, ApprovalEffectsState(by_command={**kept, command_id: effect}))

    def on_unit_event(self, draft: WorldDraft, event: object) -> None:
        """A RouteComplete or HALTED ends the Unit's approvals: nothing is left to roll back."""
        if not isinstance(event, (RouteComplete, Halted)):
            return
        state = cast(ApprovalEffectsState, draft.ext(self.key))
        kept = {c: e for c, e in state.by_command.items() if e.unit_id != event.unit_id}
        if len(kept) != len(state.by_command):
            draft.set_ext(self.key, ApprovalEffectsState(by_command=kept))

    def on_route_compensated(
        self,
        draft: WorldDraft,
        command_id: str,
        command: RouteCommand,
        compensation: Compensation,
    ) -> None:
        """The rollback consumes its record. Other extensions read the record from
        `compensation.approved`, so the order of extension hooks does not matter."""
        state = cast(ApprovalEffectsState, draft.ext(self.key))
        if command_id in state.by_command:
            kept = {c: e for c, e in state.by_command.items() if c != command_id}
            draft.set_ext(self.key, ApprovalEffectsState(by_command=kept))


# --- typed accessors --------------------------------------------------------------------
# Used by the hooks above, the Foreman prompt, and tests. They read the snapshot only.


def flight_plans_of(snapshot: WorldSnapshot) -> FlightPlansState:
    state = snapshot.ext.get(FLIGHT_PLANS_KEY)
    if not isinstance(state, FlightPlansState):
        raise TypeError(f"snapshot extension {FLIGHT_PLANS_KEY!r} is not FlightPlansState")
    return state


def tfrs_of(snapshot: WorldSnapshot) -> TfrState:
    state = snapshot.ext.get(TFRS_KEY)
    if not isinstance(state, TfrState):
        raise TypeError(f"snapshot extension {TFRS_KEY!r} is not TfrState")
    return state


def overwatch_of(snapshot: WorldSnapshot) -> OverwatchState:
    state = snapshot.ext.get(OVERWATCH_KEY)
    if not isinstance(state, OverwatchState):
        raise TypeError(f"snapshot extension {OVERWATCH_KEY!r} is not OverwatchState")
    return state


def approval_effects_of(snapshot: WorldSnapshot) -> ApprovalEffectsState:
    state = snapshot.ext.get(APPROVAL_EFFECTS_KEY)
    if not isinstance(state, ApprovalEffectsState):
        raise TypeError(f"snapshot extension {APPROVAL_EFFECTS_KEY!r} is not ApprovalEffectsState")
    return state


def _flight_plans(draft: WorldDraft, key: str) -> FlightPlansState:
    return cast(FlightPlansState, draft.ext(key))
