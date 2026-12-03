"""Reset sequence floor and ingress drain (task 28.2, Requirements 33.2 and 33.3).

Example tests only. The property over interleaved pre-reset deliveries is task 28.4. No test
here opens a network connection: the Core_Engine side uses `EmbeddedBroker`, and the Unit side
publishes through its own `EmbeddedTransport`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scenario import ScenarioHarness
from contracts.codec import MessageCodec
from contracts.messages import FaultObstacle, Telemetry
from core_engine.mqtt.embedded import EmbeddedBroker, EmbeddedTransport
from core_engine.mqtt.transport import LastWill, ReceivedMessage, SubscribeOnlyTransport
from core_engine.operator.controls import ControlService
from core_engine.scenarios.actions import Reset as ResetAction
from core_engine.world_state.graph import (
    ApplyUnitMessage,
    Reset,
    WorldStateGraph,
)
from core_engine.world_state.ingress import MqttIngress
from core_engine.world_state.models import UnitStatus

CODEC = MessageCodec()
TELEMETRY_TOPIC = "fleet/units/unit1/telemetry"
EVENT_TOPIC = "fleet/units/unit1/event"


def _tel(seq: int, unit: str = "unit1", node: str = "A2") -> Telemetry:
    return Telemetry(
        unit_id=unit,
        seq=seq,
        ts_ms=seq,
        node=node,
        edge_id="",
        status="IDLE",
        battery_pct=90,
        flight_level_ft=None,
    )


async def _connect(
    broker: EmbeddedBroker, client_id: str, will: LastWill | None = None
) -> EmbeddedTransport:
    transport = broker.client()
    await transport.connect(client_id, will)
    return transport


def _discard_reasons(result) -> list[str]:  # type: ignore[no-untyped-def]
    return [
        entry.fields.get("reason")
        for entry in result.logs
        if entry.event == "MESSAGE_DISCARDED"
    ]


async def _unit_last_seq(graph: WorldStateGraph, unit_id: str) -> int | None:
    return graph.current().units[unit_id].last_seq  # type: ignore[index]


# --- Reset(seq_floor) ---------------------------------------------------------


async def test_floor_discards_messages_at_or_below_it_and_applies_the_next() -> None:
    graph = WorldStateGraph(FakeClock(100.0))
    graph.start()
    try:
        for seq in range(1, 11):  # the unit published up to sequence 10 before the reset
            await graph.submit(ApplyUnitMessage(_tel(seq, node="B2"), 100.0))
        assert await _unit_last_seq(graph, "unit1") == 10

        reset = await graph.submit(Reset(seq_floor={"unit1": 10}))
        assert reset.ok and reset.committed
        assert await _unit_last_seq(graph, "unit1") == 10

        for stale in (9, 10):
            before = graph.current()
            result = await graph.submit(ApplyUnitMessage(_tel(stale), 101.0))
            assert not result.committed
            assert result.snapshot is before, "a discarded message must not change the snapshot"
            assert _discard_reasons(result) == ["STALE_SEQ"], f"seq {stale} must be discarded"

        fresh = await graph.submit(ApplyUnitMessage(_tel(11), 102.0))
        assert fresh.committed
        assert await _unit_last_seq(graph, "unit1") == 11
    finally:
        await graph.aclose()


async def test_floor_leaves_unlisted_units_at_none() -> None:
    graph = WorldStateGraph(FakeClock(100.0))
    graph.start()
    try:
        await graph.submit(ApplyUnitMessage(_tel(7, unit="unit2", node="A4"), 100.0))
        await graph.submit(Reset(seq_floor={"unit1": 10}))

        assert await _unit_last_seq(graph, "unit1") == 10
        assert await _unit_last_seq(graph, "unit2") is None

        low = await graph.submit(ApplyUnitMessage(_tel(1, unit="unit2", node="A4"), 101.0))
        assert low.committed, "a Unit without a floor accepts any sequence after a reset"
        assert await _unit_last_seq(graph, "unit2") == 1
    finally:
        await graph.aclose()


async def test_plain_reset_keeps_accepting_any_sequence() -> None:
    graph = WorldStateGraph(FakeClock(100.0))
    graph.start()
    try:
        await graph.submit(ApplyUnitMessage(_tel(50), 100.0))
        assert await _unit_last_seq(graph, "unit1") == 50

        reset = await graph.submit(Reset())
        assert reset.ok and reset.committed
        assert await _unit_last_seq(graph, "unit1") is None
        assert await _unit_last_seq(graph, "unit2") is None

        for seq in (1, 50):  # any sequence, including one below and one equal to the old last_seq
            result = await graph.submit(ApplyUnitMessage(_tel(seq), 101.0))
            assert result.committed, f"seq {seq} must be accepted after a plain reset"
    finally:
        await graph.aclose()


async def test_invalid_floor_refuses_the_reset_and_changes_nothing() -> None:
    graph = WorldStateGraph(FakeClock(100.0))
    graph.start()
    try:
        await graph.submit(ApplyUnitMessage(_tel(4), 100.0))
        before = graph.current()
        resets_before = graph.reset_count

        unknown = await graph.submit(Reset(seq_floor={"unit9": 3}))
        assert not unknown.ok and "unit9" in (unknown.error or "")
        negative = await graph.submit(Reset(seq_floor={"unit1": -1}))
        assert not negative.ok and "unit1" in (negative.error or "")
        boolean = await graph.submit(Reset(seq_floor={"unit1": True}))  # type: ignore[dict-item]
        assert not boolean.ok

        assert graph.current() is before, "a refused reset must commit nothing"
        assert graph.reset_count == resets_before
        assert await _unit_last_seq(graph, "unit1") == 4
    finally:
        await graph.aclose()


# --- SubscribeOnlyTransport.pending_count -------------------------------------


async def test_subscribe_only_view_forwards_pending_count_of_an_embedded_transport() -> None:
    broker = EmbeddedBroker()
    core = await _connect(broker, "boneyard-core")
    device = await _connect(broker, "sim-unit1")
    await core.subscribe("fleet/units/+/telemetry", 0)
    view = SubscribeOnlyTransport(core)

    assert view.pending_count() == 0
    await device.publish(TELEMETRY_TOPIC, b"t", 0)
    assert view.pending_count() == core.pending_count() == 1


class _NoPendingTransport:
    """A transport with no pending_count(), like an external Broker client."""

    is_connected = True

    async def subscribe(self, topic_filter: str, qos: int = 1) -> None:
        return None

    async def messages(self) -> AsyncIterator[ReceivedMessage]:
        return
        yield  # pragma: no cover - makes this an async generator

    async def wait_disconnected(self) -> None:
        return None


async def test_subscribe_only_view_hides_pending_count_when_the_inner_has_none() -> None:
    view = SubscribeOnlyTransport(_NoPendingTransport())  # type: ignore[arg-type]

    assert getattr(view, "pending_count", None) is None
    assert not hasattr(view, "pending_count")


# --- MqttIngress.drain --------------------------------------------------------


async def _ingress_with_core(
    broker: EmbeddedBroker, sink
) -> tuple[MqttIngress, EmbeddedTransport, FakeClock]:  # type: ignore[no-untyped-def]
    core = await _connect(broker, "boneyard-core")
    clock = FakeClock(100.0)
    ingress = MqttIngress(SubscribeOnlyTransport(core), CODEC, sink, clock)  # type: ignore[arg-type]
    await ingress.subscribe()
    return ingress, core, clock


async def test_drain_returns_true_after_queued_messages_are_applied() -> None:
    broker = EmbeddedBroker()
    graph = WorldStateGraph(FakeClock(100.0))
    graph.start()
    ingress, core, _ = await _ingress_with_core(broker, graph.ingest)
    device = await _connect(broker, "sim-unit1")
    try:
        for seq in range(1, 6):
            payload = CODEC.serialize(TELEMETRY_TOPIC, _tel(seq))
            assert isinstance(payload, bytes)
            await device.publish(TELEMETRY_TOPIC, payload, 0)
        assert core.pending_count() == 5
        assert await _unit_last_seq(graph, "unit1") is None

        run = asyncio.create_task(ingress.run())
        try:
            assert await ingress.drain(2.0) is True
            assert core.pending_count() == 0
            assert await _unit_last_seq(graph, "unit1") == 5
        finally:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
    finally:
        await graph.aclose()


async def test_drain_times_out_while_nothing_reads_the_queue() -> None:
    broker = EmbeddedBroker()
    graph = WorldStateGraph(FakeClock(100.0))
    graph.start()
    ingress, core, _ = await _ingress_with_core(broker, graph.ingest)
    device = await _connect(broker, "sim-unit1")
    run: asyncio.Task[None] | None = None
    try:
        payload = CODEC.serialize(TELEMETRY_TOPIC, _tel(1))
        assert isinstance(payload, bytes)
        await device.publish(TELEMETRY_TOPIC, payload, 0)

        assert await ingress.drain(0.05) is False
        assert core.pending_count() == 1

        run = asyncio.create_task(ingress.run())
        assert await ingress.drain(2.0) is True
    finally:
        if run is not None:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
        await graph.aclose()


async def test_drain_waits_for_a_message_that_is_still_being_applied() -> None:
    broker = EmbeddedBroker()
    gate = asyncio.Event()
    applied: list[int] = []

    async def slow_sink(msg, received_at: float) -> None:  # type: ignore[no-untyped-def]
        await gate.wait()
        applied.append(msg.seq)

    ingress, core, _ = await _ingress_with_core(broker, slow_sink)
    device = await _connect(broker, "sim-unit1")
    run = asyncio.create_task(ingress.run())
    try:
        payload = CODEC.serialize(TELEMETRY_TOPIC, _tel(1))
        assert isinstance(payload, bytes)
        await device.publish(TELEMETRY_TOPIC, payload, 0)

        # The message leaves the queue but its sink is blocked, so the drain must not report done.
        assert await ingress.drain(0.1) is False
        assert core.pending_count() == 0
        assert applied == []

        gate.set()
        assert await ingress.drain(2.0) is True
        assert applied == [1]
    finally:
        gate.set()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


async def test_drain_returns_true_at_once_without_pending_count() -> None:
    async def sink(msg, received_at: float) -> None:  # type: ignore[no-untyped-def]
        raise AssertionError("no message is expected")

    ingress = MqttIngress(
        SubscribeOnlyTransport(_NoPendingTransport()),  # type: ignore[arg-type]
        CODEC,
        sink,
        FakeClock(100.0),
    )
    assert await ingress.drain(0.0) is True


# --- Judge reset ordering (task 28.3, Requirement 33) -------------------------


def _wire(message) -> bytes:  # type: ignore[no-untyped-def]
    topic = EVENT_TOPIC if isinstance(message, FaultObstacle) else TELEMETRY_TOPIC
    payload = CODEC.serialize(topic, message)
    assert isinstance(payload, bytes), payload
    return payload


async def test_judge_reset_applies_queued_device_messages_before_it_commits() -> None:
    async with ScenarioHarness() as h:
        await h.advance(1.0)
        await h.simulator.trigger_alert("LONG")
        await h.wait_until(lambda s: s.units["unit1"].edge is not None, what="unit1 moving")
        before = h.snapshot().units["unit1"]
        edge = before.edge
        assert edge is not None and before.last_seq is not None
        floor = h.simulator.unit("unit1").last_seq

        # A simulated obstacle on the Edge, and two device messages from unit1 that the Core_Engine
        # has not read yet: a fault on that Edge and a telemetry with the next sequence numbers.
        h.simulator.place_obstacle(edge)
        probe = h.broker.client()
        await probe.connect("probe-unit1")
        await probe.publish(
            EVENT_TOPIC,
            _wire(FaultObstacle(unit_id="unit1", seq=floor + 1, ts_ms=1, edge_id=edge, node="B2",
                                flight_level_ft=None, cause="SIM_OBSTACLE")),
            1,
        )
        await probe.publish(
            TELEMETRY_TOPIC,
            _wire(Telemetry(unit_id="unit1", seq=floor + 2, ts_ms=2, node="B2", edge_id="",
                            status="IDLE", battery_pct=90, flight_level_ft=None)),
            0,
        )
        assert h.engine.core_transport.pending_count() >= 2
        assert edge not in h.snapshot().locked_edges

        outcome = await h.engine.controls.apply(ResetAction(), session="judge", origin="JUDGE")
        assert outcome.accepted

        # The queued fault was applied before the reset commit and then cleared by it, so the
        # Edge is not locked and unit1 is back at its Home_Node.
        after = h.snapshot()
        assert edge not in after.locked_edges and after.locked_edges == {}
        unit = after.units["unit1"]
        assert (unit.node, unit.edge, unit.status) == ("A1", None, UnitStatus.IDLE)
        assert h.simulator.placed_obstacles == frozenset()
        # The Reset committed the pre-reset sequence floor, not the queued values.
        assert unit.last_seq == floor

        # The resumed simulator publishes again from the floor, and that telemetry is applied.
        await h.advance(2.0)
        resumed = h.snapshot().units["unit1"]
        assert resumed.last_seq is not None and resumed.last_seq > floor
        assert (resumed.node, resumed.status) == ("A1", UnitStatus.IDLE)


class _OrderSimulator:
    """Records the reset steps of the simulator side (quiesce, reset, resume)."""

    def __init__(self, calls: list[str], *, fail_reset: bool = False) -> None:
        self.calls = calls
        self.fail_reset = fail_reset

    async def quiesce(self) -> dict[str, int]:
        self.calls.append("quiesce")
        return {"unit1": 4, "unit2": 7}

    async def reset(self) -> None:
        self.calls.append("sim_reset")
        if self.fail_reset:
            raise RuntimeError("simulator reset failed")

    def resume(self) -> None:
        self.calls.append("resume")


class _OrderCycles:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    async def cancel_all(self, reason: str = "reset") -> None:
        self.calls.append("cancel_all")


def _order_service(calls: list[str], *, fail_reset: bool = False) -> tuple[ControlService, WorldStateGraph]:
    clock = FakeClock(100.0)
    world = WorldStateGraph(clock)
    world.start()

    async def drain(timeout: float) -> bool:
        calls.append(f"drain:{timeout}")
        return True

    service = ControlService(
        world,
        clock,
        simulator=_OrderSimulator(calls, fail_reset=fail_reset),  # type: ignore[arg-type]
        cycle_runner=_OrderCycles(calls),  # type: ignore[arg-type]
        ingress_drain=drain,
    )
    return service, world


async def test_reset_order_is_cancel_quiesce_drain_reset_commit_resume_cancel() -> None:
    calls: list[str] = []
    service, world = _order_service(calls)
    try:
        outcome = await service.apply(ResetAction(), session="judge", origin="JUDGE")
        assert outcome.accepted
        assert calls == [
            "cancel_all",
            "quiesce",
            "drain:0.5",
            "sim_reset",
            "resume",
            "cancel_all",
        ]
        # The Reset commit carried the floors from quiesce(), so the last sequence numbers are set.
        snap = world.current()
        assert snap.units["unit1"].last_seq == 4
        assert snap.units["unit2"].last_seq == 7
    finally:
        await world.aclose()


async def test_devices_resume_even_when_the_simulator_reset_fails() -> None:
    calls: list[str] = []
    service, world = _order_service(calls, fail_reset=True)
    try:
        with pytest.raises(RuntimeError, match="simulator reset failed"):
            await service.apply(ResetAction(), session="judge", origin="JUDGE")
        assert calls == ["cancel_all", "quiesce", "drain:0.5", "sim_reset", "resume"]
    finally:
        await world.aclose()
