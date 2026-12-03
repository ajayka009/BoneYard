"""Core Dashboard view models (design "View models and app UI registration").

`build_view(snapshot, ...)` turns a `WorldSnapshot` into the JSON view model that the
Dashboard renders. It is a pure function of the snapshot, the Core Clock value, and a few
display inputs, so property tests can check it directly (Property 35). The browser renders
the strings and flags it receives and computes no safety-relevant value.

Top-level keys of the view model:

- `nodes`: the 16 Grid Nodes with their grid coordinates.
- `edges`: the 24 Edges keyed by Edge_ID; Locked_Edges carry `locked`, `lock_reason`, and
  `color: "red"` (13.1).
- `units`: one entry per Unit with alias, Unit_Status, Stale flag, battery, position,
  `sim_killed` (SIM only, 34.4), `flight_level_ft` only when not null, `badges` (`HALT LATCHED`
  while latched, 25.15), its
  Recovery_Pending (10.10) and last `RECOVER` rejection (10.13).
- `incidents`: every Open_Incident with its status and, for `AGENT_TIMEOUT`, its
  Agent_Timeout_Cause (4.12, 13.1).
- `controls`: the Operator controls, computed server-side (10.11, 10.17, 24.10, 25.6, 25.15,
  25.16).
- `app`: the Active_App's own view model from `DashboardExtension.viewmodel`, if any.

Mappings are keyed (Edges by Edge_ID, Units by Unit ID, Incidents by id) so the hub's deltas
touch only the changed entries.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from enum import Enum
from typing import Any, Final

from pydantic import BaseModel

from core_engine.agent.triggers import HoldingUnitResolver
from core_engine.grid import BASE_NODES, COLUMNS, EDGES, NODES, ROWS, SECTOR_NODES, edge_endpoints
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    RecoveryCause,
    RecoveryPending,
    UnitState,
    UnitStatus,
    WorldSnapshot,
)
from core_engine.world_state.predicates import is_open

__all__ = [
    "HALT_LATCHED_BADGE",
    "RECOVERY_TIMEOUT_MARKER",
    "AppViewModel",
    "build_controls",
    "build_view",
    "concerned_incident_of_unit",
    "edge_views",
    "incident_views",
    "node_views",
    "to_jsonable",
    "unit_views",
]

HALT_LATCHED_BADGE: Final = "HALT LATCHED"
RECOVERY_TIMEOUT_MARKER: Final = "RECOVERY_TIMEOUT"

AppViewModel = Callable[[WorldSnapshot, float], Mapping[str, Any]]


def to_jsonable(value: Any) -> Any:
    """Convert a value to plain JSON types; sets become sorted lists (deterministic)."""
    if isinstance(value, BaseModel):
        return to_jsonable(value.model_dump(mode="python"))
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((to_jsonable(v) for v in value), key=str)
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


# --- map pane ------------------------------------------------------------------


def node_views() -> list[dict[str, Any]]:
    return [
        {
            "id": n,
            "x": COLUMNS.index(n[0]),
            "y": ROWS.index(n[1]),
            "base": n in BASE_NODES,
            "sector": n in SECTOR_NODES,
        }
        for n in NODES
    ]


def edge_views(snapshot: WorldSnapshot, placed_obstacles: frozenset[str] = frozenset()) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for e in sorted(EDGES):
        a, b = edge_endpoints(e)
        reason = snapshot.locked_edges.get(e)
        view: dict[str, Any] = {"a": a, "b": b, "locked": reason is not None}
        if reason is not None:
            view["lock_reason"] = reason.value
            view["color"] = "red"
        if e in placed_obstacles:
            view["obstacle"] = True
        out[e] = view
    return out


def _recovery_view(
    rp: RecoveryPending, aliases: Mapping[str, str]
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "far_node": rp.far_node,
        "causes": sorted(c.value for c in rp.causes),
        "since": rp.since,
        "timed_out": rp.timed_out,
        "halt_latched": RecoveryCause.HALT_LATCHED in rp.causes,
    }
    if rp.blocking_unit is not None:
        view["blocking_unit"] = rp.blocking_unit
        view["blocking_alias"] = aliases.get(rp.blocking_unit, rp.blocking_unit)
    if rp.blocking_status is not None:
        view["blocking_status"] = rp.blocking_status.value
    if rp.timed_out:
        view["marker"] = RECOVERY_TIMEOUT_MARKER
    return view


def _unit_view(u: UnitState, aliases: Mapping[str, str], sim_killed: bool = False) -> dict[str, Any]:
    view: dict[str, Any] = {
        "unit_id": u.unit_id,
        "alias": aliases.get(u.unit_id, u.unit_id),
        "status": u.status.value,
        "stale": u.stale,
        "battery_pct": u.battery_pct,
        "node": u.node,
        "edge": u.edge,
        "halt_latched": u.halt_latch,
        "badges": [HALT_LATCHED_BADGE] if u.halt_latch else [],
        # True while the simulator has killed this Unit, so the Judge bar offers Reconnect
        # (Requirement 34.4). Always False outside SIM.
        "sim_killed": sim_killed,
    }
    if u.flight_level_ft is not None:
        view["flight_level_ft"] = u.flight_level_ft
    if u.recovery_pending is not None:
        view["recovery_pending"] = _recovery_view(u.recovery_pending, aliases)
    if u.last_recover_rejection is not None:
        view["last_recover_rejection"] = u.last_recover_rejection
    return view


def unit_views(
    snapshot: WorldSnapshot,
    aliases: Mapping[str, str],
    killed_units: frozenset[str] = frozenset(),
) -> dict[str, dict[str, Any]]:
    return {
        uid: _unit_view(u, aliases, sim_killed=uid in killed_units)
        for uid, u in sorted(snapshot.units.items())
    }


def _open_incidents(snapshot: WorldSnapshot) -> list[Incident]:
    return sorted(
        (i for i in snapshot.incidents.values() if is_open(i)),
        key=lambda i: (i.created_at, i.incident_id),
    )


def incident_views(snapshot: WorldSnapshot) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i in _open_incidents(snapshot):
        view: dict[str, Any] = {
            "incident_id": i.incident_id,
            "sector": i.sector,
            "trigger": i.trigger,
            "status": i.status.value,
            "created_at": i.created_at,
        }
        if i.status is IncidentStatus.AGENT_TIMEOUT and i.timeout_cause is not None:
            view["timeout_cause"] = i.timeout_cause.value
        out[i.incident_id] = view
    return out


# --- Operator controls -------------------------------------------------------------


def concerned_incident_of_unit(
    snapshot: WorldSnapshot, unit_id: str, holding_unit: HoldingUnitResolver | None
) -> Incident | None:
    """The Open_Incident whose Holding_Unit is `unit_id` (earliest-created first), or None.
    The Holding_Unit is app state, resolved by the app-provided `holding_unit`."""
    if holding_unit is None:
        return None
    for i in _open_incidents(snapshot):
        if holding_unit(snapshot, i) == unit_id:
            return i
    return None


def _control(control_type: str, label: str, **args: Any) -> dict[str, Any]:
    return {"type": control_type, "label": label, "enabled": True, **args}


def _recovery_options(
    snapshot: WorldSnapshot,
    u: UnitState,
    aliases: Mapping[str, str],
    holding_unit: HoldingUnitResolver | None,
) -> list[dict[str, Any]]:
    """Operator controls shown with a `RECOVERY_TIMEOUT` Recovery_Pending (10.11, 10.17)."""
    rp = u.recovery_pending
    assert rp is not None
    opts: list[dict[str, Any]] = []
    blocker = snapshot.units.get(rp.blocking_unit) if rp.blocking_unit else None
    if blocker is not None:
        b_alias = aliases.get(blocker.unit_id, blocker.unit_id)
        if blocker.status in (UnitStatus.OFFLINE, UnitStatus.AWAITING_RESTORE):
            opt = _control(
                "op.restore_unit",
                f"Restore {b_alias}",
                unit_id=blocker.unit_id,
                requires_node=True,
            )
            # Restore_Unit is accepted only in AWAITING_RESTORE (10.8).
            opt["enabled"] = blocker.status is UnitStatus.AWAITING_RESTORE
            opts.append(opt)
        opts.append(_control("unit.halt", f"Halt {b_alias}", unit_id=blocker.unit_id))
    incident = concerned_incident_of_unit(snapshot, u.unit_id, holding_unit)
    if incident is not None:
        opts.append(
            _control(
                "incident.cancel",
                f"Cancel {incident.incident_id}",
                incident_id=incident.incident_id,
                requires_reason=True,
            )
        )
    if RecoveryCause.HALT_LATCHED in rp.causes:
        alias = aliases.get(u.unit_id, u.unit_id)
        opts.append(_control("unit.release", f"Release {alias}", unit_id=u.unit_id))
    return opts


def build_controls(
    snapshot: WorldSnapshot,
    aliases: Mapping[str, str],
    *,
    release_all_shown: bool = False,
    holding_unit: HoldingUnitResolver | None = None,
) -> dict[str, Any]:
    """The Operator controls list (shown in both Run_Modes; 13.13).

    - `estop` and one `unit_halt` per Unit, always present (25.6);
    - `unit_recover` for every `FAULTED` Unit (25.6);
    - `unit_release` for every latched Unit (25.15);
    - `release_all` while `release_all_shown` (from an accepted `fleet.halt_all` until no
      Halt_Latch is set, 25.16), else None;
    - `incident_cancel` for every Open_Incident (with a required reason) and `incident_retry`
      for every `NEEDS_OPERATOR` / `AGENT_TIMEOUT` Incident (24.10);
    - `recovery_options` per Unit whose Recovery_Pending is timed out (10.11, 10.17).

    Disabling while disconnected is the client's job (13.8).
    """
    units = sorted(snapshot.units.values(), key=lambda u: u.unit_id)

    def alias(u: UnitState) -> str:
        return aliases.get(u.unit_id, u.unit_id)

    incidents = _open_incidents(snapshot)
    return {
        "estop": _control("fleet.halt_all", "E-STOP"),
        "unit_halt": [_control("unit.halt", f"Halt {alias(u)}", unit_id=u.unit_id) for u in units],
        "unit_recover": [
            _control("unit.recover", f"Recover {alias(u)}", unit_id=u.unit_id)
            for u in units
            if u.status is UnitStatus.FAULTED
        ],
        "unit_restore": [
            _control(
                "op.restore_unit",
                f"Restore {alias(u)} at {u.node}",
                unit_id=u.unit_id,
                node=u.node,
            )
            for u in units
            if u.status is UnitStatus.AWAITING_RESTORE
        ],
        "unit_release": [
            _control("unit.release", f"Release {alias(u)}", unit_id=u.unit_id)
            for u in units
            if u.halt_latch
        ],
        "release_all": _control("fleet.release_all", "Release all") if release_all_shown else None,
        "incident_cancel": [
            _control(
                "incident.cancel",
                f"Cancel {i.incident_id}",
                incident_id=i.incident_id,
                requires_reason=True,
            )
            for i in incidents
        ],
        "incident_retry": [
            _control("incident.retry", f"Retry {i.incident_id}", incident_id=i.incident_id)
            for i in incidents
            if i.status in (IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT)
        ],
        "recovery_options": {
            u.unit_id: _recovery_options(snapshot, u, aliases, holding_unit)
            for u in units
            if u.recovery_pending is not None and u.recovery_pending.timed_out
        },
    }


# --- whole view model ----------------------------------------------------------------


def build_view(
    snapshot: WorldSnapshot,
    now: float,
    aliases: Mapping[str, str],
    *,
    release_all_shown: bool = False,
    holding_unit: HoldingUnitResolver | None = None,
    app_viewmodel: AppViewModel | None = None,
    killed_units: frozenset[str] = frozenset(),
    placed_obstacles: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """The full Dashboard view model for `snapshot` at Core Clock time `now` (JSON types only).

    `killed_units` are the simulated Units the Judge has killed (`sim_killed`, 34.4).

    An exception from `app_viewmodel` propagates; the hub decides how to handle it.
    """
    view: dict[str, Any] = {
        "nodes": node_views(),
        "edges": edge_views(snapshot, placed_obstacles),
        "units": unit_views(snapshot, aliases, killed_units),
        "incidents": incident_views(snapshot),
        "controls": build_controls(
            snapshot, aliases, release_all_shown=release_all_shown, holding_unit=holding_unit
        ),
        "app": to_jsonable(dict(app_viewmodel(snapshot, now))) if app_viewmodel else {},
    }
    return view
