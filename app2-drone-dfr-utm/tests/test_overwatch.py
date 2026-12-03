"""Overwatch accumulation and completion (task 21.4; Requirements 18.5-18.8, 18.11, 19.5, 24.5).

Every test runs on the real WorldStateGraph actor. Time comes from a FakeClock that the test
advances, and each tick is an `AppTick(OVERWATCH_KEY, now)` mutation, the same mutation the core
ticker submits. Unit states change through real telemetry messages, and the handoff uses the real
`handoff_overwatch_station` effect. The gate approves everything, because the UTM_Gate is tested
separately, so these tests cover only the tick behaviour.

Tick period: 0.25 s. Tick times in the tests are 10.0 (the seeded state), then 10.25, 10.5, ...
The first tick that sees a station has no earlier tick to measure from, so it adds no time.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from boneyard_testkit.broker import InMemoryBroker, PublishedRecord
from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import StatusOffline, Telemetry
from core_engine.actions.builtins import builtin_tools as core_builtin_tools
from core_engine.actions.builtins import system_actions as core_system_actions
from core_engine.actions.models import ProposedAction, ReasonCode, ValidationResult
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import ToolRegistry
from core_engine.operator.incidents import IncidentHandlers
from core_engine.plugin import Ticker
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.settings import BoneyardSettings
from core_engine.system_actions import SystemActionScheduler
from core_engine.world_state.graph import (
    ApplyApprovedAction,
    ApplyUnitMessage,
    AppTick,
    IncidentCancel,
    WorldStateGraph,
)
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    initial_snapshot,
)
from drone_dfr_utm.overwatch import (
    OVERWATCH_TICK_S,
    OverwatchAccumulation,
    overwatch_established,
    overwatch_ticker,
)
from drone_dfr_utm.gate import UTMAirspacePolicyGate
from drone_dfr_utm.plugin import DroneDfrUtmPlugin
from drone_dfr_utm.state import (
    OVERWATCH_KEY,
    ApprovalEffectsExtension,
    FlightPlansExtension,
    IncidentClass,
    OverwatchState,
    OverwatchStation,
    TfrExtension,
    overwatch_of,
)
from drone_dfr_utm.tools import (
    HANDOFF_OVERWATCH_STATION,
    HandoffOverwatchStationArgs,
    domain_tools,
)

INC = "INC-local-1"
TICK = 0.25
START = 10.0
LONG_DURATION = 100.0  # longer than any test runs, so completion never interferes


class _ApproveAll:
    """Approves every action. The UTM_Gate is tested in test_utm_gate.py."""

    def validate_action(
        self, action: ProposedAction, world_state: WorldSnapshot
    ) -> ValidationResult:
        return ValidationResult(
            approved=True,
            reason_code=ReasonCode.APPROVED,
            message="approved by the test gate",
            action_id=action.action_id,
            action_digest=action.digest(),
        )


def _settings(**extra: str) -> BoneyardSettings:
    env = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app2"}
    env.update({f"BONEYARD_{k}": v for k, v in extra.items()})
    return BoneyardSettings.load(env)


def _extensions(duration_s: float) -> tuple[object, ...]:
    return (
        FlightPlansExtension(),
        TfrExtension(),
        OverwatchAccumulation(duration_s),
        ApprovalEffectsExtension(),
    )


def _unit(
    unit_id: str,
    node: str,
    *,
    status: UnitStatus = UnitStatus.IDLE,
    fl: int | None = 150,
    edge: str | None = None,
) -> UnitState:
    return UnitState(
        unit_id=unit_id,  # type: ignore[arg-type]
        node=node,  # type: ignore[arg-type]
        edge=edge,  # type: ignore[arg-type]
        status=status,
        flight_level_ft=fl,
    )


def _seeded(
    *,
    units: Mapping[str, UnitState],
    status: IncidentStatus = IncidentStatus.IN_PROGRESS,
    assigned: str | None = "unit1",
    duration_s: float = LONG_DURATION,
) -> WorldSnapshot:
    """A snapshot with one Incident whose station is assigned to `assigned`."""
    extensions = _extensions(duration_s)
    snap = initial_snapshot(extensions)  # type: ignore[arg-type]
    station = OverwatchStation(
        incident_id=INC, incident_class=IncidentClass.CAD_911, assigned_unit=assigned
    )
    ext = dict(snap.ext)
    ext[OVERWATCH_KEY] = OverwatchState(stations={INC: station})
    incident = Incident(
        incident_id=INC, sector="D2", trigger="SHORT", created_at=START, status=status
    )
    all_units = dict(snap.units)
    all_units.update(units)
    return snap.model_copy(
        update={"units": all_units, "ext": ext, "incidents": {INC: incident}}
    )


@asynccontextmanager
async def _world(
    snapshot: WorldSnapshot, duration_s: float = LONG_DURATION
) -> AsyncIterator[tuple[WorldStateGraph, FakeClock]]:
    """A real graph on a FakeClock that starts at the seeded time."""
    clock = FakeClock(START)
    graph = WorldStateGraph(
        clock,
        _extensions(duration_s),  # type: ignore[arg-type]
        initial=snapshot,
        command_index=lambda: frozenset(),
        tools=ToolRegistry(domain_tools()),
    )
    try:
        yield graph, clock
    finally:
        await graph.aclose()


async def _tick(graph: WorldStateGraph, clock: FakeClock, seconds: float = TICK):
    """Advance the FakeClock and submit one overwatch tick at the new time."""
    clock.advance(seconds)
    result = await graph.submit(AppTick(OVERWATCH_KEY, clock.now()))
    assert result.ok, result.error
    return result


async def _ticks(graph: WorldStateGraph, clock: FakeClock, count: int) -> None:
    for _ in range(count):
        await _tick(graph, clock)


async def _telemetry(
    graph: WorldStateGraph,
    clock: FakeClock,
    *,
    seq: int,
    unit_id: str = "unit1",
    node: str = "D2",
    status: str = "IDLE",
    fl: int | None = 150,
) -> None:
    msg = Telemetry(
        unit_id=unit_id,  # type: ignore[arg-type]
        seq=seq,
        ts_ms=seq,
        node=node,  # type: ignore[arg-type]
        edge_id="",
        status=status,  # type: ignore[arg-type]
        battery_pct=90,
        flight_level_ft=fl,
    )
    result = await graph.submit(ApplyUnitMessage(msg, clock.now()))  # type: ignore[arg-type]
    assert result.ok, result.error


def _station(snapshot: WorldSnapshot) -> OverwatchStation:
    return overwatch_of(snapshot).stations[INC]


def _incident(snapshot: WorldSnapshot) -> Incident:
    return snapshot.incidents[INC]


def _established_unit1() -> WorldSnapshot:
    return _seeded(units={"unit1": _unit("unit1", "D2")})


# --- the ticker and its key ---------------------------------------------------------


def test_ticker_runs_every_250_ms_under_the_overwatch_key() -> None:
    assert OVERWATCH_TICK_S == 0.25
    assert overwatch_ticker() == Ticker(key=OVERWATCH_KEY, period_s=0.25)


def test_plugin_registers_the_duration_and_the_ticker() -> None:
    plugin = DroneDfrUtmPlugin(_settings(OVERWATCH_DURATION_S="7"))
    accumulation = [
        e for e in plugin.world_state_extensions() if isinstance(e, OverwatchAccumulation)
    ]
    assert len(accumulation) == 1
    assert accumulation[0].duration_s == 7.0
    assert plugin.tickers() == (Ticker(key=OVERWATCH_KEY, period_s=0.25),)


def test_non_positive_duration_is_refused() -> None:
    with pytest.raises(ValueError, match="Overwatch_Duration"):
        OverwatchAccumulation(0.0)


# --- Overwatch_Established --------------------------------------------------------------


@pytest.mark.parametrize("fl", [150, 300])
def test_idle_unit_over_the_sector_node_at_a_station_level_is_established(fl: int) -> None:
    assert overwatch_established(_unit("unit1", "D2", fl=fl), "D2")


@pytest.mark.parametrize(
    "unit",
    [
        _unit("unit1", "D2", fl=None),  # ground Unit
        _unit("unit1", "D2", fl=200),  # not a station level
        _unit("unit1", "C2", fl=150),  # not over the Sector Node
        _unit("unit1", "D2", fl=150, edge="C2_D2"),  # on an Edge
        _unit("unit1", "D2", status=UnitStatus.MOVING, fl=150),
        _unit("unit1", "D2", status=UnitStatus.FAULTED, fl=150),
    ],
)
def test_other_states_are_not_established(unit: UnitState) -> None:
    assert not overwatch_established(unit, "D2")


def test_no_assigned_unit_is_not_established() -> None:
    assert not overwatch_established(None, "D2")


# --- accumulation -----------------------------------------------------------------------


async def test_accumulates_clock_time_while_established() -> None:
    async with _world(_established_unit1()) as (graph, clock):
        await _tick(graph, clock)  # first tick: no earlier tick to measure from
        assert _station(graph.current()).accumulated_s == 0.0
        await _ticks(graph, clock, 8)  # 8 x 0.25 s
        station = _station(graph.current())
        assert station.accumulated_s == pytest.approx(2.0)
        assert station.accumulating is True
        assert station.last_tick_at == pytest.approx(START + 9 * TICK)


async def test_stopwatch_starts_at_the_first_established_tick() -> None:
    async with _world(_established_unit1()) as (graph, clock):
        await _tick(graph, clock)
        assert _station(graph.current()).first_established_at == pytest.approx(START + TICK)
        await _ticks(graph, clock, 4)
        assert _station(graph.current()).first_established_at == pytest.approx(START + TICK)


async def test_station_at_flight_level_300_also_accumulates() -> None:
    snap = _seeded(units={"unit1": _unit("unit1", "D2", fl=300)})
    async with _world(snap) as (graph, clock):
        await _tick(graph, clock)
        await _ticks(graph, clock, 4)
        assert _station(graph.current()).accumulated_s == pytest.approx(1.0)


async def test_unassigned_station_accumulates_nothing() -> None:
    snap = _seeded(units={"unit1": _unit("unit1", "D2")}, assigned=None)
    async with _world(snap) as (graph, clock):
        await _ticks(graph, clock, 5)
        station = _station(graph.current())
        assert station.accumulated_s == 0.0
        assert station.first_established_at is None


# --- pause and resume -------------------------------------------------------------------


async def test_pause_adds_nothing_and_resume_does_not_count_the_pause() -> None:
    async with _world(_established_unit1()) as (graph, clock):
        await _ticks(graph, clock, 4)  # first tick + 3 adds
        assert _station(graph.current()).accumulated_s == pytest.approx(0.75)

        # Unit moves away: MOVING at the Sector Node is not Overwatch_Established.
        await _telemetry(graph, clock, seq=1, status="MOVING")
        await _ticks(graph, clock, 4)  # one second paused
        assert _station(graph.current()).accumulated_s == pytest.approx(0.75)

        # Back to IDLE: only the time since the last tick counts, not the paused second.
        await _telemetry(graph, clock, seq=2, status="IDLE")
        await _tick(graph, clock)
        assert _station(graph.current()).accumulated_s == pytest.approx(1.0)


async def test_leaving_the_sector_pauses_accumulation() -> None:
    async with _world(_established_unit1()) as (graph, clock):
        await _ticks(graph, clock, 3)
        await _telemetry(graph, clock, seq=1, node="C2")
        await _ticks(graph, clock, 4)
        assert _station(graph.current()).accumulated_s == pytest.approx(0.5)


# --- failure and handoff ----------------------------------------------------------------


async def _handoff(graph: WorldStateGraph, relief: str, action_id: str) -> WorldSnapshot:
    args = HandoffOverwatchStationArgs(sector_id="D2", outgoing_unit="unit1", relief_unit=relief)  # type: ignore[arg-type]
    action = ProposedAction(
        action_id=action_id,
        tool=HANDOFF_OVERWATCH_STATION,
        args={"sector_id": "D2", "outgoing_unit": "unit1", "relief_unit": relief},
        parsed_args=args,
        incident_id=INC,
    )
    result = await graph.submit(ApplyApprovedAction(proposed=action, gate=_ApproveAll()))  # type: ignore[arg-type]
    assert result.ok and result.validation is not None and result.validation.approved, result
    return result.snapshot


async def test_faulted_unit_pauses_keeps_its_assignment_then_handoff_resumes() -> None:
    snap = _seeded(units={"unit1": _unit("unit1", "D2"), "unit2": _unit("unit2", "D2", fl=300)})
    async with _world(snap) as (graph, clock):
        await _ticks(graph, clock, 5)  # 1.0 s accumulated with unit1
        assert _station(graph.current()).accumulated_s == pytest.approx(1.0)

        await _telemetry(graph, clock, seq=1, status="FAULTED")
        await _ticks(graph, clock, 4)
        station = _station(graph.current())
        assert station.accumulated_s == pytest.approx(1.0)  # paused
        assert station.assigned_unit == "unit1"  # 18.11: the assignment is kept
        assert _incident(graph.current()).status is IncidentStatus.IN_PROGRESS

        # Planned failover to the relief Unit (18.5): the total is kept, not reset.
        after = await _handoff(graph, "unit2", "handoff-1")
        assert _station(after).assigned_unit == "unit2"
        assert _station(after).accumulated_s == pytest.approx(1.0)

        await _ticks(graph, clock, 4)  # the relief is established at the Sector Node
        assert _station(graph.current()).accumulated_s == pytest.approx(2.0)


async def test_offline_unit_pauses_accumulation() -> None:
    async with _world(_established_unit1()) as (graph, clock):
        await _ticks(graph, clock, 3)
        # STATUS_OFFLINE (Last Will): the unit's status becomes OFFLINE in the core.
        result = await graph.submit(
            ApplyUnitMessage(StatusOffline(unit_id="unit1", lwt=True), clock.now())  # type: ignore[arg-type]
        )
        assert result.ok, result.error
        await _ticks(graph, clock, 4)
        assert _station(graph.current()).accumulated_s == pytest.approx(0.5)


# --- completion -------------------------------------------------------------------------


async def test_completes_when_accumulated_time_reaches_the_configured_duration() -> None:
    async with _world(_established_unit1(), duration_s=1.0) as (graph, clock):
        await _tick(graph, clock)  # first tick, 0 s
        for _ in range(3):  # 0.25, 0.5, 0.75 s
            await _tick(graph, clock)
        before = _station(graph.current())
        assert before.accumulated_s == pytest.approx(0.75)
        assert _incident(graph.current()).status is IncidentStatus.IN_PROGRESS

        result = await _tick(graph, clock)  # reaches 1.0 s
        snap = graph.current()
        station = _station(snap)
        assert _incident(snap).status is IncidentStatus.COMPLETE
        assert station.accumulated_s == pytest.approx(1.0)
        assert station.assigned_unit is None  # the assignment is removed (18.8)
        assert station.accumulating is False
        assert station.completed_at == pytest.approx(START + 5 * TICK)
        assert any(log.event == "OVERWATCH_COMPLETE" for log in result.logs)


async def test_completion_is_final_and_later_ticks_change_nothing() -> None:
    async with _world(_established_unit1(), duration_s=1.0) as (graph, clock):
        await _ticks(graph, clock, 6)
        done = graph.current()
        assert _incident(done).status is IncidentStatus.COMPLETE
        await _ticks(graph, clock, 4)
        after = graph.current()
        assert _incident(after).status is IncidentStatus.COMPLETE
        assert _station(after).accumulated_s == _station(done).accumulated_s
        assert _station(after).completed_at == _station(done).completed_at


@pytest.mark.parametrize(
    "status",
    [IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT, IncidentStatus.WAITING_FOR_UNIT],
)
async def test_completion_applies_whatever_the_incident_status(status: IncidentStatus) -> None:
    snap = _seeded(units={"unit1": _unit("unit1", "D2")}, status=status)
    async with _world(snap, duration_s=1.0) as (graph, clock):
        await _ticks(graph, clock, 6)
        assert _incident(graph.current()).status is IncidentStatus.COMPLETE  # 18.8


async def test_cancelled_incident_never_accumulates_or_completes() -> None:
    async with _world(_established_unit1(), duration_s=1.0) as (graph, clock):
        await _ticks(graph, clock, 2)  # 0.25 s
        result = await graph.submit(IncidentCancel(INC, "dock blocked", "operator-1"))  # type: ignore[arg-type]
        assert result.ok, result.error
        cancelled = graph.current()
        assert _incident(cancelled).status is IncidentStatus.CANCELLED
        assert _station(cancelled).assigned_unit is None  # 24.5
        assert _station(cancelled).accumulating is False

        await _ticks(graph, clock, 8)
        after = graph.current()
        assert _incident(after).status is IncidentStatus.CANCELLED
        assert _station(after).accumulated_s == _station(cancelled).accumulated_s
        assert _station(after).completed_at is None


async def test_station_without_a_matching_incident_is_ignored() -> None:
    snap = _seeded(units={"unit1": _unit("unit1", "D2")})
    snap = snap.model_copy(update={"incidents": {}})  # the Incident was reset away
    async with _world(snap, duration_s=1.0) as (graph, clock):
        result = await _tick(graph, clock)
        assert result.ok
        assert _station(graph.current()).accumulated_s == 0.0


# --- the wayside COMPLETE through the gate and publisher (SECTOR_COMPLETE) -------------------
#
# Overwatch completion raises SECTOR_COMPLETE in the same transaction. The SystemActionScheduler
# then submits `__sector_complete__` through the real UTM gate and the Command_Publisher, which
# publishes to the InMemoryBroker. No LLM, no network, no devices.

SECTOR_PREFIX = "fleet/sectors/"  # not a full command topic literal (Boundary_Check APP_MQTT)


def _sector_records(broker: InMemoryBroker) -> list[PublishedRecord]:
    return [r for r in broker.published if r.topic.startswith(SECTOR_PREFIX)]


@dataclass
class _SectorRig:
    clock: FakeClock
    graph: WorldStateGraph
    broker: InMemoryBroker
    handlers: IncidentHandlers

    def sector_commands(self) -> list[dict[str, object]]:
        return [json.loads(r.payload) for r in _sector_records(self.broker)]


@asynccontextmanager
async def _sector_rig(snapshot: WorldSnapshot, duration_s: float) -> AsyncIterator[_SectorRig]:
    """The real App 2 gate, scheduler, and publisher over a real graph and the in-memory broker."""
    clock = FakeClock(START)
    registry = ToolRegistry((*core_builtin_tools(), *core_system_actions(), *domain_tools()))
    holder: dict[str, CommandPublisher] = {}
    graph = WorldStateGraph(
        clock,
        _extensions(duration_s),  # type: ignore[arg-type]
        run_id="r1",
        initial=snapshot,
        command_index=lambda: holder["publisher"].known_command_ids(),
        tools=registry,
    )
    broker = InMemoryBroker()
    transport = broker.client()
    await transport.connect("boneyard-core")
    publisher = CommandPublisher(transport, graph)
    holder["publisher"] = publisher
    gate = UTMAirspacePolicyGate(clock=clock, registry=registry)
    scheduler = SystemActionScheduler(graph, ActionResolver(registry, run_id="r1"), gate, publisher)
    handlers = IncidentHandlers(graph, clock, system_actions=scheduler)
    graph.start()
    scheduler.start()
    try:
        yield _SectorRig(clock, graph, broker, handlers)
    finally:
        await scheduler.aclose()
        await graph.aclose()


async def _let_publish(rig: _SectorRig, expected: int) -> None:
    """Run the loop until `expected` sector commands are published, then give any extra
    command time to appear so a duplicate would be seen."""
    for _ in range(5000):
        if len(rig.sector_commands()) >= expected:
            break
        await asyncio.sleep(0)
    for _ in range(200):
        await asyncio.sleep(0)


async def test_overwatch_completion_publishes_exactly_one_d2_complete() -> None:
    snap = _seeded(units={"unit1": _unit("unit1", "D2")})
    async with _sector_rig(snap, duration_s=1.0) as rig:
        await _ticks(rig.graph, rig.clock, 6)  # reaches 1.0 s on the fifth tick, then no change
        await _let_publish(rig, 1)

        assert _incident(rig.graph.current()).status is IncidentStatus.COMPLETE
        commands = rig.sector_commands()
        assert len(commands) == 1
        assert commands[0]["cmd"] == "COMPLETE" and commands[0]["sector"] == "D2"
        (record,) = _sector_records(rig.broker)
        assert record.topic.split("/") == ["fleet", "sectors", "D2", "cmd"]


@pytest.mark.parametrize(
    "status",
    [IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT, IncidentStatus.IN_PROGRESS],
)
async def test_completion_sends_the_wayside_command_whatever_the_status(
    status: IncidentStatus,
) -> None:
    snap = _seeded(units={"unit1": _unit("unit1", "D2")}, status=status)
    async with _sector_rig(snap, duration_s=1.0) as rig:
        await _ticks(rig.graph, rig.clock, 6)
        await _let_publish(rig, 1)
        assert _incident(rig.graph.current()).status is IncidentStatus.COMPLETE
        assert [c["cmd"] for c in rig.sector_commands()] == ["COMPLETE"]


async def test_cancel_sends_one_complete_and_stops_accumulation_so_no_second_one() -> None:
    """Incident_Cancel keeps its own COMPLETE (24.6). The station stops accumulating, so the
    overwatch completion cannot send a second one afterwards."""
    snap = _seeded(units={"unit1": _unit("unit1", "D2")})
    async with _sector_rig(snap, duration_s=1.0) as rig:
        await _ticks(rig.graph, rig.clock, 2)
        outcome = await rig.handlers.cancel(INC, "dock blocked by maintenance", "operator-1")
        assert outcome.accepted
        await _let_publish(rig, 1)

        await _ticks(rig.graph, rig.clock, 12)  # well past the 1.0 s Overwatch_Duration
        await _let_publish(rig, 1)
        assert _incident(rig.graph.current()).status is IncidentStatus.CANCELLED
        assert [c["cmd"] for c in rig.sector_commands()] == ["COMPLETE"]


async def test_cancel_after_overwatch_completion_is_refused_and_sends_nothing_more() -> None:
    snap = _seeded(units={"unit1": _unit("unit1", "D2")})
    async with _sector_rig(snap, duration_s=1.0) as rig:
        await _ticks(rig.graph, rig.clock, 6)
        await _let_publish(rig, 1)

        outcome = await rig.handlers.cancel(INC, "too late", "operator-1")
        assert not outcome.accepted  # COMPLETE is terminal (1.13)
        await _let_publish(rig, 1)
        assert _incident(rig.graph.current()).status is IncidentStatus.COMPLETE
        assert [c["cmd"] for c in rig.sector_commands()] == ["COMPLETE"]
