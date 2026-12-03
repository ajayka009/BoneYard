"""Copy-on-write World_State_Graph transaction draft (design "WorldStateGraph").

A `WorldDraft` starts from a committed `WorldSnapshot` and records changes as new immutable
values: Unit states, Locked_Edges, Incidents, and extension state are replaced, never mutated in
place. The World_State_Graph actor builds one draft per mutation, lets the core reducer and the
extension hooks change it, and commits it once (one snapshot version per mutation, 1.2).
Extension hooks receive the draft only inside a transaction.

Savepoints let the actor roll back a single failing extension hook without losing the core
change of the same mutation (for example the `FAULT_OBSTACLE` lock of 1.6).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from core_engine.grid import EdgeId, UnitId
from core_engine.world_state.models import (
    TERMINAL,
    Incident,
    LockReason,
    UnitState,
    WorldSnapshot,
)
from core_engine.world_state.reducer import ReducerLog, Trigger

__all__ = ["Savepoint", "WorldDraft"]

Savepoint = tuple[
    Mapping[UnitId, UnitState],
    Mapping[EdgeId, LockReason],
    Mapping[str, Incident],
    Mapping[str, BaseModel],
    int,
    int,
]


class WorldDraft:
    """Mutable view of one World_State_Graph transaction.

    `base` is the committed snapshot the transaction started from; `now` is the Clock time of
    the mutation. Reads see every change made so far in the transaction.
    """

    def __init__(
        self,
        base: WorldSnapshot,
        now: float,
        ext_models: Mapping[str, type[BaseModel]] | None = None,
    ) -> None:
        self.base = base
        self.now = now
        self._ext_models = dict(ext_models or {})
        self._units: Mapping[UnitId, UnitState] = base.units
        self._locked: Mapping[EdgeId, LockReason] = base.locked_edges
        self._incidents: Mapping[str, Incident] = base.incidents
        self._ext: Mapping[str, BaseModel] = base.ext
        self.triggers: list[Trigger] = []
        self.logs: list[ReducerLog] = []

    # --- reads ---------------------------------------------------------------

    @property
    def units(self) -> Mapping[UnitId, UnitState]:
        return self._units

    @property
    def locked_edges(self) -> Mapping[EdgeId, LockReason]:
        return self._locked

    @property
    def incidents(self) -> Mapping[str, Incident]:
        return self._incidents

    def unit(self, unit_id: UnitId) -> UnitState:
        return self._units[unit_id]

    def ext(self, key: str) -> BaseModel:
        return self._ext[key]

    @property
    def changed(self) -> bool:
        return (
            self._units is not self.base.units
            or self._locked is not self.base.locked_edges
            or self._incidents is not self.base.incidents
            or self._ext is not self.base.ext
        )

    def snapshot(self) -> WorldSnapshot:
        """The draft as a snapshot, with the base version (the actor sets the new version)."""
        if not self.changed:
            return self.base
        return self.base.model_copy(
            update={
                "units": self._units,
                "locked_edges": self._locked,
                "incidents": self._incidents,
                "ext": self._ext,
            }
        )

    # --- writes --------------------------------------------------------------

    def load(self, snapshot: WorldSnapshot) -> None:
        """Replace the core fields with those of `snapshot` (the reducer's output).

        Extension state is kept from the draft; the reducer never touches it.
        """
        if snapshot.units is not self._units:
            self._units = snapshot.units
        if snapshot.locked_edges is not self._locked:
            self._locked = snapshot.locked_edges
        if snapshot.incidents is not self._incidents:
            self._incidents = snapshot.incidents

    def update_unit(self, unit_id: UnitId, **changes: Any) -> UnitState:
        if "halt_latch" in changes:
            # 1.14 / 25.17: only SetHaltLatch, ReleaseHaltLatch, and Reset touch a Halt_Latch.
            raise ValueError("halt_latch cannot be changed through a draft")
        new = self._units[unit_id].model_copy(update=changes)
        self._units = {**self._units, unit_id: new}
        return new

    def _write_halt_latch(self, unit_id: UnitId, latched: bool) -> UnitState:
        """Set or clear a Unit's Halt_Latch. Only the World_State_Graph actor calls this, for
        the `SetHaltLatch` and `ReleaseHaltLatch` mutations (1.14, 25.9, 25.17); the reducer,
        extension hooks, and event handlers go through `update_unit`, which refuses it."""
        new = self._units[unit_id].model_copy(update={"halt_latch": latched})
        self._units = {**self._units, unit_id: new}
        return new

    def lock_edge(self, edge_id: EdgeId, reason: LockReason) -> bool:
        """Lock `edge_id` with `reason` unless already locked (first reason wins, 1.6, 3.8).

        Returns True when the Edge was newly locked.
        """
        if edge_id in self._locked:
            return False
        self._locked = {**self._locked, edge_id: reason}
        return True

    def unlock_edge(self, edge_id: EdgeId) -> LockReason | None:
        """Remove `edge_id` from the Locked_Edges and return the reason it held, or None if it
        was not locked. Only the Operator `ClearObstacle` mutation calls this (3.9, 10.1)."""
        reason = self._locked.get(edge_id)
        if reason is None:
            return None
        self._locked = {e: r for e, r in self._locked.items() if e != edge_id}
        return reason

    def update_incident(self, incident_id: str, **changes: Any) -> Incident:
        current = self._incidents[incident_id]
        if current.status in TERMINAL:
            # 1.13: a COMPLETE or CANCELLED Incident never changes.
            raise ValueError(f"incident {incident_id} is {current.status} and cannot change")
        new = current.model_copy(update=changes)
        self._incidents = {**self._incidents, incident_id: new}
        return new

    def set_ext(self, key: str, state: BaseModel) -> None:
        if key not in self._ext:
            raise KeyError(f"unknown world-state extension key {key!r}")
        model = self._ext_models.get(key)
        if model is not None and not isinstance(state, model):
            raise TypeError(f"extension {key!r} state must be {model.__name__}")
        self._ext = {**self._ext, key: state}

    def emit(self, trigger: Trigger) -> None:
        self.triggers.append(trigger)

    def log(self, event: str, **fields: Any) -> None:
        self.logs.append(ReducerLog(event, fields))

    # --- savepoints ----------------------------------------------------------

    def savepoint(self) -> Savepoint:
        return (
            self._units,
            self._locked,
            self._incidents,
            self._ext,
            len(self.triggers),
            len(self.logs),
        )

    def rollback(self, sp: Savepoint) -> None:
        units, locked, incidents, ext, n_triggers, n_logs = sp
        self._units, self._locked, self._incidents, self._ext = units, locked, incidents, ext
        del self.triggers[n_triggers:]
        del self.logs[n_logs:]
