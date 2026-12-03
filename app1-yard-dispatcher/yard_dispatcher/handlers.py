"""App 1 event handlers (design "AppPlugin registration interface", Requirement 14.1).

Handlers run on the World_State_Graph draft in the same transaction as the event that raised
them. `create_manifest_handler` reacts to the `NEW_INCIDENT` trigger that a Sector D2 alert
raises, so the Incident and its Manifest commit together.
"""

from __future__ import annotations

from typing import cast

from core_engine.plugin import EventHandler
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.reducer import Trigger

from yard_dispatcher.state import MANIFESTS_KEY, ManifestsState, with_new_manifest

__all__ = ["create_manifest_handler"]


def create_manifest_handler() -> EventHandler:
    """Create one STANDARD (SHORT) or HEAVY (LONG) Manifest for each new Incident (14.1)."""

    def handle(draft: WorldDraft, event: object) -> None:
        trigger = cast(Trigger, event)
        if trigger.incident_id is None:
            return
        incident = draft.incidents[trigger.incident_id]
        state = cast(ManifestsState, draft.ext(MANIFESTS_KEY))
        draft.set_ext(
            MANIFESTS_KEY, with_new_manifest(state, incident.incident_id, incident.trigger)
        )

    return EventHandler(
        name="app1.create_manifest",
        handle=handle,
        event_types=frozenset({"NEW_INCIDENT"}),
    )
