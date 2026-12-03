"""App 1 domain tools (task 18.2) driven through the real World_State_Graph actor.

Requirements covered: 14.2 (assign sets custody and IN_PROGRESS), 14.5 (handoff moves custody in
one update, dispatches the other Loco on the Path_Planner Route, logs the cause and Clock time),
14.7 (complete_dock_delivery records elapsed time and the SLA result, sets COMPLETE, derives the
wayside COMPLETE), 14.10-14.12 (Manifest_Route_Command lifecycle), 15.2 (approved ROUTE replaces the
Unit's Reserved_Edges before publish), 15.10 (CMD_REJECTED releases only for the last ROUTE), 6.8
(a latch refusal releases reservations), 6.6/16.13-style rollback of publish failures, and 3.9 (no
tool unlocks an Edge).

The gate here is the core `BasePolicyGate` (no App 1 domain rules yet, task 18.3). The effects
assume the PTC_Gate approved the action, so these tests check the core rules plus the effects.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

import pytest
from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import FaultObstacle, SectorAlert, StatusOffline
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ProposedAction, SectorCommand, ToolCall
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import RoutingKind, ToolRegistry
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.settings import BoneyardSettings
from core_engine.world_state.graph import (
    ApplyApprovedAction,
    ApplySectorAlert,
    ApplyUnitMessage,
    CompensateCmdRejected,
    CompensateHaltLatched,
    CompensatePublishFailure,
    MarkStale,
    Mutation,
    MutationResult,
    SetHaltLatch,
    WorldStateGraph,
)
from core_engine.world_state.models import (
    IncidentStatus,
    LockReason,
    UnitState,
    WorldSnapshot,
    initial_snapshot,
)
from yard_dispatcher.plugin import YardDispatcherPlugin
from yard_dispatcher.state import (
    MANIFESTS_KEY,
    RESERVED_KEY,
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
RUN_ID = "r1"


def _settings() -> BoneyardSettings:
    return BoneyardSettings.load({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"})


def _registry() -> ToolRegistry:
    reg = builtin_registry()
    for spec in yard_domain_tools():
        reg.register(spec)
    return reg


REGISTRY = _registry()
HANDLERS = YardDispatcherPlugin(_settings()).event_handlers()


def _snapshot(unit1_node: str = "A1", locked: dict[str, LockReason] | None = None) -> WorldSnapshot:
    snap = initial_snapshot(EXTENSIONS)
    units = {**snap.units, "unit1": UnitState(unit_id="unit1", node=unit1_node)}  # type: ignore[arg-type]
    return snap.model_copy(update={"units": units, "locked_edges": locked or {}})


@dataclass
class Env:
    clock: FakeClock
    graph: WorldStateGraph
    gate: BasePolicyGate
    resolver: ActionResolver

    async def apply(self, *muts: Mutation) -> WorldSnapshot:
        for m in muts:
            result = await self.graph.submit(m)
            assert result.ok, result
        return self.graph.current()

    async def submit(self, m: Mutation) -> MutationResult:
        return await self.graph.submit(m)

    async def approve(
        self, tool: str, args: dict[str, Any]
    ) -> tuple[MutationResult, ProposedAction]:
        action = self.resolver.resolve(
            ToolCall(call_id=f"call-{tool}", tool=tool, args=args), self.graph.current()
        )
        assert isinstance(action, ProposedAction), action
        result = await self.graph.submit(ApplyApprovedAction(action, self.gate))
        return result, action

    async def close(self) -> None:
        await self.graph.aclose()


MakeEnv = Callable[..., Env]


@pytest.fixture
async def make_env() -> AsyncIterator[MakeEnv]:
    envs: list[Env] = []

    def make(unit1_node: str = "A1", locked: dict[str, LockReason] | None = None) -> Env:
        clock = FakeClock(10.0)
        graph = WorldStateGraph(
            clock,
            EXTENSIONS,
            initial=_snapshot(unit1_node, locked),
            tools=REGISTRY,
            event_handlers=HANDLERS,
            run_id=RUN_ID,
            command_index=lambda: frozenset(),
        )
        env = Env(
            clock=clock,
            graph=graph,
            gate=BasePolicyGate(clock=clock, registry=REGISTRY),
            resolver=ActionResolver(REGISTRY, run_id=RUN_ID),
        )
        envs.append(env)
        return env

    yield make
    for env in envs:
        await env.close()


def _manifests(snap: WorldSnapshot) -> ManifestsState:
    state = snap.ext[MANIFESTS_KEY]
    assert isinstance(state, ManifestsState)
    return state


def _reserved(snap: WorldSnapshot) -> ReservedEdgesState:
    state = snap.ext[RESERVED_KEY]
    assert isinstance(state, ReservedEdgesState)
    return state


def _edges_of(waypoints: tuple[str, ...]) -> frozenset[str]:
    return frozenset("_".join(sorted(pair)) for pair in pairwise(waypoints))


async def _manifest(env: Env, trigger: str = "LONG") -> str:
    """Raise a D2 alert at Clock 10 s; return the Incident id. Creates MAN-1 (14.1)."""
    await env.apply(ApplySectorAlert(SectorAlert(sector="D2", trigger=trigger, ts_ms=1), 10.0))  # type: ignore[arg-type]
    (incident_id,) = env.graph.current().incidents.keys()
    return incident_id


async def _assign_unit1(env: Env) -> None:
    result, _ = await env.approve(ASSIGN_MANIFEST, {"manifest_id": "MAN-1", "unit_id": "unit1"})
    assert result.validation is not None and result.validation.approved


# --- registration ------------------------------------------------------------------------


def test_app_tools_register_beside_the_builtins_and_none_unlocks_edges() -> None:
    assert [s.name for s in yard_domain_tools()] == [
        ASSIGN_MANIFEST,
        HANDOFF_MANIFEST,
        COMPLETE_DOCK_DELIVERY,
    ]
    assert REGISTRY.unlocking_tools() == ()  # 3.9
    assert all(not s.system for s in yard_domain_tools())
    handoff = REGISTRY.get(HANDOFF_MANIFEST)
    assert handoff is not None and handoff.routing is RoutingKind.PATH_PLANNER
    for name in (ASSIGN_MANIFEST, COMPLETE_DOCK_DELIVERY):
        spec = REGISTRY.get(name)
        assert spec is not None and spec.routing is RoutingKind.NONE


# --- assign_manifest (14.2) --------------------------------------------------------------


async def test_assign_manifest_sets_custody_and_marks_the_incident_in_progress(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    incident_id = await _manifest(env)
    result, _ = await env.approve(ASSIGN_MANIFEST, {"manifest_id": "MAN-1", "unit_id": "unit1"})
    assert result.validation is not None and result.validation.approved
    snap = env.graph.current()
    assert _manifests(snap).manifests["MAN-1"].custody_unit == "unit1"
    assert snap.incidents[incident_id].status is IncidentStatus.IN_PROGRESS
    assert snap.locked_edges == {}


async def test_assign_for_an_unknown_manifest_fails_closed_without_a_commit(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    await _manifest(env)
    before = env.graph.current().version
    result, _ = await env.approve(ASSIGN_MANIFEST, {"manifest_id": "MAN-9", "unit_id": "unit1"})
    assert not result.committed
    assert result.validation is not None and not result.validation.approved
    assert env.graph.current().version == before


# --- dispatch_unit: reservations and the Manifest_Route_Command (15.2, 14.10, 14.12) -----


async def test_dispatch_unit_route_replaces_reservations_and_records_the_last_route(
    make_env,
) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    result, action = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    assert result.validation is not None and result.validation.approved
    snap = env.graph.current()
    cid = action.command_ids[0]
    assert snap.units["unit1"].active_route is not None
    assert snap.units["unit1"].active_route.waypoints == ("A1", "A2", "B2", "C2", "D2")  # 3.10
    assert _reserved(snap).by_unit["unit1"] == {"A1_A2", "A2_B2", "B2_C2", "C2_D2"}
    assert _reserved(snap).last_route_command["unit1"] == cid


async def test_a_later_route_replaces_reservations_instead_of_adding_to_them(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    _, second = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "A2"})
    snap = env.graph.current()
    assert _reserved(snap).by_unit["unit1"] == {"A1_A2"}
    assert _reserved(snap).last_route_command["unit1"] == second.command_ids[0]


async def test_only_a_d2_route_of_the_custody_unit_sets_the_manifest_route_command(
    make_env,
) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    await _manifest(env)
    await _assign_unit1(env)
    await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "B2"})
    assert _manifests(env.graph.current()).manifests["MAN-1"].manifest_route_command is None

    _, first = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    assert (
        _manifests(env.graph.current()).manifests["MAN-1"].manifest_route_command
        == first.command_ids[0]
    )

    # 14.10: a later approved D2 route for the same custody replaces the record.
    _, second = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    assert (
        _manifests(env.graph.current()).manifests["MAN-1"].manifest_route_command
        == second.command_ids[0]
    )

    # A route for the other Loco to D2 does not touch the custody record.
    await env.approve("dispatch_unit", {"unit_id": "unit2", "destination": "D2"})
    assert (
        _manifests(env.graph.current()).manifests["MAN-1"].manifest_route_command
        == second.command_ids[0]
    )


async def test_custody_unit_already_at_d2_gets_the_single_waypoint_route(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(unit1_node="D2")
    await _manifest(env)
    await _assign_unit1(env)
    result, action = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    assert result.validation is not None and result.validation.approved
    snap = env.graph.current()
    assert action.commands[0].waypoints == ("D2",)  # type: ignore[union-attr]
    assert _reserved(snap).by_unit["unit1"] == frozenset()  # no Edges in a single-waypoint Route
    assert _manifests(snap).manifests["MAN-1"].manifest_route_command == action.command_ids[0]


# --- compensation of route approvals (6.6, 6.8, 15.10) -----------------------------------


async def test_publish_failure_restores_the_reservations_of_the_route_before_it(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _, first = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    _, second = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "A2"})
    await env.submit(CompensatePublishFailure(second.action_id))
    snap = env.graph.current()
    # The first Route may still be in progress, so its Edges stay reserved (safe side).
    assert _reserved(snap).by_unit["unit1"] == {"A1_A2", "A2_B2", "B2_C2", "C2_D2"}
    assert _reserved(snap).last_route_command["unit1"] == first.command_ids[0]


async def test_cmd_rejected_releases_reservations_only_for_the_last_route(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _, first = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    _, second = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "A2"})

    await env.submit(CompensateCmdRejected(unit_id="unit1", command_id=first.command_ids[0]))
    assert _reserved(env.graph.current()).by_unit["unit1"] == {"A1_A2"}  # superseded: no release

    await env.submit(CompensateCmdRejected(unit_id="unit1", command_id=second.command_ids[0]))
    assert _reserved(env.graph.current()).by_unit["unit1"] == frozenset()
    assert "unit1" not in _reserved(env.graph.current()).last_route_command


async def test_latch_refusal_releases_the_reservations_of_the_refused_route(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _, action = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    await env.submit(CompensateHaltLatched(action.action_id))
    snap = env.graph.current()
    assert _reserved(snap).by_unit["unit1"] == frozenset()  # 6.8: release
    assert "unit1" not in _reserved(snap).last_route_command


# --- handoff_manifest (14.4, 14.5, 14.11) -------------------------------------------------


async def test_handoff_moves_custody_dispatches_the_other_loco_and_logs_the_cause(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    await _manifest(env)
    await _assign_unit1(env)
    await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    await env.apply(ApplyUnitMessage(StatusOffline(unit_id="unit1", lwt=True), 10.0))  # type: ignore[arg-type]
    env.clock.advance(5.0)

    result, action = await env.approve(
        HANDOFF_MANIFEST, {"manifest_id": "MAN-1", "from_unit": "unit1", "to_unit": "unit2"}
    )
    assert result.validation is not None and result.validation.approved
    cid = action.command_ids[0]
    waypoints = action.commands[0].waypoints  # type: ignore[union-attr]
    assert waypoints[0] == "A4" and waypoints[-1] == "D2"
    assert "A1" not in waypoints  # 3.2: the offline Loco occupies A1 under rule 5.3

    snap = env.graph.current()
    manifest = _manifests(snap).manifests["MAN-1"]
    assert manifest.custody_unit == "unit2"
    assert manifest.manifest_route_command == cid  # 14.11: then set by the derived ROUTE
    (log,) = _manifests(snap).handoffs
    assert (log.manifest_id, log.from_unit, log.to_unit, log.cause) == (
        "MAN-1",
        "unit1",
        "unit2",
        "STATUS_OFFLINE",
    )
    assert log.at == 15.0 and log.command_id == cid
    assert _reserved(snap).by_unit["unit2"] == _edges_of(waypoints)
    assert _reserved(snap).by_unit["unit1"] == frozenset()  # 15.4: released when OFFLINE


@pytest.mark.parametrize(
    ("failure", "cause"),
    [
        ("offline", "STATUS_OFFLINE"),
        ("latched", "HALT_LATCHED"),
        ("faulted", "FAULT_OBSTACLE"),
        ("stale", "STALE"),
    ],
)
async def test_handoff_logs_the_condition_that_triggered_it(
    make_env, failure: str, cause: str
) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    await _manifest(env)
    await _assign_unit1(env)
    if failure == "offline":
        await env.apply(ApplyUnitMessage(StatusOffline(unit_id="unit1", lwt=True), 10.0))  # type: ignore[arg-type]
    elif failure == "latched":
        await env.apply(SetHaltLatch(unit_ids=("unit1",), session="op-1"))
    elif failure == "faulted":
        await env.apply(
            ApplyUnitMessage(
                FaultObstacle(
                    unit_id="unit1",  # type: ignore[arg-type]
                    seq=1,
                    ts_ms=1,
                    edge_id="B2_C2",  # type: ignore[arg-type]
                    node="B2",  # type: ignore[arg-type]
                    flight_level_ft=None,
                    cause="TOF_OBSTACLE",
                ),
                10.0,
            )
        )
    else:
        await env.apply(MarkStale(unit_id="unit1", observed_telemetry_at=None))  # type: ignore[arg-type]

    result, _ = await env.approve(
        HANDOFF_MANIFEST, {"manifest_id": "MAN-1", "from_unit": "unit1", "to_unit": "unit2"}
    )
    assert result.validation is not None and result.validation.approved
    (log,) = _manifests(env.graph.current()).handoffs
    assert log.cause == cause


async def test_publish_failure_rolls_back_custody_the_record_and_the_handoff_log(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    await _manifest(env)
    await _assign_unit1(env)
    _, route = await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    await env.apply(ApplyUnitMessage(StatusOffline(unit_id="unit1", lwt=True), 10.0))  # type: ignore[arg-type]
    _, handoff = await env.approve(
        HANDOFF_MANIFEST, {"manifest_id": "MAN-1", "from_unit": "unit1", "to_unit": "unit2"}
    )

    await env.submit(CompensatePublishFailure(handoff.action_id))
    snap = env.graph.current()
    manifest = _manifests(snap).manifests["MAN-1"]
    assert manifest.custody_unit == "unit1"
    assert manifest.manifest_route_command == route.command_ids[0]  # the record before the handoff
    assert _manifests(snap).handoffs == ()
    assert _reserved(snap).by_unit["unit2"] == frozenset()


# --- complete_dock_delivery (14.7) --------------------------------------------------------


@pytest.mark.parametrize(("elapsed", "sla"), [(90.0, "MET"), (120.0, "MET"), (120.5, "MISSED")])
async def test_complete_dock_delivery_records_elapsed_time_and_the_sla_result(
    make_env, elapsed: float, sla: str
) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    incident_id = await _manifest(env)  # created at 10 s
    await _assign_unit1(env)
    env.clock.advance(elapsed)

    result, action = await env.approve(COMPLETE_DOCK_DELIVERY, {"zone_id": "D2"})
    assert result.validation is not None and result.validation.approved
    snap = env.graph.current()
    manifest = _manifests(snap).manifests["MAN-1"]
    assert manifest.delivered and manifest.elapsed_s == elapsed and manifest.sla_result == sla
    assert snap.incidents[incident_id].status is IncidentStatus.COMPLETE
    assert action.commands == (SectorCommand(cmd="COMPLETE", sector="D2"),)


async def test_complete_without_an_undelivered_manifest_is_not_committed(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    result, _ = await env.approve(COMPLETE_DOCK_DELIVERY, {"zone_id": "D2"})
    assert not result.committed
    assert result.validation is not None and not result.validation.approved


# --- invariant: no app tool changes Locked_Edges except by locking (3.9) ----------------


async def test_app_tools_leave_locked_edges_unchanged(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    lock, _ = await env.approve("lock_corridor_edge", {"edge_id": "D3_D4"})
    assert lock.validation is not None and lock.validation.approved
    await _manifest(env)
    await _assign_unit1(env)
    await env.approve("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})
    await env.apply(ApplyUnitMessage(StatusOffline(unit_id="unit1", lwt=True), 10.0))  # type: ignore[arg-type]
    await env.approve(
        HANDOFF_MANIFEST, {"manifest_id": "MAN-1", "from_unit": "unit1", "to_unit": "unit2"}
    )
    snap = env.graph.current()
    assert snap.locked_edges == {"D3_D4": LockReason.LOCK_CORRIDOR}
