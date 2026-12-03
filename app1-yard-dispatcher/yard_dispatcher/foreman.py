"""YardForemanAgent: the App 1 (Yard_Dispatcher) Foreman_Agent (task 18.4; design "Foreman_Agent
state machine", Requirements 4.2, 14.2, 14.5, 14.7, 15.10).

`BaseForemanAgent` runs the reasoning cycle: the gate-and-execute node, the Rejection_Streak
escalation, the timeouts, and the token limits. This subclass supplies only the App 1 parts
through the hooks: the system prompt, the domain tools, and the domain context.

No Route is fixed here. The model asks for `dispatch_unit` and the Path_Planner computes the
Route. The prompt gives the dispatch rules in words and never lists Nodes or Edges to use.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from core_engine.actions.tools import ToolSpec
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.world_state.models import Incident, WorldSnapshot

from yard_dispatcher.state import (
    Manifest,
    ManifestsState,
    ReservedEdgesState,
    manifests_of,
    reserved_for,
    reserved_of,
    undelivered_manifest,
)
from yard_dispatcher.tools import yard_domain_tools

__all__ = ["SYSTEM_PROMPT", "YardForemanAgent", "custody_holder", "domain_context"]

SYSTEM_PROMPT: str = """\
You are the Foreman_Agent of the BONE-YARD Yard_Dispatcher, a demonstration testbed. You do not
drive the vehicles. You propose Tool_Calls, and a deterministic Policy_Gate approves or rejects
each one before any command is sent.

Units: unit1 is Loco-01 and unit2 is Loco-02. Dock D2 is the destination of every Manifest. A1
and A4 are the depots. A Manifest is HEAVY (long press) or STANDARD (short press).

How to work a Manifest:
1. A new undelivered Manifest with no Custody_Unit: give it to an idle Loco that has enough
   battery with assign_manifest, then send that Loco to D2 with dispatch_unit. The Path_Planner
   chooses the Route, so do not name Nodes or Edges yourself.
2. Custody_Unit faulted, offline, stale, or halt-latched: hand the Manifest to an idle Loco with
   handoff_manifest, which also sends that Loco to D2. A faulted Loco's obstacle Edge is already
   locked, so you do not need to lock it again. You cannot unlock any Edge.
3. Custody_Unit idle at D2 after ROUTE_COMPLETE for the Manifest's Manifest_Route_Command:
   complete_dock_delivery with zone_id D2.
4. Custody_Unit moving: wait. Make no call.

Gate rejections come back as tool results with a reason code. Read the code and change your
plan. Do not repeat a rejected call unchanged. Reply with no Tool_Call when nothing needs to be
done. Use only the tools you are given.
"""


def custody_holder(snapshot: WorldSnapshot, incident: Incident) -> str | None:
    """The Holding_Unit of `incident`: the Custody_Unit of its undelivered Manifest (glossary).

    Passed to the core's Concerned_Incident lookup so a Unit event resolves to the Incident the
    Loco is carrying (4.1, 4.11)."""
    for manifest in manifests_of(snapshot).manifests.values():
        if (
            manifest.incident_id == incident.incident_id
            and not manifest.delivered
            and not manifest.cancelled
        ):
            return manifest.custody_unit
    return None


def _manifest_line(manifest: Manifest) -> str:
    custody = manifest.custody_unit or "none"
    route = manifest.manifest_route_command or "none"
    return (
        f"- {manifest.manifest_id} (incident {manifest.incident_id}): class {manifest.cls}, "
        f"dock {manifest.dock}, custody {custody}, Manifest_Route_Command {route}"
    )


def domain_context(snapshot: WorldSnapshot) -> str:
    """The App 1 state the model needs, from the cycle-start snapshot. It lists Manifests, each
    Unit's position and Reserved_Edges, Halt_Latches, and Locked_Edges. It contains no Route."""
    manifests: ManifestsState = manifests_of(snapshot)
    reserved: ReservedEdgesState = reserved_of(snapshot)
    lines = ["Yard_Dispatcher state:"]

    open_manifests = sorted(
        (m for m in manifests.manifests.values() if not m.delivered and not m.cancelled),
        key=lambda m: (len(m.manifest_id), m.manifest_id),
    )
    lines.append("Undelivered Manifests:")
    if open_manifests:
        lines.extend(_manifest_line(m) for m in open_manifests)
    else:
        lines.append("- none")

    lines.append("Units:")
    for unit_id in sorted(snapshot.units):
        unit = snapshot.units[unit_id]
        edges = ", ".join(sorted(reserved_for(reserved, unit_id))) or "none"
        position = unit.node if unit.edge is None else f"on {unit.edge}"
        lines.append(
            f"- {unit_id}: status {unit.status}, at {position}, "
            f"stale {'yes' if unit.stale else 'no'}, "
            f"battery {unit.battery_pct}%, halt latch {'set' if unit.halt_latch else 'clear'}, "
            f"Reserved_Edges {edges}"
        )

    locked = ", ".join(
        f"{edge} ({reason})" for edge, reason in sorted(snapshot.locked_edges.items())
    )
    lines.append(f"Locked_Edges: {locked or 'none'}")

    undelivered = undelivered_manifest(manifests)
    if undelivered is not None:
        incident = snapshot.incidents.get(undelivered.incident_id)
        if incident is not None:
            lines.append(f"Incident {incident.incident_id} status: {incident.status}")
    return "\n".join(lines)


class YardForemanAgent(BaseForemanAgent):
    """The App 1 Foreman. It overrides only the hooks, so the core's sealed cycle applies."""

    def __init__(self, deps: ForemanDeps) -> None:
        # The custody lookup is App 1 state, so the app supplies it. The core's Concerned_Incident
        # rule reads it through `ForemanDeps.holding_unit`. An explicit resolver is kept as given.
        super().__init__(replace(deps, holding_unit=deps.holding_unit or custody_holder))

    def system_prompt(self) -> str:
        return SYSTEM_PROMPT

    def domain_tools(self) -> Sequence[ToolSpec]:
        return yard_domain_tools()

    def domain_context(self, snapshot: WorldSnapshot) -> str:
        return domain_context(snapshot)
