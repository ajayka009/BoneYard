"""YardScriptedFallbackPolicy: the deterministic, LLM-free Foreman policy of App 1 (task 18.4;
design "Scripted_Fallback_Policy versus ScriptedChatModel", Requirements 26.6, 26.9, 26.14).

The Foreman calls `propose(trigger, snapshot, results)` in place of the LLM when the agent is in
`SCRIPTED_FALLBACK` mode. Its Tool_Calls then pass the same gate and publisher as LLM Tool_Calls.
The policy is a pure function of the cycle-start snapshot and the results of this cycle so far.
It reads no trigger identity and holds no state, so identical inputs give identical proposals
(26.9).

The policy proposes only the App 1 tools (`assign_manifest`, `handoff_manifest`,
`complete_dock_delivery`) and the built-ins `dispatch_unit` and `lock_corridor_edge`. It never
proposes a system action (`__halt__`, `__recover__`, `__sector_complete__`, `__pad_state__`).

Decision rules, in the order the policy checks them. They follow the design's demo flows:

1. An undelivered Manifest with no Custody_Unit: give it to the first idle Unit (unit1 before
   unit2) that can take it, then dispatch that Unit to D2.
2. Custody_Unit failed (`handoff_cause` is set: faulted, offline, stale, or halt-latched): if it
   is faulted on an obstacle, lock the faulted Edge (an idempotent no-op when already locked,
   3.8). Then hand the Manifest to the other idle Unit that can take it, which dispatches it to
   D2. Without such a Unit, propose nothing.
3. Custody_Unit healthy and idle: if it is at D2 and its last `ROUTE_COMPLETE` matches the
   Manifest_Route_Command, complete the dock delivery. Otherwise dispatch it to D2, which also
   covers a Custody_Unit already at D2 that still needs a single-waypoint Route (14.12).
4. Custody_Unit moving, or in `AWAITING_RESTORE`: propose nothing and wait for the next trigger.

The "can take" test matches the gate. The Unit must be idle, not stale, not halt-latched, and
hold at least 30% battery for a HEAVY Manifest (15.5) or 15% otherwise (5.5). Units that are
moving are not chosen, because a `ROUTE` to a moving Unit would be refused by the Unit (7.2).

A cycle makes one batch of proposals. When `results` is not empty the policy returns nothing,
which ends the cycle. The next trigger re-derives the plan from the snapshot. A rejected call
therefore counts toward the Rejection_Streak, and the Foreman never loops (4.5).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Final

from core_engine.actions.builtins import DISPATCH_UNIT, LOCK_CORRIDOR_EDGE
from core_engine.agent.fallback import ToolCallSpec
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    UnitState,
    UnitStatus,
    WorldSnapshot,
)
from core_engine.world_state.reducer import Trigger

from yard_dispatcher.state import Manifest, manifests_of, undelivered_manifest
from yard_dispatcher.tools import (
    ASSIGN_MANIFEST,
    COMPLETE_DOCK_DELIVERY,
    DOCK_NODE,
    HANDOFF_MANIFEST,
    handoff_cause,
)

if TYPE_CHECKING:
    from core_engine.agent.graph import ToolResult

__all__ = [
    "HEAVY_MIN_BATTERY_PCT",
    "OUTBOUND_MIN_BATTERY_PCT",
    "UNIT_ORDER",
    "YardScriptedFallbackPolicy",
    "plan",
]

HEAVY_MIN_BATTERY_PCT: Final = 30  # 15.5: HEAVY custody needs at least 30%
OUTBOUND_MIN_BATTERY_PCT: Final = 15  # 5.5: outbound Routes need at least 15%
UNIT_ORDER: Final = ("unit1", "unit2")

# Incidents the policy may act on. NEEDS_OPERATOR and AGENT_TIMEOUT are left to the Operator (4.11).
_ACTIVE: Final = frozenset(
    {IncidentStatus.OPEN, IncidentStatus.IN_PROGRESS, IncidentStatus.WAITING_FOR_UNIT}
)


def _floor(manifest: Manifest) -> int:
    return HEAVY_MIN_BATTERY_PCT if manifest.cls == "HEAVY" else OUTBOUND_MIN_BATTERY_PCT


def _can_take(unit: UnitState, manifest: Manifest) -> bool:
    """True when the gate would accept this Unit as custody and as a dispatch to D2."""
    return (
        unit.status is UnitStatus.IDLE
        and not unit.stale
        and not unit.halt_latch
        and unit.battery_pct >= _floor(manifest)
    )


def _assign(manifest: Manifest, snapshot: WorldSnapshot) -> list[ToolCallSpec]:
    for unit_id in UNIT_ORDER:
        if _can_take(snapshot.units[unit_id], manifest):
            return [
                ToolCallSpec(
                    ASSIGN_MANIFEST, {"manifest_id": manifest.manifest_id, "unit_id": unit_id}
                ),
                ToolCallSpec(DISPATCH_UNIT, {"unit_id": unit_id, "destination": DOCK_NODE}),
            ]
    return []


def _failover(
    manifest: Manifest, custody: UnitState, snapshot: WorldSnapshot
) -> list[ToolCallSpec]:
    target = next(
        (
            unit_id
            for unit_id in UNIT_ORDER
            if unit_id != custody.unit_id and _can_take(snapshot.units[unit_id], manifest)
        ),
        None,
    )
    if target is None:
        return []
    specs: list[ToolCallSpec] = []
    # An obstacle fault has its Edge locked already, and this lock is an idempotent no-op (3.8).
    # A HALT fault has no Locked_Edge by design (D18 B), so it is not locked here.
    if (
        custody.status is UnitStatus.FAULTED
        and not custody.halt_latch
        and custody.halted_edge is not None
    ):
        specs.append(ToolCallSpec(LOCK_CORRIDOR_EDGE, {"edge_id": custody.halted_edge}))
    specs.append(
        ToolCallSpec(
            HANDOFF_MANIFEST,
            {"manifest_id": manifest.manifest_id, "from_unit": custody.unit_id, "to_unit": target},
        )
    )
    return specs


def _serve(manifest: Manifest, custody: UnitState) -> list[ToolCallSpec]:
    if custody.status is not UnitStatus.IDLE:
        return []  # moving: wait for ROUTE_COMPLETE; AWAITING_RESTORE: wait for the Operator
    done = custody.last_route_complete
    if (
        custody.node == DOCK_NODE
        and manifest.manifest_route_command is not None
        and done is not None
        and done.command_id == manifest.manifest_route_command
        and done.node == DOCK_NODE
    ):
        return [ToolCallSpec(COMPLETE_DOCK_DELIVERY, {"zone_id": DOCK_NODE})]  # 14.7, 14.8
    return [ToolCallSpec(DISPATCH_UNIT, {"unit_id": custody.unit_id, "destination": DOCK_NODE})]


def plan(snapshot: WorldSnapshot, results: Sequence[ToolResult]) -> list[ToolCallSpec]:
    """The proposals for one cycle round. Pure: a function of the snapshot and the results."""
    if results:
        return []  # one batch per cycle (see the module docstring)
    manifest = undelivered_manifest(manifests_of(snapshot))
    if manifest is None:
        return []
    incident: Incident | None = snapshot.incidents.get(manifest.incident_id)
    if incident is None or incident.status not in _ACTIVE:
        return []
    if manifest.custody_unit is None:
        return _assign(manifest, snapshot)
    custody = snapshot.units[manifest.custody_unit]
    if handoff_cause(custody) is not None:
        return _failover(manifest, custody, snapshot)
    return _serve(manifest, custody)


class YardScriptedFallbackPolicy:
    """The App 1 Scripted_Fallback_Policy.

    Register it through `AppPlugin.scripted_fallback_policy()`.

    `trigger` is part of the protocol but does not change the plan: the plan is derived from the
    snapshot, so every trigger that reaches this policy gets the same answer for the same state.
    """

    def propose(
        self, trigger: Trigger, snapshot: WorldSnapshot, results: tuple[ToolResult, ...]
    ) -> list[ToolCallSpec]:
        return plan(snapshot, results)
