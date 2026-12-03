"""FakeFallbackPolicy: a deterministic stub Scripted_Fallback_Policy for core tests (task 7.6;
returned by the test plugin of task 9.3).

It is not an app policy. By default it answers only the first round of a cycle: for a
`NEW_INCIDENT`, `RETRY`, or `UNIT_AVAILABLE` trigger it dispatches the first Available_Unit (in
Unit ID order) to the Incident's Sector; for every other trigger, and on later rounds, it
proposes nothing, which ends the cycle. Pass `first_round` to script other behavior. The output
is a pure function of `(trigger, snapshot, results)`; `calls` only records what was asked.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from core_engine.agent.fallback import ToolCallSpec
from core_engine.world_state.models import WorldSnapshot
from core_engine.world_state.predicates import available
from core_engine.world_state.reducer import Trigger

__all__ = ["FakeFallbackPolicy", "default_first_round"]

FirstRound = Callable[[Trigger, WorldSnapshot], Sequence[ToolCallSpec]]


def default_first_round(trigger: Trigger, snapshot: WorldSnapshot) -> list[ToolCallSpec]:
    if trigger.kind not in ("NEW_INCIDENT", "RETRY", "UNIT_AVAILABLE") or trigger.incident_id is None:
        return []
    incident = snapshot.incidents.get(trigger.incident_id)
    if incident is None:
        return []
    for unit_id in sorted(snapshot.units):
        if available(snapshot.units[unit_id]):
            return [ToolCallSpec("dispatch_unit", {"unit_id": unit_id, "destination": incident.sector})]
    return []


class FakeFallbackPolicy:
    def __init__(self, first_round: FirstRound | None = None) -> None:
        self._first_round = first_round or default_first_round
        self.calls: list[tuple[Trigger, WorldSnapshot, tuple[Any, ...]]] = []

    def propose(
        self, trigger: Trigger, snapshot: WorldSnapshot, results: tuple[Any, ...]
    ) -> list[ToolCallSpec]:
        self.calls.append((trigger, snapshot, results))
        if results:
            return []
        return list(self._first_round(trigger, snapshot))
