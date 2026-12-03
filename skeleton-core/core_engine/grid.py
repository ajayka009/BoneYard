"""The 4x4 testbed Grid (D1).

Nodes are A1-D4: the letter is the column (x = 0..3, increasing East) and the digit is the
row (y = 0..3, increasing North). Edges are undirected and join orthogonally adjacent Nodes,
24 in total. An Edge_ID is the two Node names in lexicographic order joined by an underscore.

The Node and Edge_ID value types are the ones of the MQTT contract (`contracts/messages.py`,
generated from `contracts/schemas/defs.v1.json`), so the Grid and the wire format cannot
disagree about which Nodes and Edges exist.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Final, Mapping, get_args

from contracts.messages import EdgeId, NodeName, UnitId

__all__ = [
    "ADJ",
    "BASE_NODES",
    "COLUMNS",
    "EDGES",
    "EdgeId",
    "HOME",
    "NODES",
    "NodeName",
    "ROWS",
    "SECTOR_NODES",
    "UnitId",
    "edge_endpoints",
    "edge_id",
    "is_adjacent",
    "is_edge",
    "is_node",
    "other_endpoint",
]

COLUMNS: Final = "ABCD"  # x = 0..3, increasing East
ROWS: Final = "1234"  # y = 0..3, increasing North

NODES: Final[tuple[NodeName, ...]] = tuple(
    f"{c}{r}" for c in COLUMNS for r in ROWS  # type: ignore[misc]
)


def edge_id(a: NodeName, b: NodeName) -> EdgeId:
    """Return the Edge_ID joining `a` and `b`: the names sorted, joined by `_` (D1).

    Raises `ValueError` when `a` and `b` are not orthogonally adjacent Grid Nodes.
    """
    if not _adjacent_coords(a, b):
        raise ValueError(f"{a!r} and {b!r} are not adjacent Grid Nodes")
    return "_".join(sorted((a, b)))  # type: ignore[return-value]


def _coords(n: str) -> tuple[int, int] | None:
    if len(n) != 2 or n[0] not in COLUMNS or n[1] not in ROWS:
        return None
    return COLUMNS.index(n[0]), ROWS.index(n[1])


def _adjacent_coords(a: str, b: str) -> bool:
    ca, cb = _coords(a), _coords(b)
    if ca is None or cb is None:
        return False
    return abs(ca[0] - cb[0]) + abs(ca[1] - cb[1]) == 1


def _build_adjacency() -> dict[NodeName, tuple[NodeName, ...]]:
    return {
        n: tuple(sorted(m for m in NODES if _adjacent_coords(n, m)))
        for n in NODES
    }


ADJ: Final[Mapping[NodeName, tuple[NodeName, ...]]] = MappingProxyType(_build_adjacency())
"""Neighbours of each Node, sorted lexicographically (used by the Path_Planner tie-break, 3.3)."""

EDGES: Final[frozenset[EdgeId]] = frozenset(
    edge_id(a, b) for a, ns in ADJ.items() for b in ns
)
"""The 24 Edge_IDs: 12 horizontal (A1_B1 ... C4_D4) and 12 vertical (A1_A2 ... D3_D4)."""

BASE_NODES: Final[frozenset[NodeName]] = frozenset({"A1", "A4"})
"""Depots (App 1) / Vertiports (App 2); final Nodes of a Return_To_Base_Route (D9)."""

HOME: Final[Mapping[UnitId, NodeName]] = MappingProxyType({"unit1": "A1", "unit2": "A4"})
"""Home_Node of each Unit (D1, 1.1)."""

SECTOR_NODES: Final[frozenset[NodeName]] = frozenset({"D2"})
"""Alert Sectors. D2 is the only one (D1)."""

_NODE_SET: Final[frozenset[str]] = frozenset(NODES)


def is_node(value: object) -> bool:
    """True when `value` names one of the 16 Grid Nodes."""
    return isinstance(value, str) and value in _NODE_SET


def is_edge(value: object) -> bool:
    """True when `value` is one of the 24 Edge_IDs."""
    return isinstance(value, str) and value in EDGES


def is_adjacent(a: object, b: object) -> bool:
    """True when `a` and `b` are Grid Nodes joined by an Edge."""
    return isinstance(a, str) and isinstance(b, str) and _adjacent_coords(a, b)


def edge_endpoints(e: EdgeId) -> tuple[NodeName, NodeName]:
    """Return the two Nodes of an Edge_ID, in lexicographic order."""
    if e not in EDGES:
        raise ValueError(f"{e!r} is not a Grid Edge_ID")
    a, b = e.split("_")
    return a, b  # type: ignore[return-value]


def other_endpoint(e: EdgeId, n: NodeName) -> NodeName:
    """Return the endpoint of `e` that is not `n` (the far Node of a halted Edge)."""
    a, b = edge_endpoints(e)
    if n == a:
        return b
    if n == b:
        return a
    raise ValueError(f"{n!r} is not an endpoint of {e!r}")


# The contract enums and the computed Grid must describe the same Nodes and Edges.
if frozenset(get_args(NodeName)) != _NODE_SET or frozenset(get_args(EdgeId)) != EDGES:
    raise ImportError("core_engine.grid disagrees with the contract Node/Edge enums")
