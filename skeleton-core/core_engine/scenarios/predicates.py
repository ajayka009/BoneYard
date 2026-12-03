"""Pure snapshot predicates for Scenario_Step `wait_for` (design "Demo_Scenario_Runner").

`Reset()` clears the whole Incident map, so after a run's reset the earliest-created Incident in
a snapshot is the Scenario_Incident (glossary, design Open Item 9). Every helper here is a plain
function of a `WorldSnapshot`; app preset modules add predicates over their own extension state.
"""

from __future__ import annotations

from collections.abc import Iterable

from core_engine.world_state.models import Incident, IncidentStatus, WorldSnapshot

__all__ = ["incident_is", "scenario_incident", "unit_last_node_in", "unit_on_edge"]


def scenario_incident(s: WorldSnapshot) -> Incident | None:
    """The earliest-created Incident (ties broken by id), or None."""
    return min(
        s.incidents.values(), key=lambda i: (i.created_at, i.incident_id), default=None
    )


def incident_is(s: WorldSnapshot, *statuses: IncidentStatus | str) -> bool:
    """The Scenario_Incident exists and has one of `statuses`."""
    i = scenario_incident(s)
    return i is not None and i.status in {IncidentStatus(x) for x in statuses}


def unit_last_node_in(s: WorldSnapshot, unit_id: str, nodes: Iterable[str]) -> bool:
    """`unit_id`'s last Node reached is in `nodes`; False for an unknown Unit."""
    u = s.units.get(unit_id)  # type: ignore[call-overload]
    return u is not None and u.node in set(nodes)


def unit_on_edge(s: WorldSnapshot, unit_id: str, edge_id: str) -> bool:
    """`unit_id` is currently on `edge_id` (traversing or halted on it)."""
    u = s.units.get(unit_id)  # type: ignore[call-overload]
    return u is not None and u.edge == edge_id
