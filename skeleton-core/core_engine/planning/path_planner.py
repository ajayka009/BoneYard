"""Occupancy-aware Path_Planner (Requirements 3.2-3.4, 3.6, 3.10; D17 (a)).

`exclusions` builds the Nodes and Edges a Route must avoid: every Locked_Edge, plus every Node
other than the start Node and every Edge that rule 5.3 treats as Occupied by another Unit in
Vertical_Conflict with the commanded Flight_Level. It uses the same `occupied` and
`vertical_conflict` predicates as the Policy_Gate, so planner and gate cannot drift apart.

`plan` returns the Route with the fewest Edges from start to destination in the Grid with the
exclusions removed. Ties are broken by the lexicographically first Node sequence (3.3): a BFS
from the destination gives each Node's distance, and a greedy walk from the start picks the
lexicographically smallest neighbour one step closer at each Node. Node names have fixed width,
so this yields the lexicographically first shortest Route. `None` means unreachable (the caller
returns `NO_ROUTE`, 3.4).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import AbstractSet

from core_engine.grid import ADJ, EdgeId, NodeName, UnitId, edge_id, is_edge, is_node
from core_engine.world_state.models import WorldSnapshot
from core_engine.world_state.predicates import occupied, vertical_conflict

__all__ = ["Exclusions", "Route", "exclusions", "plan"]

Route = tuple[NodeName, ...]


@dataclass(frozen=True)
class Exclusions:
    """Nodes and Edges excluded from a Route (3.2). The start Node is never in `nodes`."""

    nodes: frozenset[NodeName] = field(default_factory=frozenset)
    edges: frozenset[EdgeId] = field(default_factory=frozenset)


def exclusions(
    snapshot: WorldSnapshot,
    unit_id: UnitId,
    flight_level: int | None,
    band: int,
) -> Exclusions:
    """Exclusions for commanding `unit_id` at `flight_level` with the Vertical_Conflict_Band.

    Every other Unit, whatever its Unit_Status or Stale flag, occupies its last known Node or
    Edge (5.3). It is excluded only when it is in Vertical_Conflict with the commanded level.
    """
    start = snapshot.units[unit_id].node
    nodes: set[NodeName] = set()
    edges: set[EdgeId] = set(snapshot.locked_edges)
    for other in snapshot.units.values():
        if other.unit_id == unit_id:
            continue
        if not vertical_conflict(flight_level, other.flight_level_ft, band):
            continue
        for element in occupied(other):
            if is_edge(element):
                edges.add(element)  # type: ignore[arg-type]
            elif element != start:
                nodes.add(element)  # type: ignore[arg-type]
    return Exclusions(nodes=frozenset(nodes), edges=frozenset(edges))


def plan(
    start: NodeName,
    dest: NodeName,
    excluded_nodes: AbstractSet[str] = frozenset(),
    excluded_edges: AbstractSet[str] = frozenset(),
) -> Route | None:
    """The lexicographically first shortest Route from `start` to `dest` avoiding the exclusions.

    Returns a single-Node Route when `start == dest`, and `None` when `dest` is unreachable.
    The start Node is never treated as excluded (3.2). Raises `ValueError` for a non-Grid Node.
    """
    if not is_node(start) or not is_node(dest):
        raise ValueError(f"start {start!r} and destination {dest!r} must be Grid Nodes")

    blocked = set(excluded_nodes) - {start}

    def usable(a: NodeName, b: NodeName) -> bool:
        return b not in blocked and edge_id(a, b) not in excluded_edges

    if dest in blocked:
        return None

    # BFS from the destination over the reduced Grid.
    dist: dict[NodeName, int] = {dest: 0}
    queue: deque[NodeName] = deque([dest])
    while queue:
        n = queue.popleft()
        for m in ADJ[n]:
            if m not in dist and m not in blocked and edge_id(n, m) not in excluded_edges:
                dist[m] = dist[n] + 1
                queue.append(m)

    if start not in dist:
        return None

    # Greedy walk: lexicographically smallest neighbour one step closer to the destination.
    route = [start]
    n = start
    while n != dest:
        n = next(m for m in ADJ[n] if usable(n, m) and dist.get(m) == dist[n] - 1)
        route.append(n)
    return tuple(route)
