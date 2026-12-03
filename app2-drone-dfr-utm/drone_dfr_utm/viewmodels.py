"""App 2 (Drone_DFR_UTM) view model (design "View models and app UI registration", Requirements
13.5, 19.1-19.9, 35 (App 2 rows)).

`app_viewmodel(snapshot, now)` is a pure function of the snapshot and the Core Clock value, like
the App 1 view model, so the browser renders values it is given and computes nothing
safety-relevant. The Core_Engine passes it to `build_view` under the `app` key. It returns:

- `disclaimer`: the fixed demo-testbed banner text (19.8).
- `units`: per Unit, the alias, Unit_Status, Stale flag, battery, the Bingo-Fuel gauge flag
  (`is_bingo`, 19.3), the Flight_Level badge (`flight_level_badge`, 19.1), and its Flight_Plan.
- `flight_plans`: each Unit's Flight_Plan (Nodes, Edges, level, command id), or none (16.10).
- `tfrs`: each active TFR with its full reason text, declared time, and a polygon over its Edge
  in grid coordinates (19.2, 17.2).
- `stopwatches`: one response-time stopwatch per Incident, from the Incident's creation to first
  Overwatch_Established, to cancellation, or to the Core Clock `now` while still running
  (19.4-19.6, 19.9). Terminal Incidents keep their frozen value.
- `overwatch`: one row per Open_Incident with the assigned Unit alias (or `none`), its
  flight-level badge (omitted when no Unit is assigned), and the accumulated overwatch time
  against the Overwatch_Duration, both in `MM:SS` (19.7).

Overwatch_Duration is not stored in the snapshot, so the plugin builds the view model with
`make_app_viewmodel(settings.OVERWATCH_DURATION_S)`. `app_viewmodel` keeps the `(snapshot, now)`
signature and uses the default duration (120 s) when called directly.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Final

from core_engine.grid import COLUMNS, EDGES, ROWS, edge_endpoints
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    UnitState,
    WorldSnapshot,
)
from core_engine.world_state.predicates import is_open
from ui_components.formatting import flight_level_badge, is_bingo, mmss

from drone_dfr_utm.overwatch import overwatch_established
from drone_dfr_utm.state import (
    FlightPlan,
    OverwatchStation,
    Tfr,
    flight_plans_of,
    overwatch_of,
    tfrs_of,
)

__all__ = [
    "DEFAULT_OVERWATCH_DURATION_S",
    "DISCLAIMER_TEXT",
    "NO_UNIT_LABEL",
    "UNIT_ALIASES",
    "app_viewmodel",
    "make_app_viewmodel",
]

#: Display names for the two Units (D11). The plugin reports the same mapping to the core.
UNIT_ALIASES: Final[Mapping[str, str]] = {"unit1": "DFR-Scout-01", "unit2": "DFR-Relief-02"}

#: Overwatch_Duration used when the caller does not pass one (default 120 s, glossary).
DEFAULT_OVERWATCH_DURATION_S: Final[float] = 120.0

#: Fixed banner on every view in both Run_Modes (19.8). The en dash is the spec's wording.
DISCLAIMER_TEXT: Final[str] = (
    "Demo testbed – not certified avionics; "  # noqa: RUF001
    "no real airspace authorization or CAD/UTM connection"
)

#: Label shown where no Unit is assigned to a station (19.7).
NO_UNIT_LABEL: Final[str] = "none"

#: Half-thickness, in Grid units, of a TFR polygon drawn over its Edge (19.2).
TFR_HALF_WIDTH: Final[float] = 0.2

_UNITS: Final[tuple[str, ...]] = ("unit1", "unit2")

AppViewModelFn = Callable[[WorldSnapshot, float], Mapping[str, Any]]


def _alias(unit_id: str | None) -> str:
    if unit_id is None:
        return NO_UNIT_LABEL
    return UNIT_ALIASES.get(unit_id, unit_id)


def _grid_xy(node: str) -> tuple[int, int]:
    """Grid coordinates of a Node: column index (East) and row index (North)."""
    return COLUMNS.index(node[0]), ROWS.index(node[1])


def tfr_polygon(edge: str) -> list[dict[str, float]]:
    """A rectangle around the straight segment of `edge`, in Grid coordinates (19.2).

    The rectangle is `TFR_HALF_WIDTH` either side of the segment, so an Edge is drawn as a
    closed polygon. `x` is the column index and `y` the row index (North increases), so the
    browser flips `y` when it draws.
    """
    a, b = edge_endpoints(edge)  # type: ignore[arg-type]
    (ax, ay), (bx, by) = _grid_xy(a), _grid_xy(b)
    h = TFR_HALF_WIDTH
    if ay == by:  # horizontal Edge
        x0, x1 = sorted((ax, bx))
        corners = [(x0, ay - h), (x1, ay - h), (x1, ay + h), (x0, ay + h)]
    else:  # vertical Edge
        y0, y1 = sorted((ay, by))
        corners = [(ax - h, y0), (ax + h, y0), (ax + h, y1), (ax - h, y1)]
    return [{"x": float(x), "y": float(y)} for x, y in corners]


def _flight_plan_view(plan: FlightPlan | None, unit_id: str) -> dict[str, Any] | None:
    if plan is None:
        return None
    return {
        "unit_id": unit_id,
        "alias": _alias(unit_id),
        "nodes": list(plan.nodes),
        "edges": sorted(plan.edges),
        "flight_level_ft": plan.flight_level_ft,
        "flight_level_badge": flight_level_badge(plan.flight_level_ft),
        "command_id": plan.command_id,
    }


def flight_plan_rows(snapshot: WorldSnapshot) -> dict[str, dict[str, Any] | None]:
    """Each Unit's Flight_Plan, or None when it has none (16.10-16.12)."""
    state = flight_plans_of(snapshot)
    return {u: _flight_plan_view(state.by_unit.get(u), u) for u in _UNITS}  # type: ignore[arg-type]


def unit_rows(snapshot: WorldSnapshot) -> dict[str, dict[str, Any]]:
    """Per Unit: badges and the Bingo-Fuel gauge (19.1, 19.3). The Flight_Level badge is `GND`
    for a null level and `FL{n}` otherwise, and the gauge is flagged `BINGO` only below 35%."""
    plans = flight_plan_rows(snapshot)
    out: dict[str, dict[str, Any]] = {}
    for unit_id in _UNITS:
        unit: UnitState | None = snapshot.units.get(unit_id)  # type: ignore[arg-type]
        if unit is None:
            continue
        out[unit_id] = {
            "unit_id": unit_id,
            "alias": _alias(unit_id),
            "status": unit.status.value,
            "stale": unit.stale,
            "halt_latched": unit.halt_latch,
            "battery_pct": unit.battery_pct,
            "bingo": is_bingo(unit.battery_pct),
            "flight_level_ft": unit.flight_level_ft,
            "flight_level_badge": flight_level_badge(unit.flight_level_ft),
            "flight_plan": plans[unit_id],
        }
    return out


def tfr_rows(snapshot: WorldSnapshot) -> list[dict[str, Any]]:
    """Each active TFR with its full reason text and polygon (19.2), sorted by Edge_ID."""
    tfrs: Mapping[str, Tfr] = tfrs_of(snapshot).active
    return [
        {
            "edge_id": edge,
            "reason": tfrs[edge].reason,
            "declared_at": tfrs[edge].declared_at,
            "polygon": tfr_polygon(edge),
        }
        for edge in sorted(tfrs)
        if edge in EDGES
    ]


def _elapsed_s(
    incident: Incident, station: OverwatchStation | None, now: float
) -> tuple[float, bool]:
    """The response stopwatch value in seconds and whether it is still running (19.4-19.6, 19.9).

    Order of precedence:
    1. A station that was ever Overwatch_Established freezes at `first_established_at` (19.5).
    2. A cancelled Incident that never had overwatch freezes at the cancellation time (19.9).
    3. A completed Incident freezes at its completion time, so it keeps its value after
       COMPLETE (19.5).
    4. Otherwise the stopwatch runs on the Core Clock (19.4, 19.6).
    """
    created = incident.created_at
    if station is not None and station.first_established_at is not None:
        return max(0.0, station.first_established_at - created), False
    if incident.cancellation is not None:
        return max(0.0, incident.cancellation.at - created), False
    if incident.status is IncidentStatus.COMPLETE and station is not None:
        completed = station.completed_at if station.completed_at is not None else now
        return max(0.0, completed - created), False
    return max(0.0, now - created), True


def stopwatch_rows(snapshot: WorldSnapshot, now: float) -> list[dict[str, Any]]:
    """One stopwatch per Incident, oldest first, including terminal Incidents (19.4-19.9)."""
    stations = overwatch_of(snapshot).stations
    rows: list[dict[str, Any]] = []
    incidents = sorted(snapshot.incidents.values(), key=lambda i: (i.created_at, i.incident_id))
    for incident in incidents:
        station = stations.get(incident.incident_id)
        elapsed, running = _elapsed_s(incident, station, now)
        rows.append(
            {
                "incident_id": incident.incident_id,
                "status": incident.status.value,
                "classification": station.incident_class.value if station is not None else None,
                "elapsed_s": int(elapsed),
                "elapsed": mmss(elapsed),
                "running": running,
            }
        )
    return rows


def overwatch_rows(snapshot: WorldSnapshot, now: float, duration_s: float) -> list[dict[str, Any]]:
    """One row per Open_Incident with its station assignment and accumulated overwatch time
    against the Overwatch_Duration, both as `MM:SS` (19.7, Property 35)."""
    stations = overwatch_of(snapshot).stations
    rows: list[dict[str, Any]] = []
    open_incidents = sorted(
        (i for i in snapshot.incidents.values() if is_open(i)),
        key=lambda i: (i.created_at, i.incident_id),
    )
    for incident in open_incidents:
        station = stations.get(incident.incident_id)
        assigned = station.assigned_unit if station is not None else None
        unit = snapshot.units.get(assigned) if assigned is not None else None  # type: ignore[arg-type]
        accumulated = station.accumulated_s if station is not None else 0.0
        row: dict[str, Any] = {
            "incident_id": incident.incident_id,
            "status": incident.status.value,
            "assigned_unit": assigned,
            "assigned_alias": _alias(assigned),
            "established": overwatch_established(unit, incident.sector),
            "accumulated_s": accumulated,
            "accumulated": mmss(accumulated),
            "duration_s": duration_s,
            "duration": mmss(duration_s),
        }
        if unit is not None:
            row["flight_level_badge"] = flight_level_badge(unit.flight_level_ft)
        rows.append(row)
    return rows


def app_viewmodel(
    snapshot: WorldSnapshot,
    now: float,
    *,
    overwatch_duration_s: float = DEFAULT_OVERWATCH_DURATION_S,
) -> Mapping[str, Any]:
    """The App 2 view model for `build_view` (the core's `AppViewModel`).

    `overwatch_duration_s` is the configured Overwatch_Duration. Use `make_app_viewmodel` to bind
    it once, so the Dashboard gets the right target without a global.
    """
    if not overwatch_duration_s > 0:
        raise ValueError(f"overwatch_duration_s must be positive, got {overwatch_duration_s!r}")
    return {
        "disclaimer": DISCLAIMER_TEXT,
        "units": unit_rows(snapshot),
        "flight_plans": flight_plan_rows(snapshot),
        "tfrs": tfr_rows(snapshot),
        "stopwatches": stopwatch_rows(snapshot, now),
        "overwatch": overwatch_rows(snapshot, now, overwatch_duration_s),
    }


def make_app_viewmodel(overwatch_duration_s: float) -> AppViewModelFn:
    """An `AppViewModel` callable bound to the configured Overwatch_Duration."""
    if not overwatch_duration_s > 0:
        raise ValueError(f"overwatch_duration_s must be positive, got {overwatch_duration_s!r}")
    duration = float(overwatch_duration_s)

    def viewmodel(snapshot: WorldSnapshot, now: float) -> Mapping[str, Any]:
        return app_viewmodel(snapshot, now, overwatch_duration_s=duration)

    return viewmodel
