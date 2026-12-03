"""Overwatch accumulation and completion (Requirements 18.7, 18.8, 19.5; design "Overwatch
accumulation and completion", task 21.4).

A 250 ms app ticker (`overwatch_ticker()`) submits `AppTick(OVERWATCH_KEY, now)`. The core calls
`OverwatchAccumulation.on_tick` inside a World_State_Graph transaction, so each tick reads the
committed Unit states and writes its result in one update.

Accumulation (18.7): the station is Overwatch_Established when its assigned Unit is `IDLE`, is
Airborne at FL150 or FL300, and is stopped over the Sector Node (`overwatch_established`). Each
tick adds `now - last_tick_at` to `accumulated_s` when the station is established at that tick,
then sets `last_tick_at = now` whether or not it added time. A tick that finds the station not
established therefore adds nothing, so the time spent paused never leaks into the total when the
station resumes. Accumulation is never reset by handoffs, lapses, or rollbacks. The total is
measured at tick resolution, so it can be off by up to one tick period (0.25 s) per change of
state. The Stale flag does not stop accumulation: a Unit that has gone silent keeps counting until
`STATUS_OFFLINE` or another status change arrives, as the design specifies.

Pausing and failure: a Unit that becomes `FAULTED`, `OFFLINE`, or `AWAITING_RESTORE`, or that
leaves the Sector, is not Overwatch_Established, so accumulation pauses while the station keeps
its assignment (18.11). A handoff to a relief Unit (18.5) resumes accumulation on the next tick
the relief is established.

Stopwatch (19.5): the first tick that finds the station established sets `first_established_at`.
That value freezes the response stopwatch and is never reset.

Completion (18.8): when `accumulated_s` reaches the configured Overwatch_Duration, whatever the
Incident status (including `NEEDS_OPERATOR` and `AGENT_TIMEOUT`), the same transaction sets the
Incident to `COMPLETE` through `WorldDraft.update_incident`, which refuses a terminal Incident
(1.13), clears the assignment, stops accumulation, and records `completed_at`. It logs
`OVERWATCH_COMPLETE` and emits a `SECTOR_COMPLETE` trigger for the Incident's Sector.

Wayside COMPLETE: the core sends the gated `__sector_complete__` for that trigger (6.7, 18.8). The
trigger is part of the same commit, so it is published only if the completion commits. The app
never publishes the command itself (steering Rule 1).
"""

from __future__ import annotations

from typing import Final, cast

from core_engine.plugin import Ticker
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.reducer import sector_complete_trigger
from core_engine.world_state.models import (
    TERMINAL,
    IncidentStatus,
    UnitState,
    UnitStatus,
)

from drone_dfr_utm.state import (
    OVERWATCH_KEY,
    OverwatchExtension,
    OverwatchState,
    OverwatchStation,
)

__all__ = [
    "OVERWATCH_LEVELS_FT",
    "OVERWATCH_TICK_S",
    "OverwatchAccumulation",
    "overwatch_established",
    "overwatch_ticker",
]

#: Period of the overwatch ticker (design "Firmware tasks" table: 250 ms overwatch accumulation).
OVERWATCH_TICK_S: Final[float] = 0.25

#: Flight_Levels at which a station counts as established (16, D11, 18.7).
OVERWATCH_LEVELS_FT: Final[frozenset[int]] = frozenset({150, 300})


def overwatch_established(unit: UnitState | None, sector: str) -> bool:
    """Overwatch_Established (glossary, 18.7): the assigned Unit is `IDLE`, Airborne at FL150 or
    FL300, and stopped at the Sector Node (not on an Edge)."""
    if unit is None:
        return False
    return (
        unit.status is UnitStatus.IDLE
        and unit.flight_level_ft in OVERWATCH_LEVELS_FT
        and unit.node == sector
        and unit.edge is None
    )


def overwatch_ticker() -> Ticker:
    """The app ticker that drives accumulation. Its key is the extension key, so the core routes
    each `AppTick` to `OverwatchAccumulation`."""
    return Ticker(key=OVERWATCH_KEY, period_s=OVERWATCH_TICK_S)


class OverwatchAccumulation(OverwatchExtension):
    """The overwatch extension with its ticker hook: accumulation, the stopwatch start, and
    completion at the configured Overwatch_Duration.

    It subclasses `OverwatchExtension` so it keeps the state model, the key, and the cancel and
    rollback hooks from task 21.1.
    """

    def __init__(self, duration_s: float) -> None:
        if not duration_s > 0:
            raise ValueError(f"Overwatch_Duration must be positive, got {duration_s!r}")
        self.duration_s = float(duration_s)

    def on_tick(self, draft: WorldDraft, now: float) -> None:
        state = cast(OverwatchState, draft.ext(self.key))
        stations: dict[str, OverwatchStation] = dict(state.stations)
        changed = False
        for incident_id, station in state.stations.items():
            updated = self._advance(draft, station, now)
            if updated is not station:
                stations[incident_id] = updated
                changed = True
        if changed:
            draft.set_ext(self.key, state.model_copy(update={"stations": stations}))

    def _advance(
        self, draft: WorldDraft, station: OverwatchStation, now: float
    ) -> OverwatchStation:
        """Advance one station by one tick. Returns the same object when nothing changes."""
        if not station.accumulating:
            return station  # cancelled or completed: no accumulation (24.5, 18.8)
        incident = draft.incidents.get(station.incident_id)
        if incident is None or incident.status in TERMINAL:
            return station

        unit = draft.units.get(station.assigned_unit) if station.assigned_unit else None
        established = overwatch_established(unit, incident.sector)

        accumulated = station.accumulated_s
        if established and station.last_tick_at is not None:
            accumulated += max(0.0, now - station.last_tick_at)
        first = station.first_established_at
        if first is None and established:
            first = now  # 19.5: the stopwatch freezes at the first established tick

        updated = station.model_copy(
            update={
                "accumulated_s": accumulated,
                "first_established_at": first,
                "last_tick_at": now,
            }
        )
        if accumulated >= self.duration_s:
            return self._complete(draft, updated, incident.status, now)
        return updated

    def _complete(
        self,
        draft: WorldDraft,
        station: OverwatchStation,
        previous: IncidentStatus,
        now: float,
    ) -> OverwatchStation:
        """18.8: one update sets COMPLETE, clears the assignment, and stops accumulation."""
        incident = draft.update_incident(station.incident_id, status=IncidentStatus.COMPLETE)
        draft.emit(sector_complete_trigger(station.incident_id, incident.sector, now))
        draft.log(
            "OVERWATCH_COMPLETE",
            incident_id=station.incident_id,
            sector=incident.sector,
            previous_status=str(previous),
            accumulated_s=station.accumulated_s,
            at=now,
        )
        return station.model_copy(
            update={"assigned_unit": None, "accumulating": False, "completed_at": now}
        )

