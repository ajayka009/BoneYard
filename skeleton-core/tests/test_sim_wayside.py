"""Unit tests for the simulated wayside, pads, and the simulator facade (task 9.2).

Devices run against `InMemoryBroker` and `FakeClock`; the tests observe them over MQTT through
the Message_Codec and drive them as the Core_Engine and the Judge_Control_Bar would.
"""

from __future__ import annotations

import asyncio

import pytest

from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from contracts.codec import MessageCodec
from contracts.messages import CompleteCmd, PadStateCmd, RouteCmd, SectorAlert, StatusOffline
from virtual_hardware.sim_wayside import SimWayside
from virtual_hardware.simulator import VirtualHardwareSimulator

CODEC = MessageCodec()


async def settle(rounds: int = 60) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


class Observer:
    """An MQTT client recording every parsed message on `fleet/#`."""

    def __init__(self, broker: InMemoryBroker) -> None:
        self.client = broker.client()
        self.received: list = []

    async def start(self) -> None:
        await self.client.connect("observer")
        await self.client.subscribe("fleet/#", 1)
        self._task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        async for m in self.client.messages():
            if m.topic.endswith("/cmd"):
                continue
            self.received.append(CODEC.parse(m.topic, m.payload))

    async def send(self, topic: str, msg) -> None:
        payload = CODEC.serialize(topic, msg)
        assert isinstance(payload, bytes)
        await self.client.publish(topic, payload, 1)
        await settle()

    async def send_raw(self, topic: str, payload: bytes) -> None:
        await self.client.publish(topic, payload, 1)
        await settle()

    def alerts(self) -> list[SectorAlert]:
        return [m for m in self.received if isinstance(m, SectorAlert)]

    def stop(self) -> None:
        self._task.cancel()


@pytest.fixture
async def env():
    broker = InMemoryBroker()
    clock = FakeClock()
    obs = Observer(broker)
    await obs.start()
    yield broker, clock, obs
    obs.stop()


async def make_trigger(broker, clock) -> SimWayside:
    w = SimWayside("SECTOR_TRIGGER", broker.client, clock)
    await w.start()
    await settle()
    return w


# --- Sector Trigger role --------------------------------------------------------------


async def test_trigger_boots_green_and_short_press_alerts(env) -> None:
    broker, clock, obs = env
    w = await make_trigger(broker, clock)
    assert w.led == "GREEN"
    w.press()
    await clock.advance_and_settle(0.5, step=0.05)
    assert await w.release() is True
    await settle()
    alerts = obs.alerts()
    assert [a.trigger for a in alerts] == ["SHORT"] and alerts[0].sector == "D2"
    assert w.led == "RED"
    await w.stop()


async def test_press_under_50ms_does_nothing(env) -> None:
    broker, clock, obs = env
    w = await make_trigger(broker, clock)
    w.press()
    await clock.advance_and_settle(0.049)
    assert await w.release() is False
    await settle()
    assert obs.alerts() == [] and w.led == "GREEN"
    await w.stop()


async def test_long_press_alerts_at_two_seconds_and_release_is_silent(env) -> None:
    broker, clock, obs = env
    w = await make_trigger(broker, clock)
    w.press()
    await clock.advance_and_settle(1.9, step=0.1)
    assert obs.alerts() == []
    await clock.advance_and_settle(0.2, step=0.1)
    await settle()
    assert [a.trigger for a in obs.alerts()] == ["LONG"] and w.led == "RED"
    await clock.advance_and_settle(1.0, step=0.1)
    assert await w.release() is False
    await settle()
    assert len(obs.alerts()) == 1
    await w.stop()


async def test_press_begun_red_never_counts_even_after_complete(env) -> None:
    broker, clock, obs = env
    w = await make_trigger(broker, clock)
    assert await w.trigger_alert("SHORT") is True
    await settle()
    assert w.led == "RED"
    w.press()  # begins while red
    await obs.send("fleet/sectors/D2/cmd", CompleteCmd(command_id="r1-000001"))
    assert w.led == "GREEN"
    await clock.advance_and_settle(2.5, step=0.1)  # still held past 2 s after turning green
    assert await w.release() is False
    await settle()
    assert len(obs.alerts()) == 1 and w.led == "GREEN"
    await w.stop()


async def test_trigger_alert_respects_red_rule(env) -> None:
    broker, clock, obs = env
    w = await make_trigger(broker, clock)
    assert await w.trigger_alert("LONG") is True
    assert await w.trigger_alert("SHORT") is False
    await settle()
    assert [a.trigger for a in obs.alerts()] == ["LONG"]
    await w.stop()


async def test_no_alert_and_no_queue_while_disconnected(env) -> None:
    broker, clock, obs = env
    w = await make_trigger(broker, clock)
    broker.go_down()
    await settle()
    assert await w.trigger_alert("SHORT") is False
    assert w.led == "GREEN"
    broker.come_up()
    await obs.client.connect("observer")  # observer was dropped too
    await obs.client.subscribe("fleet/#", 1)
    obs._task = asyncio.create_task(obs._pump())  # noqa: SLF001
    await clock.advance_and_settle(1.5, step=0.25)
    await settle()
    assert w.is_connected
    assert broker.published_to("fleet/sectors/D2/alert") == []  # nothing queued
    assert await w.trigger_alert("SHORT") is True
    await w.stop()


async def test_invalid_or_foreign_payloads_leave_led_unchanged(env) -> None:
    broker, clock, obs = env
    w = await make_trigger(broker, clock)
    await w.trigger_alert("SHORT")
    await settle()
    await obs.send_raw("fleet/sectors/D2/cmd", b"{not json")
    await obs.send_raw("fleet/sectors/D2/cmd", b'{"schema":"boneyard/sector-cmd/v1","cmd":"COMPLETE"}')
    assert w.led == "RED"
    await obs.send("fleet/sectors/D2/cmd", CompleteCmd(command_id="r1-000002"))
    assert w.led == "GREEN"
    await obs.send("fleet/sectors/D2/cmd", CompleteCmd(command_id="r1-000003"))
    assert w.led == "GREEN"  # stays green
    await w.stop()


# --- Vertiport_Pad role -----------------------------------------------------------------


async def test_pad_led_off_until_first_pad_state_then_follows_state(env) -> None:
    broker, clock, obs = env
    pad = SimWayside("PAD", broker.client, clock, node="A1")
    await pad.start()
    await settle()
    assert pad.led == "OFF"
    assert await pad.trigger_alert("SHORT") is False
    pad.press()
    assert await pad.release() is False
    for state, color in (("INBOUND", "AMBER"), ("OCCUPIED", "RED"), ("CLEAR", "GREEN")):
        await obs.send("fleet/sectors/A1/cmd", PadStateCmd(command_id="r1-000010", sector="A1", state=state))
        assert pad.led == color
    await obs.send_raw("fleet/sectors/A1/cmd", b"garbage")
    assert pad.led == "GREEN"
    assert obs.alerts() == []
    await pad.stop()


def test_role_provisioning_is_checked() -> None:
    broker, clock = InMemoryBroker(), FakeClock()
    with pytest.raises(ValueError):
        SimWayside("PAD", broker.client, clock, node="B2")
    with pytest.raises(ValueError):
        SimWayside("SECTOR_TRIGGER", broker.client, clock, node="A1")


# --- simulator facade -------------------------------------------------------------------


async def make_sim(broker, clock, **kw) -> VirtualHardwareSimulator:
    sim = VirtualHardwareSimulator(broker.client, clock, **kw)
    await sim.start()
    await settle()
    return sim


async def test_facade_connects_one_client_per_device(env) -> None:
    broker, clock, _ = env
    sim = await make_sim(broker, clock, vertiport_pads={"A1", "A4"})
    assert {"sim-unit1", "sim-unit2", "sim-wayside-d2", "sim-pad-a1", "sim-pad-a4"} <= (
        broker.connected_client_ids()
    )
    assert set(sim.pads) == {"A1", "A4"}
    await sim.stop()


async def test_facade_obstacle_halts_traversing_unit(env) -> None:
    broker, clock, obs = env
    sim = await make_sim(broker, clock)
    await obs.send(
        "fleet/units/unit1/cmd",
        RouteCmd(unit_id="unit1", command_id="r1-000020", waypoints=["A1", "A2", "B2"]),
    )
    assert sim.unit("unit1").edge == "A1_A2"
    sim.place_obstacle("A1_A2")
    await settle()
    assert sim.unit("unit1").status == "FAULTED"
    faults = [m for m in obs.received if getattr(m, "type", None) == "FAULT_OBSTACLE"]
    assert faults and faults[0].edge_id == "A1_A2"
    assert sim.placed_obstacles == frozenset({"A1_A2"})
    assert sim.clear_obstacle("A1_A2") is True and sim.clear_obstacle("A1_A2") is False
    with pytest.raises(ValueError):
        sim.place_obstacle("A1_C3")
    await sim.stop()


async def test_facade_kill_reset_and_battery(env) -> None:
    broker, clock, obs = env
    sim = await make_sim(broker, clock)
    sim.set_battery("unit2", 40)
    with pytest.raises(ValueError):
        sim.set_battery("unit2", 101)
    await sim.kill("unit1")
    await settle()
    assert any(isinstance(m, StatusOffline) and m.unit_id == "unit1" for m in obs.received)
    with pytest.raises(ValueError):
        await sim.kill("unit1")
    assert await sim.trigger_alert("SHORT") is True
    sim.place_obstacle("B2_C2")
    await sim.reset()
    await settle()
    assert sim.placed_obstacles == frozenset()
    assert sim.wayside.led == "GREEN"
    u1, u2 = sim.unit("unit1"), sim.unit("unit2")
    assert not u1.is_killed and u1.is_connected
    assert (u1.node, u1.status, u1.battery_pct, u1.flight_level_ft) == ("A1", "IDLE", 100, None)
    assert (u2.node, u2.battery_pct) == ("A4", 100)
    await sim.stop()


async def test_facade_reconnect_at_node(env) -> None:
    broker, clock, _ = env
    sim = await make_sim(broker, clock)
    with pytest.raises(ValueError):
        await sim.reconnect("unit2", "B3")  # not killed
    await sim.kill("unit2")
    await sim.reconnect("unit2", "B3")
    await settle()
    assert sim.unit("unit2").node == "B3" and sim.unit("unit2").is_connected
    with pytest.raises(ValueError):
        sim.unit("unit9")
    await sim.stop()
