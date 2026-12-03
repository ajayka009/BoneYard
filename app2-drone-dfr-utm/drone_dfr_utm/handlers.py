"""App 2 event handlers (design "AppPlugin registration interface", Requirement 16.1).

Handlers run on the World_State_Graph draft in the same transaction as the event that raised
them. `create_station_handler` reacts to the `NEW_INCIDENT` trigger of a Sector D2 alert, so the
Incident and its Overwatch_Station commit together (16.1).
"""

from __future__ import annotations

from typing import cast

from core_engine.plugin import EventHandler
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.reducer import Trigger

from drone_dfr_utm.state import (
    OVERWATCH_KEY,
    IncidentClass,
    OverwatchState,
    OverwatchStation,
    with_station,
)

__all__ = ["classify_incident", "create_station_handler"]


def classify_incident(trigger: str) -> IncidentClass:
    """16.1: a SHORT alert is a 911 CAD emergency, a LONG alert an infrastructure thermal
    anomaly."""
    return IncidentClass.CAD_911 if trigger == "SHORT" else IncidentClass.THERMAL_ANOMALY


def create_station_handler() -> EventHandler:
    """Create the Overwatch_Station, with no assigned Unit, for each new Incident (16.1)."""

    def handle(draft: WorldDraft, event: object) -> None:
        trigger = cast(Trigger, event)
        if trigger.incident_id is None:
            return
        incident = draft.incidents[trigger.incident_id]
        state = cast(OverwatchState, draft.ext(OVERWATCH_KEY))
        if incident.incident_id in state.stations:
            return  # an Incident keeps its single station
        station = OverwatchStation(
            incident_id=incident.incident_id,
            incident_class=classify_incident(incident.trigger),
        )
        draft.set_ext(OVERWATCH_KEY, with_station(state, station))

    return EventHandler(
        name="app2.create_station",
        handle=handle,
        event_types=frozenset({"NEW_INCIDENT"}),
    )
