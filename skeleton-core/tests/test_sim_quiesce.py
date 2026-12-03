"""Quiesce, resume, sequence floors, and placement on the simulator (task 28.1).

Devices run against `InMemoryBroker` and `FakeClock`. The tests read what each device
published from the broker's record, parsed through the Message_Codec.
"""

from __future__ import annotations

import asyncio

import pytest

from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from contracts.codec import CodecError, MessageCodec
from contracts.messages import RouteCmd, Telemetry
from virtual_hardware.sim_unit import SimUnit
from virtual_hardware.simulator import VirtualHardwareSimulator

CODEC = MessageCodec()
STEP = 2.0


async def settle(rounds: int = 60) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def published(broker: InMemoryBroker, client_id: str) -> list:
    """Every message the client published, parsed, in publish order (Last Wills excluded)."""
    out = []
    for rec in broker.published:
        if rec.client_id != client_id or rec.is_will:
            continue
        msg = CODEC.parse(rec.topic, rec.payload)
        assert not isinstance(msg, CodecError), msg
        out.append(msg)
    return out


class Rig:
    """One SimUnit on a fresh broker and fake clock."""

    def __init__(self, unit_id: str = "unit1") -> None:
        self.broker = InMemoryBroker()
        self.clock = FakeClock()
        self.unit_id = unit_id
        self.unit = SimUnit(
            unit_id,  # type: ignore[arg-type]
            self.broker.client,
            self.clock,
            step_interval_s=STEP,
        )

    @property
    def client_id(self) -> str:
        return f"sim-{self.unit_id}"

    async def start(self) -> None:
        await self.unit.start()
        await settle()

    async def advance(self, seconds: float) -> None:
        await self.clock.advance_and_settle(seconds, step=0.25)
        await settle()

    def messages(self) -> list:
        return published(self.broker, self.client_id)

    def seqs(self) -> list[int]:
        return [m.seq for m in self.messages()]

    async def close(self) -> None:
        await self.unit.stop()


@pytest.fixture
async def rig():
    r = Rig()
    await r.start()
    yield r
    await r.close()


async def test_quiesced_unit_publishes_nothing_and_drops_events(rig: Rig) -> None:
    await rig.advance(2.5)
    before = len(rig.messages())
    assert before >= 2

    await rig.unit.quiesce()
    # A Route produced while quiesced: its NODE_REACHED and ROUTE_COMPLETE must be dropped.
    rig.unit.handle_command(
        RouteCmd(unit_id="unit1", command_id="q-1", waypoints=("A1", "A2"))
    )
    await rig.advance(STEP + 3.0)

    assert rig.unit.node == "A2" and rig.unit.status == "IDLE"
    assert len(rig.messages()) == before
    assert not [m for m in rig.messages() if getattr(m, "type", "") == "ROUTE_COMPLETE"]


async def test_quiesce_returns_last_seq_and_resume_continues_by_one(rig: Rig) -> None:
    await rig.advance(2.5)
    floor = await rig.unit.quiesce()

    assert floor == rig.unit.last_seq == max(rig.seqs())
    rig.unit.resume()
    await rig.advance(2.5)

    new = [s for s in rig.seqs() if s > floor]
    assert new and new[0] == floor + 1
    assert new == list(range(floor + 1, floor + 1 + len(new)))


async def test_reset_while_quiesced_publishes_nothing_and_keeps_the_counter(rig: Rig) -> None:
    await rig.advance(2.5)
    floor = await rig.unit.quiesce()
    count = len(rig.messages())

    await rig.unit.reset()
    await rig.advance(3.0)
    assert len(rig.messages()) == count
    assert rig.unit.last_seq == floor

    rig.unit.resume()
    await rig.advance(1.5)
    new = [s for s in rig.seqs() if s > floor]
    assert new and new[0] == floor + 1


async def test_last_seq_is_zero_before_any_publish_and_first_message_is_one() -> None:
    r = Rig()
    assert r.unit.last_seq == 0
    floor = await r.unit.quiesce()  # quiesced before boot: nothing has been published
    assert floor == 0
    await r.start()
    await r.advance(2.5)
    assert not r.messages()  # dropped while quiesced

    r.unit.resume()
    await r.advance(1.5)
    assert r.seqs()[0] == 1
    await r.close()


async def test_place_unit_moves_stopped_unit_and_next_telemetry_reports_it(rig: Rig) -> None:
    rig.unit.set_battery(55)
    rig.unit.handle_command(
        RouteCmd(unit_id="unit1", command_id="fl-1", waypoints=("A1",), flight_level_ft=150)
    )
    assert rig.unit.flight_level_ft == 150

    rig.unit.place("B3")
    assert rig.unit.node == "B3" and rig.unit.edge is None and rig.unit.status == "IDLE"

    await rig.advance(1.5)
    latest = [m for m in rig.messages() if isinstance(m, Telemetry)][-1]
    assert latest.node == "B3" and latest.edge_id == ""
    assert latest.status == "IDLE"
    assert latest.battery_pct == 55 and latest.flight_level_ft == 150


async def test_place_unit_rejects_killed_unit_and_non_grid_node(rig: Rig) -> None:
    with pytest.raises(ValueError, match="not a Grid Node"):
        rig.unit.place("E9")
    await rig.unit.kill()
    with pytest.raises(ValueError, match="killed"):
        rig.unit.place("B3")


async def test_simulator_quiesce_covers_every_device_and_wayside_stays_silent() -> None:
    broker = InMemoryBroker()
    clock = FakeClock()
    sim = VirtualHardwareSimulator(broker.client, clock, step_interval_s=STEP)
    await sim.start()
    await settle()
    await clock.advance_and_settle(2.5, step=0.25)
    await settle()

    floors = await sim.quiesce()
    assert floors == {"unit1": sim.unit("unit1").last_seq, "unit2": sim.unit("unit2").last_seq}
    assert floors["unit1"] >= 1 and floors["unit2"] >= 1

    alerts = len(broker.published_to("fleet/sectors/D2/alert"))
    assert await sim.trigger_alert("SHORT") is False
    assert len(broker.published_to("fleet/sectors/D2/alert")) == alerts

    sim.resume()
    assert await sim.trigger_alert("SHORT") is True
    assert len(broker.published_to("fleet/sectors/D2/alert")) == alerts + 1
    await sim.stop()


async def test_simulator_place_unit_refuses_a_killed_unit() -> None:
    broker = InMemoryBroker()
    clock = FakeClock()
    sim = VirtualHardwareSimulator(broker.client, clock, step_interval_s=STEP)
    await sim.start()
    await settle()
    await sim.kill("unit2")
    with pytest.raises(ValueError, match="killed"):
        sim.place_unit("unit2", "B3")
    sim.place_unit("unit1", "B3")
    assert sim.unit("unit1").node == "B3"
    await sim.stop()
