"""App 1 world-state extensions (task 18.1): Manifest creation, custody cleanup on Incident_Cancel,
and Reserved_Edges releases driven through the real World_State_Graph actor.

Requirements covered: 14.1 (Manifest per Incident), 15.3 (NODE_REACHED releases one Edge),
15.4 (FAULTED / OFFLINE / Stale release all), 15.8 (ROUTE_COMPLETE releases all), 15.10
(CMD_REJECTED for the last ROUTE releases all), 15.11 (HALTED releases all), 24.4 (Incident_Cancel
clears custody and the route command, leaves reservations), and the Locked_Edges invariant (no
release touches them).
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from pathlib import Path

import pytest
from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import (
    CmdRejected,
    FaultObstacle,
    Halted,
    NodeReached,
    RouteComplete,
    SectorAlert,
    StatusOffline,
)
from core_engine.plugin import resolve_plugin_class
from core_engine.settings import BoneyardSettings
from core_engine.world_state.graph import (
    ApplySectorAlert,
    ApplyUnitMessage,
    IncidentCancel,
    MarkStale,
    Mutation,
    Reset,
    WorldStateGraph,
)
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    LockReason,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    extension_models,
    initial_snapshot,
)
from pydantic import ValidationError
from yard_dispatcher.plugin import YardDispatcherPlugin
from yard_dispatcher.state import (
    MANIFESTS_KEY,
    RESERVED_KEY,
    Manifest,
    ManifestsExtension,
    ManifestsState,
    ReservedEdgesExtension,
    ReservedEdgesState,
    release_edge,
    with_new_manifest,
)

APP_ROOT = Path(__file__).resolve().parents[1]
EXTENSIONS = (ManifestsExtension(), ReservedEdgesExtension())
MODELS = extension_models(EXTENSIONS)
ROUTE_CMD = "r1-1"
OTHER_CMD = "r1-0"
COMMAND_IDS = frozenset({ROUTE_CMD, OTHER_CMD})


def _settings() -> BoneyardSettings:
    return BoneyardSettings.load({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"})


def _snapshot(
    *,
    unit1_node: str = "A1",
    reserved: dict[str, frozenset[str]] | None = None,
    last_route: dict[str, str] | None = None,
    manifests: ManifestsState | None = None,
    incidents: dict[str, Incident] | None = None,
    locked: dict[str, LockReason] | None = None,
) -> WorldSnapshot:
    snap = initial_snapshot(EXTENSIONS)
    units = dict(snap.units)
    units["unit1"] = UnitState(unit_id="unit1", node=unit1_node)  # type: ignore[arg-type]
    ext = dict(snap.ext)
    if reserved is not None or last_route is not None:
        ext[RESERVED_KEY] = ReservedEdgesState(
            by_unit={"unit1": frozenset(), "unit2": frozenset(), **(reserved or {})},
            last_route_command=last_route or {},
        )
    if manifests is not None:
        ext[MANIFESTS_KEY] = manifests
    return snap.model_copy(
        update={
            "units": units,
            "ext": ext,
            "incidents": incidents or {},
            "locked_edges": locked or {},
        }
    )


def _graph(snapshot: WorldSnapshot | None = None) -> WorldStateGraph:
    plugin = YardDispatcherPlugin(_settings())
    return WorldStateGraph(
        FakeClock(10.0),
        EXTENSIONS,
        initial=snapshot,
        event_handlers=plugin.event_handlers(),
        command_index=lambda: COMMAND_IDS,
    )


async def _apply(graph: WorldStateGraph, *muts: Mutation) -> WorldSnapshot:
    for m in muts:
        result = await graph.submit(m)
        assert result.ok, result
    return graph.current()


def _reserved(snap: WorldSnapshot) -> ReservedEdgesState:
    state = snap.ext[RESERVED_KEY]
    assert isinstance(state, ReservedEdgesState)
    return state


def _manifests(snap: WorldSnapshot) -> ManifestsState:
    state = snap.ext[MANIFESTS_KEY]
    assert isinstance(state, ManifestsState)
    return state


def _edges(snap: WorldSnapshot, unit: str) -> frozenset[str]:
    return frozenset(_reserved(snap).by_unit.get(unit, frozenset()))  # type: ignore[arg-type]


ROUTE_EDGES = frozenset({"A1_A2", "A2_B2", "B2_C2"})


def _route_snapshot(**kw: object) -> WorldSnapshot:
    return _snapshot(
        reserved={"unit1": ROUTE_EDGES, "unit2": frozenset({"C3_D3"})},
        last_route={"unit1": ROUTE_CMD},
        **kw,  # type: ignore[arg-type]
    )


# --- registration and state shape -------------------------------------------------------


def test_plugin_name_aliases_and_extension_keys() -> None:
    plugin = YardDispatcherPlugin(_settings())
    assert plugin.name == "Yard_Dispatcher"
    assert plugin.aliases() == {"unit1": "Loco-01", "unit2": "Loco-02"}
    assert [e.key for e in plugin.world_state_extensions()] == [MANIFESTS_KEY, RESERVED_KEY]
    assert [h.name for h in plugin.event_handlers()] == ["app1.create_manifest"]


def test_initial_snapshot_holds_empty_app1_state_and_round_trips() -> None:
    snap = initial_snapshot(EXTENSIONS)
    assert _manifests(snap) == ManifestsState()
    assert _reserved(snap) == ReservedEdgesState()
    assert _reserved(snap).by_unit == {"unit1": frozenset(), "unit2": frozenset()}
    restored = WorldSnapshot.from_json(snap.to_json(), MODELS)
    assert restored == snap


def test_entry_point_is_declared_and_resolves_to_the_plugin_class() -> None:
    data = tomllib.loads((APP_ROOT / "pyproject.toml").read_text())
    assert data["project"]["entry-points"]["boneyard.apps"]["app1"] == (
        "yard_dispatcher.plugin:YardDispatcherPlugin"
    )

    class _EP:
        name = "app1"

        def load(self) -> type:
            return YardDispatcherPlugin

    assert resolve_plugin_class("app1", [_EP()]) is YardDispatcherPlugin


# --- Manifests (14.1, 24.4) -------------------------------------------------------------


async def test_alert_creates_one_manifest_per_incident_with_class_from_trigger() -> None:
    graph = _graph()
    try:
        snap = await _apply(
            graph, ApplySectorAlert(SectorAlert(sector="D2", trigger="LONG", ts_ms=1), 10.0)
        )
        manifests = _manifests(snap)
        assert set(manifests.manifests) == {"MAN-1"}
        man = manifests.manifests["MAN-1"]
        assert man.cls == "HEAVY"
        assert man.sla_target_s == 120
        assert man.custody_unit is None
        assert man.manifest_route_command is None
        assert man.dock == "D2"
        assert man.incident_id in snap.incidents

        # 1.8: a duplicate alert while the Incident is open creates no second Manifest.
        snap = await _apply(
            graph, ApplySectorAlert(SectorAlert(sector="D2", trigger="SHORT", ts_ms=2), 11.0)
        )
        assert set(_manifests(snap).manifests) == {"MAN-1"}
    finally:
        await graph.aclose()


async def test_short_alert_creates_standard_manifest() -> None:
    graph = _graph()
    try:
        snap = await _apply(
            graph, ApplySectorAlert(SectorAlert(sector="D2", trigger="SHORT", ts_ms=1), 10.0)
        )
        assert _manifests(snap).manifests["MAN-1"].cls == "STANDARD"
    finally:
        await graph.aclose()


async def test_incident_cancel_clears_custody_and_route_command_but_keeps_reservations() -> None:
    incident = Incident(
        incident_id="INC-local-1",
        sector="D2",
        trigger="LONG",
        created_at=1.0,
        status=IncidentStatus.IN_PROGRESS,
    )
    manifest = Manifest(
        manifest_id="MAN-1",
        incident_id="INC-local-1",
        cls="HEAVY",
        custody_unit="unit1",
        manifest_route_command=ROUTE_CMD,
    )
    snap0 = _route_snapshot(
        manifests=ManifestsState(manifests={"MAN-1": manifest}, next_seq=2),
        incidents={"INC-local-1": incident},
    )
    graph = _graph(snap0)
    try:
        snap = await _apply(
            graph, IncidentCancel(incident_id="INC-local-1", reason="Dock blocked", session="op-1")
        )
        man = _manifests(snap).manifests["MAN-1"]
        assert man.cancelled is True
        assert man.custody_unit is None
        assert man.manifest_route_command is None
        assert snap.incidents["INC-local-1"].status is IncidentStatus.CANCELLED
        assert _reserved(snap) == _reserved(snap0)  # 24.4: reservations untouched
        assert snap.locked_edges == snap0.locked_edges
    finally:
        await graph.aclose()


def test_with_new_manifest_is_idempotent_per_incident() -> None:
    once = with_new_manifest(ManifestsState(), "INC-x-1", "SHORT")
    twice = with_new_manifest(once, "INC-x-1", "LONG")
    assert twice is once
    assert once.next_seq == 2
    assert once.manifests["MAN-1"].cls == "STANDARD"


def test_manifest_id_pattern_rejects_malformed_ids() -> None:
    with pytest.raises(ValidationError):
        Manifest(manifest_id="MAN-0x", incident_id="i", cls="STANDARD")


# --- Reserved_Edges (15.3, 15.4, 15.8, 15.10, 15.11) -------------------------------------


async def test_node_reached_releases_only_the_edge_to_the_reached_node() -> None:
    graph = _graph(_route_snapshot())
    try:
        snap = await _apply(
            graph, ApplyUnitMessage(NodeReached(unit_id="unit1", seq=1, ts_ms=1, node="A2"), 10.0)
        )
        assert _edges(snap, "unit1") == frozenset({"A2_B2", "B2_C2"})
        snap = await _apply(
            graph, ApplyUnitMessage(NodeReached(unit_id="unit1", seq=2, ts_ms=2, node="B2"), 11.0)
        )
        assert _edges(snap, "unit1") == frozenset({"B2_C2"})
        # 15.3 leaves the other Unit's reservations alone.
        assert _edges(snap, "unit2") == frozenset({"C3_D3"})
    finally:
        await graph.aclose()


async def test_route_complete_releases_all_remaining_edges() -> None:
    graph = _graph(_route_snapshot(unit1_node="B2"))
    try:
        snap = await _apply(
            graph,
            ApplyUnitMessage(
                RouteComplete(unit_id="unit1", seq=1, ts_ms=1, command_id=ROUTE_CMD, node="C2"),
                10.0,
            ),
        )
        assert _edges(snap, "unit1") == frozenset()
        assert _edges(snap, "unit2") == frozenset({"C3_D3"})
    finally:
        await graph.aclose()


async def test_fault_obstacle_releases_all_and_keeps_the_lock() -> None:
    graph = _graph(_route_snapshot(unit1_node="B2"))
    try:
        snap = await _apply(
            graph,
            ApplyUnitMessage(
                FaultObstacle(
                    unit_id="unit1",
                    seq=1,
                    ts_ms=1,
                    edge_id="B2_C2",
                    node="B2",
                    flight_level_ft=None,
                    cause="TOF_OBSTACLE",
                ),
                10.0,
            ),
        )
        assert snap.units["unit1"].status is UnitStatus.FAULTED
        assert _edges(snap, "unit1") == frozenset()
        assert snap.locked_edges == {"B2_C2": LockReason.FAULT_OBSTACLE}
        assert _edges(snap, "unit2") == frozenset({"C3_D3"})
    finally:
        await graph.aclose()


async def test_status_offline_releases_all() -> None:
    graph = _graph(_route_snapshot())
    try:
        snap = await _apply(graph, ApplyUnitMessage(StatusOffline(unit_id="unit1", lwt=True), 10.0))
        assert snap.units["unit1"].status is UnitStatus.OFFLINE
        assert _edges(snap, "unit1") == frozenset()
    finally:
        await graph.aclose()


async def test_stale_releases_all_and_keeps_unit_status() -> None:
    graph = _graph(_route_snapshot())
    try:
        before = graph.current().units["unit1"].status
        snap = await _apply(graph, MarkStale("unit1", None))
        assert snap.units["unit1"].stale is True
        assert snap.units["unit1"].status is before  # 1.4: Unit_Status unchanged
        assert _edges(snap, "unit1") == frozenset()
    finally:
        await graph.aclose()


async def test_halted_releases_all_and_leaves_locks_unchanged() -> None:
    locked = {"C4_D4": LockReason.LOCK_CORRIDOR}
    graph = _graph(_route_snapshot(locked=locked))
    try:
        snap = await _apply(
            graph,
            ApplyUnitMessage(
                Halted(
                    unit_id="unit1",
                    seq=1,
                    ts_ms=1,
                    command_id=OTHER_CMD,
                    node="A2",
                    edge_id="",
                    flight_level_ft=None,
                ),
                10.0,
            ),
        )
        assert snap.units["unit1"].status is UnitStatus.IDLE
        assert _edges(snap, "unit1") == frozenset()
        assert snap.locked_edges == locked
    finally:
        await graph.aclose()


async def test_cmd_rejected_for_last_route_releases_all() -> None:
    graph = _graph(_route_snapshot())
    try:
        snap = await _apply(
            graph,
            ApplyUnitMessage(
                CmdRejected(unit_id="unit1", seq=1, ts_ms=1, command_id=ROUTE_CMD, reason="BUSY"),
                10.0,
            ),
        )
        assert _edges(snap, "unit1") == frozenset()
    finally:
        await graph.aclose()


async def test_cmd_rejected_for_an_older_command_keeps_reservations() -> None:
    graph = _graph(_route_snapshot())
    try:
        snap = await _apply(
            graph,
            ApplyUnitMessage(
                CmdRejected(unit_id="unit1", seq=1, ts_ms=1, command_id=OTHER_CMD, reason="BUSY"),
                10.0,
            ),
        )
        assert _edges(snap, "unit1") == ROUTE_EDGES
    finally:
        await graph.aclose()


def test_release_edge_returns_the_same_state_when_edge_is_not_reserved() -> None:
    state = ReservedEdgesState(by_unit={"unit1": frozenset({"A1_A2"}), "unit2": frozenset()})
    assert release_edge(state, "unit1", "B2_C2") is state


# --- reset ------------------------------------------------------------------------------


async def test_reset_restores_initial_app1_state() -> None:
    manifests = with_new_manifest(ManifestsState(), "INC-local-1", "LONG")
    graph = _graph(_route_snapshot(manifests=manifests))
    try:
        snap = await _apply(graph, Reset())
        assert _manifests(snap) == ManifestsState()
        assert _reserved(snap) == ReservedEdgesState()
        assert snap.incidents == {}
    finally:
        await graph.aclose()


def test_extension_keys_are_app1_namespaced() -> None:
    keys: Iterable[str] = [e.key for e in EXTENSIONS]
    assert all(k.startswith("app1.") for k in keys)
