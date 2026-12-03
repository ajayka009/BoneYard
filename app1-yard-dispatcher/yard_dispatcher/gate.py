"""PTCBlockSignalingGate: the App 1 Policy_Gate (Requirements 14.3, 14.4, 14.8, 14.9, 15.1, 15.5).

The gate subclasses `BasePolicyGate` and overrides only `check_domain_rules` (steering Rule 4).
The core rules of Requirement 5 run before this hook, so the PTC rules only add rejections (5.7).

The PTC rules run in the order of the design's PTC table. The first failing rule gives the
reason code:

1. `INVALID_ACTION` (14.9): an assign or handoff names an unknown, delivered, or cancelled
   Manifest, or `complete_dock_delivery` finds no undelivered Manifest.
2. `ALREADY_ASSIGNED` (14.3): `assign_manifest` names a Manifest that already has a Custody_Unit.
3. `HANDOFF_NOT_PERMITTED` (14.4): `handoff_manifest` names a `from_unit` that is not the
   Custody_Unit, or that is not failed (`handoff_cause` returns None).
4. `BATTERY_HEAVY_MIN` (15.5): a HEAVY Manifest goes to a Unit below 30%. Exactly 30% passes.
5. `BLOCK_RESERVED` (15.1): a Route crosses an Edge reserved by a Unit other than the commanded one.
6. `NOT_AT_DOCK` (14.8): `complete_dock_delivery` is not backed by the Custody_Unit's
   `ROUTE_COMPLETE` at D2 that carries the Manifest_Route_Command.

The rules read the snapshot only. A missing App 1 extension raises inside the rule, and the base
gate reports that as `GATE_ERROR` (5.11), so nothing is committed.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from core_engine.actions.models import ProposedAction, ReasonCode, RouteCommand
from core_engine.gate.base_policy_gate import APPROVE, BasePolicyGate, Reject, RuleOutcome
from core_engine.grid import UnitId
from core_engine.world_state.models import WorldSnapshot

from yard_dispatcher.state import (
    MANIFESTS_KEY,
    RESERVED_KEY,
    Manifest,
    ManifestsState,
    ReservedEdgesState,
    reserved_for,
    route_edges,
    undelivered_manifest,
)
from yard_dispatcher.tools import (
    ASSIGN_MANIFEST,
    COMPLETE_DOCK_DELIVERY,
    DOCK_NODE,
    HANDOFF_MANIFEST,
    AssignManifestArgs,
    CompleteDockDeliveryArgs,
    HandoffManifestArgs,
    handoff_cause,
)

__all__ = ["HEAVY_MIN_BATTERY_PCT", "PTCBlockSignalingGate"]

HEAVY_MIN_BATTERY_PCT = 30
"""A HEAVY Manifest needs its receiving Unit at or above this battery level (15.5)."""

_MANIFEST_TOOLS = frozenset({ASSIGN_MANIFEST, HANDOFF_MANIFEST})

DomainRule = Callable[[ProposedAction, WorldSnapshot], RuleOutcome]


# --- argument and state access -------------------------------------------------------------


def _parsed[T](action: ProposedAction, model: type[T]) -> T:
    """The action's parsed arguments as `model`. Core rule 1 has already rejected actions whose
    arguments fail their schema, so a mismatch here is a bug and raises (GATE_ERROR)."""
    args = action.parsed_args
    if not isinstance(args, model):
        raise TypeError(f"{action.tool}: parsed arguments are not {model.__name__}")
    return args


def _manifest_args(action: ProposedAction) -> AssignManifestArgs | HandoffManifestArgs:
    args = action.parsed_args
    if isinstance(args, AssignManifestArgs | HandoffManifestArgs):
        return args
    raise TypeError(f"{action.tool}: parsed arguments are not manifest arguments")


def _manifests(s: WorldSnapshot) -> ManifestsState:
    return cast(ManifestsState, s.ext[MANIFESTS_KEY])


def _reserved(s: WorldSnapshot) -> ReservedEdgesState:
    return cast(ReservedEdgesState, s.ext[RESERVED_KEY])


def _open_manifest(state: ManifestsState, manifest_id: str) -> Manifest | None:
    """The Manifest if it exists and is neither delivered nor cancelled."""
    m = state.manifests.get(manifest_id)
    if m is None or m.delivered or m.cancelled:
        return None
    return m


def _target(action: ProposedAction, s: WorldSnapshot) -> Manifest:
    """The open Manifest an assign or handoff names. `_rule_manifest_is_open` runs first and
    rejects anything else, so a miss here is a bug; raising fails closed (GATE_ERROR)."""
    target = _open_manifest(_manifests(s), _manifest_args(action).manifest_id)
    if target is None:
        raise LookupError(f"{action.tool}: manifest is not open (checked by an earlier rule)")
    return target


# --- PTC rules, in table order -------------------------------------------------------------


def _rule_manifest_is_open(action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
    """14.9: assign and handoff must name an undelivered, uncancelled Manifest."""
    if action.tool not in _MANIFEST_TOOLS:
        return APPROVE
    manifest_id = _manifest_args(action).manifest_id
    if _open_manifest(_manifests(s), manifest_id) is None:
        return Reject(
            ReasonCode.INVALID_ACTION,
            f"{manifest_id} is unknown, delivered, or cancelled",
        )
    return APPROVE


def _rule_dock_has_manifest(action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
    """14.9: `complete_dock_delivery` needs an undelivered Manifest for the dock."""
    if action.tool != COMPLETE_DOCK_DELIVERY:
        return APPROVE
    if undelivered_manifest(_manifests(s)) is None:
        return Reject(ReasonCode.INVALID_ACTION, "no undelivered Manifest is bound for the dock")
    return APPROVE


def _rule_already_assigned(action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
    """14.3: a Manifest keeps its Custody_Unit; assign never replaces it."""
    if action.tool != ASSIGN_MANIFEST:
        return APPROVE
    target = _target(action, s)
    if target.custody_unit is not None:
        return Reject(
            ReasonCode.ALREADY_ASSIGNED,
            f"{target.manifest_id} already has Custody_Unit {target.custody_unit}",
        )
    return APPROVE


def _rule_handoff_permitted(action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
    """14.4: only the Custody_Unit can be handed off, and only once it has failed."""
    if action.tool != HANDOFF_MANIFEST:
        return APPROVE
    args = _parsed(action, HandoffManifestArgs)
    target = _target(action, s)
    if target.custody_unit != args.from_unit:
        return Reject(
            ReasonCode.HANDOFF_NOT_PERMITTED,
            f"{args.from_unit} is not the Custody_Unit of {target.manifest_id}",
        )
    if handoff_cause(s.units[args.from_unit]) is None:
        return Reject(
            ReasonCode.HANDOFF_NOT_PERMITTED,
            f"{args.from_unit} is not FAULTED, OFFLINE, Stale, or halt-latched",
        )
    return APPROVE


def _rule_heavy_battery(action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
    """15.5: a HEAVY Manifest goes only to a Unit with at least 30% battery."""
    if action.tool not in _MANIFEST_TOOLS:
        return APPROVE
    target = _target(action, s)
    if target.cls != "HEAVY":
        return APPROVE
    args = _manifest_args(action)
    receiver = args.to_unit if isinstance(args, HandoffManifestArgs) else args.unit_id
    level = s.units[receiver].battery_pct
    if level < HEAVY_MIN_BATTERY_PCT:
        return Reject(
            ReasonCode.BATTERY_HEAVY_MIN,
            f"{receiver} battery {level}% is below {HEAVY_MIN_BATTERY_PCT}% for a HEAVY Manifest",
        )
    return APPROVE


def _rule_block_reserved(action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
    """15.1: no Route may cross an Edge reserved by another Unit. The commanded Unit's own
    reservations do not count, because it replaces them when the Route is approved (15.2)."""
    reserved = _reserved(s)
    for command in action.commands:
        if not isinstance(command, RouteCommand):
            continue
        edges = route_edges(command.waypoints)
        for other in sorted(s.units):
            if other == command.unit_id:
                continue
            clash = edges & reserved_for(reserved, cast(UnitId, other))
            if clash:
                return Reject(
                    ReasonCode.BLOCK_RESERVED,
                    f"Route for {command.unit_id} crosses {sorted(clash)[0]}, "
                    f"which {other} has reserved",
                )
    return APPROVE


def _rule_not_at_dock(action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
    """14.8: delivery needs the Custody_Unit at D2 and its ROUTE_COMPLETE at D2 for the
    Manifest_Route_Command. A completion from before custody, or for another command, never
    matches, because the Manifest_Route_Command is recorded only after custody (14.10)."""
    if action.tool != COMPLETE_DOCK_DELIVERY:
        return APPROVE
    args = _parsed(action, CompleteDockDeliveryArgs)
    target = undelivered_manifest(_manifests(s))
    if target is None:  # `_rule_dock_has_manifest` rejects this first
        return Reject(ReasonCode.INVALID_ACTION, "no undelivered Manifest is bound for the dock")
    if args.zone_id != DOCK_NODE:
        return Reject(ReasonCode.NOT_AT_DOCK, f"{args.zone_id} is not the dock {DOCK_NODE}")
    if target.custody_unit is None:
        return Reject(ReasonCode.NOT_AT_DOCK, f"{target.manifest_id} has no Custody_Unit")
    unit = s.units[target.custody_unit]
    if unit.node != DOCK_NODE:
        return Reject(
            ReasonCode.NOT_AT_DOCK,
            f"Custody_Unit {unit.unit_id} is at {unit.node}, not {DOCK_NODE}",
        )
    if target.manifest_route_command is None:
        return Reject(
            ReasonCode.NOT_AT_DOCK, f"{target.manifest_id} has no Manifest_Route_Command yet"
        )
    done = unit.last_route_complete
    if done is None or done.command_id != target.manifest_route_command or done.node != DOCK_NODE:
        return Reject(
            ReasonCode.NOT_AT_DOCK,
            f"{unit.unit_id} has not reported ROUTE_COMPLETE at {DOCK_NODE} "
            f"for {target.manifest_route_command}",
        )
    return APPROVE


_DOMAIN_RULES: tuple[DomainRule, ...] = (
    _rule_manifest_is_open,
    _rule_dock_has_manifest,
    _rule_already_assigned,
    _rule_handoff_permitted,
    _rule_heavy_battery,
    _rule_block_reserved,
    _rule_not_at_dock,
)


class PTCBlockSignalingGate(BasePolicyGate):
    """App 1 Policy_Gate: the inherited core rules, then the PTC rules of Requirements 14 and 15.

    It overrides only `check_domain_rules`. It adds rejections and never removes one.
    """

    def check_domain_rules(self, action: ProposedAction, world_state: WorldSnapshot) -> RuleOutcome:
        for rule in _DOMAIN_RULES:
            outcome = rule(action, world_state)
            if outcome.rejected:
                return outcome
        return APPROVE
