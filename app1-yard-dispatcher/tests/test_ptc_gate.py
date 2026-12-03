"""PTCBlockSignalingGate (task 18.3): the App 1 PTC rules with the inherited core rules.

Requirements covered: 14.3 (ALREADY_ASSIGNED), 14.4 (HANDOFF_NOT_PERMITTED), 14.8 (NOT_AT_DOCK),
14.9 (INVALID_ACTION for unknown, delivered, or cancelled Manifests), 15.1 (BLOCK_RESERVED), 15.5
(BATTERY_HEAVY_MIN), and 5.7 (core rules run first; the PTC hook only adds rejections).

Most tests build snapshots by hand and call `validate_action` directly, so each outcome comes
from the gate alone. The last two tests run the same gate through the World_State_Graph to check
that a rejection commits nothing and an approval applies the 18.2 effects.
"""

from __future__ import annotations

from typing import Any

import pytest
from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import SectorAlert
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ProposedAction, ReasonCode, ToolCall
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import ToolRegistry
from core_engine.settings import BoneyardSettings
from core_engine.world_state.graph import ApplyApprovedAction, ApplySectorAlert, WorldStateGraph
from core_engine.world_state.models import (
    LockReason,
    RouteCompletion,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    initial_snapshot,
)
from yard_dispatcher.gate import HEAVY_MIN_BATTERY_PCT, PTCBlockSignalingGate
from yard_dispatcher.plugin import YardDispatcherPlugin
from yard_dispatcher.state import (
    MANIFESTS_KEY,
    RESERVED_KEY,
    Manifest,
    ManifestsExtension,
    ManifestsState,
    ReservedEdgesExtension,
    ReservedEdgesState,
)
from yard_dispatcher.tools import (
    ASSIGN_MANIFEST,
    COMPLETE_DOCK_DELIVERY,
    HANDOFF_MANIFEST,
    yard_domain_tools,
)

EXTENSIONS = (ManifestsExtension(), ReservedEdgesExtension())
RUN_ID = "t1"


def _registry() -> ToolRegistry:
    reg = builtin_registry()
    for spec in yard_domain_tools():
        reg.register(spec)
    return reg


REGISTRY = _registry()
CLOCK = FakeClock(10.0)
GATE = PTCBlockSignalingGate(clock=CLOCK, registry=REGISTRY)
RESOLVER = ActionResolver(REGISTRY, run_id=RUN_ID)


def _unit(unit_id: str, node: str, **fields: Any) -> UnitState:
    return UnitState(unit_id=unit_id, node=node, **fields)  # type: ignore[arg-type]


def _manifest(**fields: Any) -> Manifest:
    base: dict[str, Any] = {"manifest_id": "MAN-1", "incident_id": "INC-1", "cls": "STANDARD"}
    base.update(fields)
    return Manifest(**base)


def make_snapshot(
    *,
    units: list[UnitState] = (),  # type: ignore[assignment]
    manifests: list[Manifest] = (),  # type: ignore[assignment]
    reserved: dict[str, frozenset[str]] | None = None,
) -> WorldSnapshot:
    """A snapshot with unit1 at A1 and unit2 at A4 unless `units` overrides them."""
    merged = {u.unit_id: u for u in (_unit("unit1", "A1"), _unit("unit2", "A4"))}
    for u in units:
        merged[u.unit_id] = u
    base = initial_snapshot(EXTENSIONS)
    ext = dict(base.ext)
    ext[MANIFESTS_KEY] = ManifestsState(manifests={m.manifest_id: m for m in manifests})
    ext[RESERVED_KEY] = ReservedEdgesState(by_unit=reserved or {})
    return base.model_copy(update={"units": merged, "ext": ext})


def resolve(snapshot: WorldSnapshot, tool: str, **args: Any) -> ProposedAction:
    result = RESOLVER.resolve(ToolCall(call_id=f"c-{tool}", tool=tool, args=args), snapshot)
    assert isinstance(result, ProposedAction), result
    return result


def verdict(snapshot: WorldSnapshot, tool: str, **args: Any) -> ReasonCode:
    """The gate's reason code for one Tool_Call, with the 5.1 approved/code agreement checked."""
    result = GATE.validate_action(resolve(snapshot, tool, **args), snapshot)
    assert result.approved == (result.reason_code is ReasonCode.APPROVED)
    return result.reason_code


APPROVED = ReasonCode.APPROVED


# --- structure (steering Rule 4) -------------------------------------------------------------


def test_the_gate_overrides_only_the_domain_hook() -> None:
    overridden = set(vars(PTCBlockSignalingGate))
    assert "check_domain_rules" in overridden
    assert {"validate_action", "_result", "_decide_halt"}.isdisjoint(overridden)


def test_gate_refuses_to_run_without_the_app_extensions() -> None:
    bare = initial_snapshot(())  # no app1.* extension state
    action = resolve(make_snapshot(), ASSIGN_MANIFEST, manifest_id="MAN-1", unit_id="unit1")
    result = GATE.validate_action(action, bare)
    assert result.reason_code is ReasonCode.GATE_ERROR  # 5.11: fail closed


# --- assign_manifest (14.3, 14.9, 15.5) ------------------------------------------------------


def test_assign_to_an_open_manifest_without_custody_is_approved() -> None:
    s = make_snapshot(manifests=[_manifest()])
    assert verdict(s, ASSIGN_MANIFEST, manifest_id="MAN-1", unit_id="unit1") is APPROVED


@pytest.mark.parametrize(
    "manifest",
    [
        _manifest(delivered=True),
        _manifest(cancelled=True),
    ],
    ids=["delivered", "cancelled"],
)
def test_assign_to_a_delivered_or_cancelled_manifest_is_invalid(manifest: Manifest) -> None:
    s = make_snapshot(manifests=[manifest])
    assert verdict(s, ASSIGN_MANIFEST, manifest_id="MAN-1", unit_id="unit1") is (
        ReasonCode.INVALID_ACTION
    )


def test_assign_to_an_unknown_manifest_is_invalid() -> None:
    s = make_snapshot(manifests=[_manifest()])
    assert verdict(s, ASSIGN_MANIFEST, manifest_id="MAN-9", unit_id="unit1") is (
        ReasonCode.INVALID_ACTION
    )


def test_assign_to_a_manifest_that_already_has_custody_is_rejected() -> None:
    s = make_snapshot(manifests=[_manifest(custody_unit="unit2")])
    assert verdict(s, ASSIGN_MANIFEST, manifest_id="MAN-1", unit_id="unit1") is (
        ReasonCode.ALREADY_ASSIGNED
    )


@pytest.mark.parametrize(
    ("cls", "battery", "expected"),
    [
        ("HEAVY", HEAVY_MIN_BATTERY_PCT - 1, ReasonCode.BATTERY_HEAVY_MIN),
        ("HEAVY", HEAVY_MIN_BATTERY_PCT, APPROVED),  # exactly 30% passes (15.5)
        ("STANDARD", HEAVY_MIN_BATTERY_PCT - 1, APPROVED),  # the rule is for HEAVY only
    ],
)
def test_assign_checks_the_battery_of_a_heavy_manifest(
    cls: str, battery: int, expected: ReasonCode
) -> None:
    s = make_snapshot(
        units=[_unit("unit1", "A1", battery_pct=battery)],
        manifests=[_manifest(cls=cls)],
    )
    assert verdict(s, ASSIGN_MANIFEST, manifest_id="MAN-1", unit_id="unit1") is expected


# --- handoff_manifest (14.4, 14.5, 15.5) ------------------------------------------------------


def _failed_custody(**fields: Any) -> WorldSnapshot:
    """unit1 holds MAN-1 and has failed at A2; unit2 is an idle relief at A4."""
    return make_snapshot(
        units=[_unit("unit1", "A2", **fields)],
        manifests=[_manifest(custody_unit="unit1")],
    )


def _handoff(s: WorldSnapshot) -> ReasonCode:
    return verdict(s, HANDOFF_MANIFEST, manifest_id="MAN-1", from_unit="unit1", to_unit="unit2")


@pytest.mark.parametrize(
    "failure",
    [
        {"status": UnitStatus.FAULTED},
        {"status": UnitStatus.OFFLINE},
        {"stale": True},
        {"halt_latch": True},
    ],
    ids=["faulted", "offline", "stale", "halt-latched"],
)
def test_handoff_from_a_failed_custody_unit_is_approved(failure: dict[str, Any]) -> None:
    s = _failed_custody(**failure)
    assert _handoff(s) is APPROVED


def test_handoff_from_a_unit_that_has_not_failed_is_not_permitted() -> None:
    s = _failed_custody(status=UnitStatus.IDLE)
    assert _handoff(s) is ReasonCode.HANDOFF_NOT_PERMITTED


def test_handoff_from_a_unit_that_is_not_the_custody_unit_is_not_permitted() -> None:
    # unit2 is OFFLINE, a failed state, but unit1 holds custody. The core rules pass (unit1 is
    # the receiving Unit and is available), so the PTC custody check decides.
    s = make_snapshot(
        units=[_unit("unit2", "A4", status=UnitStatus.OFFLINE)],
        manifests=[_manifest(custody_unit="unit1")],
    )
    result = verdict(s, HANDOFF_MANIFEST, manifest_id="MAN-1", from_unit="unit2", to_unit="unit1")
    assert result is ReasonCode.HANDOFF_NOT_PERMITTED


def test_handoff_to_a_halt_latched_relief_is_refused_by_the_core_first() -> None:
    # The core HALT_LATCHED rule (5.15) runs before the PTC rules and covers to_unit.
    s = make_snapshot(
        units=[
            _unit("unit1", "A2", status=UnitStatus.FAULTED),
            _unit("unit2", "A4", halt_latch=True),
        ],
        manifests=[_manifest(custody_unit="unit1")],
    )
    assert _handoff(s) is ReasonCode.HALT_LATCHED


@pytest.mark.parametrize(
    ("battery", "expected"),
    [
        (HEAVY_MIN_BATTERY_PCT - 10, ReasonCode.BATTERY_HEAVY_MIN),
        (HEAVY_MIN_BATTERY_PCT, APPROVED),
        (14, ReasonCode.BATTERY_LOW),  # core BATTERY_LOW (5.5) runs before the PTC battery rule
    ],
)
def test_handoff_of_a_heavy_manifest_checks_the_relief_battery(
    battery: int, expected: ReasonCode
) -> None:
    s = make_snapshot(
        units=[
            _unit("unit1", "A2", status=UnitStatus.FAULTED),
            _unit("unit2", "A4", battery_pct=battery),
        ],
        manifests=[_manifest(cls="HEAVY", custody_unit="unit1")],
    )
    assert _handoff(s) is expected


def test_handoff_of_a_standard_manifest_ignores_the_relief_battery() -> None:
    s = make_snapshot(
        units=[
            _unit("unit1", "A2", status=UnitStatus.FAULTED),
            _unit("unit2", "A4", battery_pct=20),
        ],
        manifests=[_manifest(cls="STANDARD", custody_unit="unit1")],
    )
    assert _handoff(s) is APPROVED


def test_handoff_of_a_cancelled_manifest_is_invalid() -> None:
    s = make_snapshot(
        units=[_unit("unit1", "A2", status=UnitStatus.FAULTED)],
        manifests=[_manifest(custody_unit="unit1", cancelled=True)],
    )
    assert _handoff(s) is ReasonCode.INVALID_ACTION


# --- dispatch_unit and the reservation rule (15.1) -------------------------------------------


def test_route_over_an_edge_reserved_by_another_unit_is_blocked() -> None:
    # unit2's Route A4 -> D2 starts A4, A3, A2, ...; unit1's reservation covers A3_A4.
    s = make_snapshot(reserved={"unit1": frozenset({"A3_A4"})})
    assert verdict(s, "dispatch_unit", unit_id="unit2", destination="D2") is (
        ReasonCode.BLOCK_RESERVED
    )


def test_a_units_own_reservations_do_not_block_its_next_route() -> None:
    s = make_snapshot(reserved={"unit2": frozenset({"A3_A4"})})
    assert verdict(s, "dispatch_unit", unit_id="unit2", destination="D2") is APPROVED


def test_a_reservation_off_the_route_does_not_block_it() -> None:
    s = make_snapshot(reserved={"unit1": frozenset({"A1_A2"})})
    assert verdict(s, "dispatch_unit", unit_id="unit2", destination="D2") is APPROVED


def test_a_handoff_route_over_another_units_reservation_is_blocked() -> None:
    s = make_snapshot(
        units=[_unit("unit1", "A2", status=UnitStatus.FAULTED)],
        manifests=[_manifest(custody_unit="unit1")],
        reserved={"unit1": frozenset({"A3_A4"})},
    )
    assert _handoff(s) is ReasonCode.BLOCK_RESERVED


# --- complete_dock_delivery (14.8, 14.9) -----------------------------------------------------

ROUTE_ID = "t1-000001"


def _at_dock(**fields: Any) -> WorldSnapshot:
    """unit1 is at D2 and holds the undelivered MAN-1, whose Manifest_Route_Command is ROUTE_ID."""
    unit = _unit("unit1", "D2", **fields)
    manifest = _manifest(custody_unit="unit1", manifest_route_command=ROUTE_ID)
    return make_snapshot(units=[unit], manifests=[manifest])


def _completed(command_id: str = ROUTE_ID, node: str = "D2") -> RouteCompletion:
    return RouteCompletion(command_id=command_id, node=node)  # type: ignore[arg-type]


def test_complete_after_route_complete_at_the_dock_is_approved() -> None:
    s = _at_dock(last_route_complete=_completed())
    assert verdict(s, COMPLETE_DOCK_DELIVERY, zone_id="D2") is APPROVED


def test_complete_with_no_undelivered_manifest_is_invalid() -> None:
    s = make_snapshot(manifests=[_manifest(custody_unit="unit1", delivered=True)])
    assert verdict(s, COMPLETE_DOCK_DELIVERY, zone_id="D2") is ReasonCode.INVALID_ACTION


def test_complete_for_a_sector_other_than_the_dock_is_not_at_dock() -> None:
    s = _at_dock(last_route_complete=_completed())
    assert verdict(s, COMPLETE_DOCK_DELIVERY, zone_id="A1") is ReasonCode.NOT_AT_DOCK


def test_complete_without_a_custody_unit_is_not_at_dock() -> None:
    s = make_snapshot(manifests=[_manifest(manifest_route_command=ROUTE_ID)])
    assert verdict(s, COMPLETE_DOCK_DELIVERY, zone_id="D2") is ReasonCode.NOT_AT_DOCK


def test_complete_with_the_custody_unit_away_from_the_dock_is_not_at_dock() -> None:
    unit = _unit("unit1", "A2", last_route_complete=_completed())
    s = make_snapshot(
        units=[unit],
        manifests=[_manifest(custody_unit="unit1", manifest_route_command=ROUTE_ID)],
    )
    assert verdict(s, COMPLETE_DOCK_DELIVERY, zone_id="D2") is ReasonCode.NOT_AT_DOCK


def test_complete_without_a_manifest_route_command_is_not_at_dock() -> None:
    unit = _unit("unit1", "D2", last_route_complete=_completed())
    s = make_snapshot(units=[unit], manifests=[_manifest(custody_unit="unit1")])
    assert verdict(s, COMPLETE_DOCK_DELIVERY, zone_id="D2") is ReasonCode.NOT_AT_DOCK


@pytest.mark.parametrize(
    "completion",
    [
        None,  # no ROUTE_COMPLETE yet
        _completed(command_id="t1-000000"),  # completion of an earlier command
        _completed(node="C2"),  # right command id, but it did not end at the dock
    ],
    ids=["none", "other-command", "not-at-dock"],
)
def test_complete_needs_route_complete_at_the_dock_for_the_manifest_route_command(
    completion: RouteCompletion | None,
) -> None:
    s = _at_dock(last_route_complete=completion)
    assert verdict(s, COMPLETE_DOCK_DELIVERY, zone_id="D2") is ReasonCode.NOT_AT_DOCK


# --- core rules still run first (5.7, 5.10) ---------------------------------------------------


def test_a_core_rejection_is_returned_before_the_ptc_rules() -> None:
    # MAN-1 already has custody (would be ALREADY_ASSIGNED), and the Unit named by the assign
    # is halt-latched. The core HALT_LATCHED rule runs first, so the PTC rule is never reached.
    s = make_snapshot(
        units=[_unit("unit1", "A1", halt_latch=True)],
        manifests=[_manifest(custody_unit="unit2")],
    )
    assert verdict(s, ASSIGN_MANIFEST, manifest_id="MAN-1", unit_id="unit1") is (
        ReasonCode.HALT_LATCHED
    )


# --- through the World_State_Graph (18.2 effects with the PTC gate) ---------------------------


def _graph() -> WorldStateGraph:
    settings = BoneyardSettings.load({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"})
    return WorldStateGraph(
        CLOCK,
        EXTENSIONS,
        initial=initial_snapshot(EXTENSIONS),
        tools=REGISTRY,
        event_handlers=YardDispatcherPlugin(settings).event_handlers(),
        run_id=RUN_ID,
        command_index=lambda: frozenset(),
    )


async def _approve(graph: WorldStateGraph, tool: str, **args: Any) -> Any:
    """Resolve a Tool_Call against the current snapshot and submit it through the PTC gate."""
    action = RESOLVER.resolve(ToolCall(call_id=f"c-{tool}", tool=tool, args=args), graph.current())
    assert isinstance(action, ProposedAction), action
    return await graph.submit(ApplyApprovedAction(action, GATE))


async def test_a_rejected_assign_commits_nothing_through_the_graph() -> None:
    graph = _graph()
    try:
        alert = SectorAlert(sector="D2", trigger="LONG", ts_ms=1)
        await graph.submit(ApplySectorAlert(alert, 10.0))  # type: ignore[arg-type]
        first = await _approve(graph, ASSIGN_MANIFEST, manifest_id="MAN-1", unit_id="unit1")
        assert first.validation.approved
        before = graph.current()
        result = await _approve(graph, ASSIGN_MANIFEST, manifest_id="MAN-1", unit_id="unit2")
        assert result.validation.reason_code is ReasonCode.ALREADY_ASSIGNED
        assert not result.committed
        assert graph.current() == before  # custody still unit1, version unchanged
    finally:
        await graph.aclose()


async def test_a_reservation_conflict_rejects_the_second_route_and_keeps_the_first() -> None:
    graph = _graph()
    try:
        first = await _approve(graph, "dispatch_unit", unit_id="unit1", destination="D2")
        assert first.validation.approved
        reserved_after_first = graph.current().ext[RESERVED_KEY]
        assert reserved_after_first.by_unit["unit1"] == {"A1_A2", "A2_B2", "B2_C2", "C2_D2"}

        second = await _approve(graph, "dispatch_unit", unit_id="unit2", destination="D2")
        assert second.validation.reason_code is ReasonCode.BLOCK_RESERVED
        assert not second.committed
        assert graph.current().ext[RESERVED_KEY] == reserved_after_first
    finally:
        await graph.aclose()


# --- planned routes around locked Edges --------------------------------------------------------


def test_a_planned_route_avoids_a_locked_edge_and_is_approved() -> None:
    # The Path_Planner routes around locked Edges, so the planned Route is approvable.
    base = make_snapshot()
    locked = base.model_copy(update={"locked_edges": {"A3_A4": LockReason.FAULT_OBSTACLE}})
    assert verdict(locked, "dispatch_unit", unit_id="unit2", destination="D2") is APPROVED
