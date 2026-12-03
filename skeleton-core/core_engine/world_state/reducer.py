"""Pure unit-message and sector-alert reducer (Requirement 1, design "WorldStateGraph").

`reduce(snapshot, msg, now)` returns `(snapshot', triggers, log)`. It reads nothing but its
arguments and has no side effects, so the World_State_Graph actor (task 4.4) can apply one
message as one update (1.2) and a property test can compare it with an independent reference
fold. The reducer never changes `WorldSnapshot.version` (the actor bumps it on commit), never
touches extension state (extension hooks run on the same draft in the actor), and never reads
or writes a Unit's `halt_latch` (1.14).

A discarded message returns the input snapshot object unchanged, no triggers, and one log
entry explaining why.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Container, Final, Literal, Mapping

from contracts.messages import (
    AuxDone,
    CmdRejected,
    FaultObstacle,
    Halted,
    NodeReached,
    PositionLost,
    Recovered,
    RouteComplete,
    SectorAlert,
    StatusOffline,
    Telemetry,
)
from core_engine.grid import SECTOR_NODES, edge_endpoints, is_edge, is_node
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    LockReason,
    RouteCompletion,
    UnitState,
    UnitStatus,
    WorldSnapshot,
)
from core_engine.world_state.predicates import is_open

__all__ = [
    "ReducerLog",
    "ReducerMessage",
    "ReducerResult",
    "Trigger",
    "TriggerKind",
    "reduce",
    "sector_complete_trigger",
]

TriggerKind = Literal[
    "NEW_INCIDENT",
    "FAULT_OBSTACLE",
    "STATUS_OFFLINE",
    "POSITION_LOST",
    "ROUTE_COMPLETE",
    "RECOVERED",
    "HALTED",
    "CMD_REJECTED",
    "STALE",
    "BATTERY_THRESHOLD",
    "RECOVERY_BLOCKED",
    "UNIT_RELEASED",
    "UNIT_AVAILABLE",
    "RETRY",
    "SECTOR_COMPLETE",
]
"""Foreman trigger events (4.1). The reducer raises `NEW_INCIDENT` through `CMD_REJECTED`; the
actor raises `STALE` for a `MarkStale` mutation. `BATTERY_THRESHOLD` (downward crossing of an
app-registered threshold), `RECOVERY_BLOCKED` (10.9), `UNIT_RELEASED` (25.10, 25.11), and the
internal `UNIT_AVAILABLE` (4.7) and `RETRY` (24.1) triggers are built by
`core_engine.agent.triggers`. `SECTOR_COMPLETE` is not a Foreman trigger: an app raises it from
a transaction that completed an Incident, and the SystemActionScheduler sends the gated wayside
`COMPLETE` for it (see `sector_complete_trigger`)."""


@dataclass(frozen=True)
class Trigger:
    """A trigger raised by a reduced message or a transaction. Concerned_Incident lookup and the
    Rejection_Streak entry for `CMD_REJECTED` are the CycleRunner's job (task 7.4)."""

    kind: TriggerKind
    at: float
    unit_id: str | None = None
    incident_id: str | None = None
    command_id: str | None = None
    edge_id: str | None = None
    node: str | None = None
    threshold: int | None = None  # BATTERY_THRESHOLD only: the crossed threshold in percent
    sector: str | None = None  # SECTOR_COMPLETE only: the Sector whose wayside gets COMPLETE


def sector_complete_trigger(incident_id: str, sector: str, at: float) -> Trigger:
    """The `SECTOR_COMPLETE` trigger for an Incident that the current transaction set to
    `COMPLETE`. Raise it with `WorldDraft.emit` in the same transaction as the completion, so the
    trigger is published only if that commit happens."""
    return Trigger("SECTOR_COMPLETE", at, incident_id=incident_id, sector=sector)


@dataclass(frozen=True)
class ReducerLog:
    """A structured log entry. `event` is a stable name; `fields` holds the details."""

    event: str
    fields: Mapping[str, Any] = field(default_factory=dict)


ReducerMessage = (
    Telemetry
    | NodeReached
    | RouteComplete
    | FaultObstacle
    | CmdRejected
    | Recovered
    | Halted
    | AuxDone
    | PositionLost
    | StatusOffline
    | SectorAlert
)

ReducerResult = tuple[WorldSnapshot, tuple[Trigger, ...], tuple[ReducerLog, ...]]

_POSITION_FROZEN: Final = frozenset({UnitStatus.OFFLINE, UnitStatus.AWAITING_RESTORE})


def reduce(
    snapshot: WorldSnapshot,
    msg: ReducerMessage,
    now: float,
    *,
    run_id: str = "local",
    incident_seq: int | None = None,
    known_commands: Container[str] = frozenset(),
) -> ReducerResult:
    """Apply one parsed message to `snapshot` at Core Clock time `now`.

    - `run_id` and `incident_seq` form the new Incident id `INC-{run_id}-{incident_seq}` for a
      sector alert. The actor passes a per-run counter so ids stay unique across resets; when
      `incident_seq` is None, the reducer uses the smallest positive n not already in use.
    - `known_commands` holds the command ids of approved, published actions (the publisher's
      `command_id -> (action_id, incident_id)` record). A `CMD_REJECTED` for such a command, or
      for the Unit's `active_route`, raises a trigger; any other one is only logged.
    """
    if isinstance(msg, SectorAlert):
        return _reduce_alert(snapshot, msg, now, run_id, incident_seq)

    unit_id = getattr(msg, "unit_id", None)
    unit = snapshot.units.get(unit_id) if isinstance(unit_id, str) else None
    if unit is None:
        return _discard(snapshot, "UNKNOWN_UNIT", msg, unit_id=unit_id)

    # 1.3: sequence check for everything but the Last Will / heartbeat-loss STATUS_OFFLINE.
    if not isinstance(msg, StatusOffline):
        seq = msg.seq
        if unit.last_seq is not None and seq <= unit.last_seq:
            return _discard(snapshot, "STALE_SEQ", msg, seq=seq, last_seq=unit.last_seq)

    bad = _unknown_identifier(msg)
    if bad is not None:
        return _discard(snapshot, "UNKNOWN_IDENTIFIER", msg, field=bad[0], value=bad[1])

    handler = _HANDLERS.get(type(msg))
    if handler is None:
        return _discard(snapshot, "UNSUPPORTED_MESSAGE", msg)
    return handler(snapshot, unit, msg, now, known_commands)


# --- helpers -----------------------------------------------------------------


def _describe(msg: object) -> dict[str, Any]:
    out: dict[str, Any] = {"message": type(msg).__name__}
    for name in ("unit_id", "type", "seq", "sector", "trigger"):
        value = getattr(msg, name, None)
        if value is not None:
            out[name] = value
    return out


def _discard(snapshot: WorldSnapshot, reason: str, msg: object, **fields: Any) -> ReducerResult:
    return snapshot, (), (ReducerLog("MESSAGE_DISCARDED", {"reason": reason, **_describe(msg), **fields}),)


def _unknown_identifier(msg: object) -> tuple[str, Any] | None:
    """The first Node or Edge_ID field that names nothing in the Grid (1.10).

    `FAULT_OBSTACLE.edge_id` is exempt: an empty or unknown Edge still faults the Unit."""
    node = getattr(msg, "node", None)
    if node is not None and not is_node(node):
        return "node", node
    if not isinstance(msg, FaultObstacle):
        edge = getattr(msg, "edge_id", None)
        if edge not in (None, "") and not is_edge(edge):
            return "edge_id", edge
    return None


def _far_node(edge: str | None, node: str) -> str | None:
    """The endpoint of `edge` other than `node`; None when `node` is not an endpoint."""
    if edge is None or not is_edge(edge):
        return None
    a, b = edge_endpoints(edge)  # type: ignore[arg-type]
    if node == a:
        return b
    if node == b:
        return a
    return None


def _with_unit(snapshot: WorldSnapshot, unit: UnitState, **changes: Any) -> WorldSnapshot:
    new_unit = unit.model_copy(update=changes)
    return snapshot.model_copy(update={"units": {**snapshot.units, unit.unit_id: new_unit}})


def _clear_route_if(unit: UnitState, command_id: str) -> dict[str, Any]:
    if unit.active_route is not None and unit.active_route.command_id == command_id:
        return {"active_route": None}
    return {}


def _applied(event: str, msg: object, **fields: Any) -> tuple[ReducerLog, ...]:
    return (ReducerLog(event, {**_describe(msg), **fields}),)


# --- unit message handlers ---------------------------------------------------


def _telemetry(s: WorldSnapshot, u: UnitState, m: Telemetry, now: float, _k: Any) -> ReducerResult:
    common = {
        "battery_pct": m.battery_pct,
        "flight_level_ft": m.flight_level_ft,
        "last_seq": m.seq,
        "last_telemetry_at": now,
        "stale": False,  # 1.9
    }
    if u.status in _POSITION_FROZEN:
        # 10.6: a Unit heard from after OFFLINE waits in AWAITING_RESTORE at its last known
        # Node until Restore_Unit; a Unit already AWAITING_RESTORE stays there.
        s2 = _with_unit(s, u, status=UnitStatus.AWAITING_RESTORE, **common)
        return s2, (), _applied("TELEMETRY_AWAITING_RESTORE", m, previous=str(u.status))
    s2 = _with_unit(
        s,
        u,
        node=m.node,
        edge=m.edge_id or None,
        status=UnitStatus(m.status),
        **common,
    )
    return s2, (), ()


def _status_offline(s: WorldSnapshot, u: UnitState, m: StatusOffline, now: float, _k: Any) -> ReducerResult:
    # 1.5: keep Node, Edge, battery, Flight_Level; reset the sequence so the next message applies.
    s2 = _with_unit(s, u, status=UnitStatus.OFFLINE, last_seq=None)
    return (
        s2,
        (Trigger("STATUS_OFFLINE", now, unit_id=u.unit_id),),
        _applied("UNIT_OFFLINE", m, lwt=m.lwt),
    )


def _fault_obstacle(s: WorldSnapshot, u: UnitState, m: FaultObstacle, now: float, _k: Any) -> ReducerResult:
    trigger = Trigger("FAULT_OBSTACLE", now, unit_id=u.unit_id, edge_id=m.edge_id, node=m.node)
    if not is_edge(m.edge_id):
        # 1.10 exception: fault the Unit, add no lock.
        s2 = _with_unit(s, u, status=UnitStatus.FAULTED, last_seq=m.seq)
        return s2, (trigger,), _applied("FAULT_WITHOUT_EDGE", m, edge_id=m.edge_id)
    # 1.6: halted on the Edge at its last reported Flight_Level (kept), lock if not locked.
    s2 = _with_unit(
        s,
        u,
        status=UnitStatus.FAULTED,
        node=m.node,
        edge=m.edge_id,
        halted_edge=m.edge_id,
        far_node=_far_node(m.edge_id, m.node),
        last_seq=m.seq,
    )
    if m.edge_id not in s2.locked_edges:
        s2 = s2.model_copy(
            update={"locked_edges": {**s2.locked_edges, m.edge_id: LockReason.FAULT_OBSTACLE}}
        )
    return s2, (trigger,), _applied("UNIT_FAULTED", m, edge_id=m.edge_id)


def _position_lost(s: WorldSnapshot, u: UnitState, m: PositionLost, now: float, _k: Any) -> ReducerResult:
    # 1.11: keep Node, Edge, Flight_Level; Locked_Edges unchanged.
    s2 = _with_unit(s, u, status=UnitStatus.AWAITING_RESTORE, last_seq=m.seq)
    return s2, (Trigger("POSITION_LOST", now, unit_id=u.unit_id),), _applied("POSITION_LOST", m)


def _node_reached(s: WorldSnapshot, u: UnitState, m: NodeReached, now: float, _k: Any) -> ReducerResult:
    s2 = _with_unit(s, u, node=m.node, edge=None, last_seq=m.seq)
    return s2, (), ()


def _route_complete(s: WorldSnapshot, u: UnitState, m: RouteComplete, now: float, _k: Any) -> ReducerResult:
    s2 = _with_unit(
        s,
        u,
        status=UnitStatus.IDLE,
        node=m.node,
        edge=None,
        last_route_complete=RouteCompletion(command_id=m.command_id, node=m.node),
        last_seq=m.seq,
        **_clear_route_if(u, m.command_id),
    )
    trigger = Trigger("ROUTE_COMPLETE", now, unit_id=u.unit_id, command_id=m.command_id, node=m.node)
    return s2, (trigger,), _applied("ROUTE_COMPLETE", m, command_id=m.command_id)


def _recovered(s: WorldSnapshot, u: UnitState, m: Recovered, now: float, _k: Any) -> ReducerResult:
    node = u.far_node if u.far_node is not None else m.node
    s2 = _with_unit(
        s,
        u,
        status=UnitStatus.IDLE,
        node=node,
        edge=None,
        halted_edge=None,
        far_node=None,
        last_seq=m.seq,
    )
    return s2, (Trigger("RECOVERED", now, unit_id=u.unit_id, node=node),), _applied("RECOVERED", m, node=node)


def _halted(s: WorldSnapshot, u: UnitState, m: Halted, now: float, _k: Any) -> ReducerResult:
    if u.status in _POSITION_FROZEN:
        # 1.12: log only while OFFLINE or AWAITING_RESTORE.
        return s, (), _applied("HALTED_IGNORED", m, status=str(u.status), command_id=m.command_id)
    edge = m.edge_id or None
    if edge is not None or u.status is UnitStatus.FAULTED:
        halted_edge = edge if edge is not None else u.halted_edge
        far = _far_node(halted_edge, m.node)
        changes: dict[str, Any] = {
            "status": UnitStatus.FAULTED,
            "halted_edge": halted_edge,
            "far_node": far if far is not None else u.far_node,
        }
    else:
        changes = {"status": UnitStatus.IDLE, "halted_edge": None, "far_node": None}
    s2 = _with_unit(
        s,
        u,
        node=m.node,
        edge=edge,
        flight_level_ft=m.flight_level_ft,
        active_route=None,
        last_seq=m.seq,
        **changes,
    )
    trigger = Trigger("HALTED", now, unit_id=u.unit_id, command_id=m.command_id, edge_id=edge, node=m.node)
    return s2, (trigger,), _applied("HALTED", m, command_id=m.command_id, status=str(changes["status"]))


def _cmd_rejected(s: WorldSnapshot, u: UnitState, m: CmdRejected, now: float, known: Container[str]) -> ReducerResult:
    route_match = u.active_route is not None and u.active_route.command_id == m.command_id
    if not (route_match or m.command_id in known):
        s2 = _with_unit(s, u, last_seq=m.seq)
        return s2, (), _applied("CMD_REJECTED_UNKNOWN_COMMAND", m, command_id=m.command_id, reason=m.reason)
    s2 = _with_unit(s, u, last_seq=m.seq, **_clear_route_if(u, m.command_id))
    trigger = Trigger("CMD_REJECTED", now, unit_id=u.unit_id, command_id=m.command_id)
    return s2, (trigger,), _applied("CMD_REJECTED", m, command_id=m.command_id, reason=m.reason)


def _aux_done(s: WorldSnapshot, u: UnitState, m: AuxDone, now: float, _k: Any) -> ReducerResult:
    s2 = _with_unit(s, u, last_seq=m.seq)
    return s2, (), _applied("AUX_DONE", m, command_id=m.command_id)


_HANDLERS: Final = {
    Telemetry: _telemetry,
    StatusOffline: _status_offline,
    FaultObstacle: _fault_obstacle,
    PositionLost: _position_lost,
    NodeReached: _node_reached,
    RouteComplete: _route_complete,
    Recovered: _recovered,
    Halted: _halted,
    CmdRejected: _cmd_rejected,
    AuxDone: _aux_done,
}


# --- sector alerts -----------------------------------------------------------


def _next_incident_id(snapshot: WorldSnapshot, run_id: str, seq: int | None) -> str:
    if seq is not None:
        return f"INC-{run_id}-{seq}"
    n = 1
    while f"INC-{run_id}-{n}" in snapshot.incidents:
        n += 1
    return f"INC-{run_id}-{n}"


def _reduce_alert(
    s: WorldSnapshot, m: SectorAlert, now: float, run_id: str, seq: int | None
) -> ReducerResult:
    if m.sector not in SECTOR_NODES:
        return _discard(s, "UNKNOWN_SECTOR", m)
    if any(i.sector == m.sector and is_open(i) for i in s.incidents.values()):
        # 1.8: duplicate alert, nothing changes.
        return s, (), _applied("DUPLICATE_ALERT", m, received_at=now)
    incident_id = _next_incident_id(s, run_id, seq)
    if incident_id in s.incidents:
        return _discard(s, "DUPLICATE_INCIDENT_ID", m, incident_id=incident_id)
    incident = Incident(
        incident_id=incident_id,
        sector=m.sector,
        trigger=m.trigger,
        created_at=now,
        status=IncidentStatus.OPEN,
    )
    s2 = s.model_copy(update={"incidents": {**s.incidents, incident_id: incident}})
    trigger = Trigger("NEW_INCIDENT", now, incident_id=incident_id, node=m.sector)
    return s2, (trigger,), _applied("INCIDENT_CREATED", m, incident_id=incident_id, received_at=now)
