"""Unit tests for the simulated Unit (task 9.1).

The SimUnit runs against `InMemoryBroker` and `FakeClock`; the test observes it only over MQTT
through the Message_Codec, as the Core_Engine would.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from boneyard_testkit.broker import InMemoryBroker, InMemoryTransport
from boneyard_testkit.fake_clock import FakeClock
from contracts.codec import MessageCodec
from contracts.messages import (
    AuxActionCmd,
    HaltCmd,
    RecoverCmd,
    RouteCmd,
    StatusOffline,
    Telemetry,
)
from virtual_hardware.sim_unit import SimUnit

CODEC = MessageCodec()
STEP = 2.0


async def settle(rounds: int = 60) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


class Rig:
    """A broker, a fake clock, one SimUnit, and an observer client on `fleet/units/<id>/#`."""

    def __init__(self, unit_id: str = "unit1", **kwargs) -> None:
        self.broker = InMemoryBroker()
        self.clock = FakeClock()
        self.obstacles: set[str] = set()
        self.unit = SimUnit(
            unit_id,  # type: ignore[arg-type]
            self.broker.client,
            self.clock,
            step_interval_s=STEP,
            obstacles=self.obstacles,
            **kwargs,
        )
        self.unit_id = unit_id
        self.observer: InMemoryTransport = self.broker.client()
        self.received: list = []
        self._n = 0

    async def start(self) -> None:
        await self.observer.connect("observer")
        await self.observer.subscribe(f"fleet/units/{self.unit_id}/#", 1)
        self._pump = asyncio.create_task(self._collect())
        await self.unit.start()
        await settle()

    async def _collect(self) -> None:
        async for m in self.observer.messages():
            if m.topic.endswith("/cmd"):
                continue
            parsed = CODEC.parse(m.topic, m.payload)
            assert not hasattr(parsed, "failure"), parsed
            self.received.append(parsed)

    async def send(self, cmd) -> None:
        topic = f"fleet/units/{self.unit_id}/cmd"
        payload = CODEC.serialize(topic, cmd)
        assert isinstance(payload, bytes)
        await self.observer.publish(topic, payload, 1)
        await settle()

    async def send_raw(self, payload: bytes) -> None:
        await self.observer.publish(f"fleet/units/{self.unit_id}/cmd", payload, 1)
        await settle()

    def cid(self) -> str:
        self._n += 1
        return f"r1-{self._n:06d}"

    async def advance(self, seconds: float) -> None:
        await self.clock.advance_and_settle(seconds, step=0.25)
        await settle()

    def events(self, type_: str | None = None) -> list:
        evs = [m for m in self.received if not isinstance(m, Telemetry)]
        return [e for e in evs if type_ is None or e.type == type_]

    def telemetry(self) -> list[Telemetry]:
        return [m for m in self.received if isinstance(m, Telemetry)]

    async def close(self) -> None:
        await self.unit.stop()
        self._pump.cancel()


@pytest.fixture
async def rig():
    r = Rig()
    await r.start()
    yield r
    await r.close()


async def test_start_connects_with_last_will_and_publishes_telemetry(rig: Rig) -> None:
    transport = next(t for t in [rig.unit._transport] if t is not None)  # noqa: SLF001
    assert transport.keepalive <= 5
    assert transport.will is not None and transport.will.topic == "fleet/units/unit1/event"
    will = CODEC.parse(transport.will.topic, transport.will.payload)
    assert isinstance(will, StatusOffline) and will.lwt
    tele = rig.telemetry()
    assert tele and tele[0].node == "A1" and tele[0].status == "IDLE"
    assert tele[0].edge_id == "" and tele[0].flight_level_ft is None and tele[0].battery_pct == 100
    await rig.advance(3.0)
    assert len(rig.telemetry()) >= 4  # 1 Hz


async def test_valid_route_reaches_each_node_in_k_steps_with_consecutive_seq(rig: Rig) -> None:
    cid = rig.cid()
    await rig.send(RouteCmd(unit_id="unit1", command_id=cid, waypoints=("A1", "A2", "B2", "C2")))
    assert rig.unit.status == "MOVING" and rig.unit.edge == "A1_A2"
    await rig.advance(STEP * 3 - 0.5)
    assert rig.unit.status == "MOVING" and rig.unit.edge == "B2_C2"
    await rig.advance(0.5)
    assert rig.unit.status == "IDLE" and rig.unit.node == "C2" and rig.unit.edge is None
    assert [e.node for e in rig.events("NODE_REACHED")] == ["A2", "B2", "C2"]
    done = rig.events("ROUTE_COMPLETE")
    assert len(done) == 1 and done[0].command_id == cid and done[0].node == "C2"
    seqs = [m.seq for m in rig.received]
    assert seqs == list(range(seqs[0], seqs[0] + len(seqs)))


async def test_single_waypoint_route_completes_in_place(rig: Rig) -> None:
    cid = rig.cid()
    await rig.send(
        RouteCmd(unit_id="unit1", command_id=cid, waypoints=("A1",), flight_level_ft=150)
    )
    assert rig.unit.status == "IDLE" and rig.unit.flight_level_ft == 150
    assert rig.events("ROUTE_COMPLETE")[0].command_id == cid


@pytest.mark.parametrize(
    ("fl", "end_action", "final_fl"),
    [(150, "HOLD", 150), (300, "LAND", None), (None, "HOLD", None)],
)
async def test_flight_level_reporting(fl, end_action, final_fl) -> None:
    r = Rig()
    await r.start()
    try:
        await r.send(
            RouteCmd(unit_id="unit1", command_id=r.cid(), waypoints=("A1", "A2"),
                     flight_level_ft=fl, end_action=end_action)
        )
        assert r.unit.flight_level_ft == fl  # while MOVING
        await r.advance(STEP + 0.1)
        assert r.unit.status == "IDLE" and r.unit.flight_level_ft == final_fl
        await r.advance(1.0)
        assert r.telemetry()[-1].flight_level_ft == final_fl
    finally:
        await r.close()


async def test_invalid_commands_are_rejected_and_change_nothing(rig: Rig) -> None:
    await rig.send(RouteCmd(unit_id="unit1", command_id="c-start", waypoints=("A2", "A3")))
    await rig.send(RouteCmd(unit_id="unit1", command_id="c-adj", waypoints=("A1", "B2")))
    await rig.send(RecoverCmd(unit_id="unit1", command_id="c-rec"))
    await rig.send(AuxActionCmd(unit_id="unit1", command_id="c-aux", pattern="SOS"))
    bad = json.dumps({"schema": "boneyard/unit-cmd/v1", "unit_id": "unit1",
                      "command_id": "c-schema", "cmd": "ROUTE", "waypoints": []}).encode()
    await rig.send_raw(bad)
    reasons = {e.command_id: e.reason for e in rig.events("CMD_REJECTED")}
    assert reasons == {
        "c-start": "NOT_AT_START", "c-adj": "NOT_ADJACENT", "c-rec": "NOT_FAULTED",
        "c-schema": "SCHEMA",
    }
    assert rig.unit.status == "IDLE" and rig.unit.node == "A1"
    await rig.advance(1.0)
    assert [e.command_id for e in rig.events("AUX_DONE")] == ["c-aux"]

    await rig.send(RouteCmd(unit_id="unit1", command_id="c-go", waypoints=("A1", "A2", "A3")))
    await rig.send(RouteCmd(unit_id="unit1", command_id="c-busy", waypoints=("A2", "A3")))
    await rig.send(AuxActionCmd(unit_id="unit1", command_id="c-busy2", pattern="SOS"))
    reasons = {e.command_id: e.reason for e in rig.events("CMD_REJECTED")}
    assert reasons["c-busy"] == "BUSY" and reasons["c-busy2"] == "BUSY"
    assert rig.unit.status == "MOVING" and rig.unit.edge == "A1_A2"


async def test_unsupported_aux_pattern_is_rejected() -> None:
    r = Rig(supported_patterns={"BEACON"})
    await r.start()
    try:
        await r.send(AuxActionCmd(unit_id="unit1", command_id="c-1", pattern="SOS"))
        assert r.events("CMD_REJECTED")[0].reason == "UNSUPPORTED_PATTERN"
        await r.advance(2.0)
        assert not r.events("AUX_DONE")
    finally:
        await r.close()


async def test_obstacle_on_entered_edge_faults_then_recover_finishes_edge(rig: Rig) -> None:
    rig.obstacles.add("A2_B2")
    await rig.send(
        RouteCmd(unit_id="unit1", command_id=rig.cid(), waypoints=("A1", "A2", "B2", "C2"),
                 flight_level_ft=150)
    )
    await rig.advance(STEP + 0.1)
    assert rig.unit.status == "FAULTED" and rig.unit.edge == "A2_B2" and rig.unit.node == "A2"
    assert rig.unit.hazard_leds and rig.unit.flight_level_ft == 150
    fault = rig.events("FAULT_OBSTACLE")
    assert len(fault) == 1 and fault[0].edge_id == "A2_B2" and fault[0].cause == "SIM_OBSTACLE"
    assert fault[0].flight_level_ft == 150 and fault[0].node == "A2"
    await rig.advance(STEP * 3)
    assert rig.unit.node == "A2" and not rig.events("ROUTE_COMPLETE")  # stays halted

    await rig.send(RouteCmd(unit_id="unit1", command_id="c-f", waypoints=("A2", "A3")))
    assert rig.events("CMD_REJECTED")[-1].reason == "UNIT_FAULTED"

    rig.obstacles.clear()
    await rig.send(RecoverCmd(unit_id="unit1", command_id=rig.cid()))
    assert rig.unit.status == "MOVING" and not rig.unit.hazard_leds
    await rig.advance(STEP + 0.1)
    assert rig.unit.status == "IDLE" and rig.unit.node == "B2" and rig.unit.edge is None
    assert [e.node for e in rig.events("RECOVERED")] == ["B2"]
    assert rig.unit.flight_level_ft == 150


async def test_obstacle_placed_on_traversed_edge_halts_mid_edge(rig: Rig) -> None:
    await rig.send(RouteCmd(unit_id="unit1", command_id=rig.cid(), waypoints=("A1", "A2", "A3")))
    await rig.advance(STEP + 0.5)
    assert rig.unit.edge == "A2_A3"
    rig.obstacles.add("A2_A3")
    rig.unit.on_obstacle_placed("A2_A3")
    await settle()
    assert rig.unit.status == "FAULTED" and rig.unit.far_node == "A3"
    await rig.advance(STEP * 2)
    assert rig.unit.node == "A2"
    assert rig.events("FAULT_OBSTACLE")[0].edge_id == "A2_A3"


async def test_halt_at_node_on_edge_and_while_faulted(rig: Rig) -> None:
    await rig.send(HaltCmd(unit_id="unit1", command_id="h-1"))
    assert rig.unit.status == "IDLE"
    h = rig.events("HALTED")[-1]
    assert h.command_id == "h-1" and h.node == "A1" and h.edge_id == ""

    await rig.send(
        RouteCmd(unit_id="unit1", command_id=rig.cid(), waypoints=("A1", "A2", "A3"),
                 flight_level_ft=300)
    )
    await rig.advance(STEP + 0.5)
    await rig.send(HaltCmd(unit_id="unit1", command_id="h-2"))
    assert rig.unit.status == "FAULTED" and rig.unit.halted_edge == "A2_A3"
    assert rig.unit.hazard_leds and rig.unit.flight_level_ft == 300
    h = rig.events("HALTED")[-1]
    assert (h.node, h.edge_id, h.flight_level_ft) == ("A2", "A2_A3", 300)
    await rig.advance(STEP * 3)
    assert rig.unit.node == "A2" and not rig.events("ROUTE_COMPLETE")  # waypoints discarded
    assert not rig.events("FAULT_OBSTACLE")

    await rig.send(HaltCmd(unit_id="unit1", command_id="h-3"))
    assert rig.unit.status == "FAULTED"
    assert rig.events("HALTED")[-1].command_id == "h-3"

    await rig.send(RecoverCmd(unit_id="unit1", command_id=rig.cid()))
    await rig.advance(STEP + 0.1)
    assert rig.unit.status == "IDLE" and rig.unit.node == "A3"


async def test_halt_during_recover_leg_faults_on_same_edge(rig: Rig) -> None:
    rig.obstacles.add("A1_A2")
    await rig.send(RouteCmd(unit_id="unit1", command_id=rig.cid(), waypoints=("A1", "A2")))
    rig.obstacles.clear()
    await rig.send(RecoverCmd(unit_id="unit1", command_id=rig.cid()))
    await rig.advance(STEP / 2)
    await rig.send(HaltCmd(unit_id="unit1", command_id="h-r"))
    assert rig.unit.status == "FAULTED" and rig.unit.halted_edge == "A1_A2"
    await rig.advance(STEP * 2)
    assert not rig.events("RECOVERED")


async def test_kill_publishes_last_will_and_stops_telemetry(rig: Rig) -> None:
    await rig.send(RouteCmd(unit_id="unit1", command_id=rig.cid(), waypoints=("A1", "A2", "A3")))
    await rig.advance(1.0)
    await rig.unit.kill()
    await settle()
    offline = rig.events("STATUS_OFFLINE")
    assert len(offline) == 1 and offline[0].lwt
    assert rig.unit.is_killed and not rig.unit.is_connected
    count = len(rig.telemetry())
    await rig.advance(STEP * 3)
    assert len(rig.telemetry()) == count and not rig.events("NODE_REACHED")
    assert rig.unit.edge == "A1_A2"  # stopped in place

    await rig.unit.reconnect("A2")
    await settle()
    assert rig.unit.is_connected and rig.unit.status == "IDLE" and rig.unit.node == "A2"
    assert rig.telemetry()[-1].node == "A2"


async def test_battery_set_and_airborne_drain(rig: Rig) -> None:
    rig.unit.set_battery(42)
    await rig.advance(1.0)
    assert rig.telemetry()[-1].battery_pct == 42
    with pytest.raises(ValueError):
        rig.unit.set_battery(101)
    await rig.advance(STEP * 2)
    assert rig.unit.battery_pct == 42  # ground Unit does not drain
    await rig.send(
        RouteCmd(unit_id="unit1", command_id=rig.cid(), waypoints=("A1",), flight_level_ft=150)
    )
    rig.unit.set_battery(2)
    await rig.advance(STEP * 3 + 0.1)
    assert rig.unit.battery_pct == 0


async def test_mqtt_loss_while_moving_holds_and_reconnects(rig: Rig) -> None:
    await rig.send(RouteCmd(unit_id="unit1", command_id=rig.cid(), waypoints=("A1", "A2", "A3", "A4")))
    await rig.advance(0.5)
    rig.broker.go_down()
    await settle()
    await rig.advance(2.1)
    # Link lost at 0.5 s; hold at 2.5 s, just after reaching A2 and entering A2_A3.
    assert rig.unit.holding and rig.unit.status == "IDLE" and rig.unit.edge == "A2_A3"
    await rig.advance(STEP * 3)
    assert rig.unit.node == "A2"  # route discarded
    rig.broker.come_up()
    await rig.advance(1.5)
    assert rig.unit.is_connected
    # A HALT while held mid-Edge leaves the Unit FAULTED on that Edge.
    await rig.observer.connect("observer2")
    await rig.observer.subscribe("fleet/units/unit1/#", 1)
    rig._pump = asyncio.create_task(rig._collect())  # noqa: SLF001
    await rig.send(HaltCmd(unit_id="unit1", command_id="h-hold"))
    assert rig.unit.status == "FAULTED" and rig.unit.halted_edge == "A2_A3"


async def test_short_loss_does_not_hold(rig: Rig) -> None:
    await rig.send(RouteCmd(unit_id="unit1", command_id=rig.cid(), waypoints=("A1", "A2", "A3")))
    rig.broker.go_down()
    await settle()
    await rig.advance(0.5)
    rig.broker.come_up()
    await rig.advance(1.0)
    assert rig.unit.is_connected and not rig.unit.holding
    await rig.advance(STEP * 2)
    assert rig.unit.node == "A3" and rig.unit.status == "IDLE"


async def test_reset_restores_home_and_reconnects_killed_unit() -> None:
    r = Rig(unit_id="unit2")
    await r.start()
    try:
        assert r.unit.node == "A4"
        await r.send(RouteCmd(unit_id="unit2", command_id=r.cid(), waypoints=("A4", "A3"),
                              flight_level_ft=150))
        r.unit.set_battery(50)
        await r.unit.kill()
        await r.unit.reset()
        await settle()
        u = r.unit
        assert (u.node, u.edge, u.status, u.battery_pct, u.flight_level_ft) == (
            "A4", None, "IDLE", 100, None)
        assert u.is_connected and not u.is_killed
    finally:
        await r.close()


def test_constructor_validates_settings() -> None:
    broker = InMemoryBroker()
    with pytest.raises(ValueError):
        SimUnit("unit3", broker.client, FakeClock())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SimUnit("unit1", broker.client, FakeClock(), step_interval_s=0.4)
    with pytest.raises(ValueError):
        SimUnit("unit1", broker.client, FakeClock(), airborne_drain=11)
