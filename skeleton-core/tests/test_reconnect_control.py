"""The `sim.reconnect_unit` control and Restore_Unit placement in SIM (task 28.5; Requirements
34.1-34.5, 12.8, 11.5).

The SIM flows run the full stack through `ScenarioHarness` (InMemoryBroker, FakeClock, no LLM)
and drive the Dashboard server's `/ws` handler through the harness's in-process WebSocket
client. The HARDWARE checks use the server's control pipeline directly, because the harness is
SIM-only. No test opens a network connection.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import SecretStr

from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scenario import ScenarioHarness, WsClient
from contracts.codec import MessageCodec
from contracts.messages import Telemetry
from core_engine.actions.models import ReasonCode
from core_engine.operator.controls import ControlService, Reconnect
from core_engine.scenarios.actions import RestoreUnit
from core_engine.settings import RunMode
from core_engine.world_state.graph import WorldStateGraph
from core_engine.world_state.models import UnitStatus, initial_snapshot
from ui_components.protocol import SimReconnectUnitControl
from ui_components.ratelimit import SessionRateLimiter
from ui_components.server import ControlPipeline, ControlSession, SessionState

CODEC = MessageCodec()
TOKEN = "t" * 40


def telemetry_of(h: ScenarioHarness, unit_id: str) -> list[Telemetry]:
    """Every telemetry the simulated Unit published, parsed, in publish order."""
    out: list[Telemetry] = []
    for rec in h.broker.published_to(f"fleet/units/{unit_id}/telemetry"):
        if rec.client_id != f"sim-{unit_id}" or rec.is_will:
            continue
        msg = CODEC.parse(rec.topic, rec.payload)
        assert isinstance(msg, Telemetry), msg
        out.append(msg)
    return out


async def send_control(h: ScenarioHarness, client: WsClient, message: dict[str, Any]) -> dict[str, Any]:
    """Send one control over the Dashboard and return the `control_result` it produced."""
    before = len(client.messages("control_result"))
    client.send(message)
    await h.wait_until(
        lambda _s: len(client.messages("control_result")) > before,
        what=f"control_result for {message.get('type')}",
    )
    return client.messages("control_result")[-1]


async def _kill_and_wait_offline(h: ScenarioHarness, client: WsClient, unit_id: str) -> None:
    killed = await send_control(h, client, {"type": "sim.kill_unit", "unit_id": unit_id})
    assert killed["accepted"], killed
    await h.wait_until(lambda s: s.units[unit_id].status is UnitStatus.OFFLINE, what=f"{unit_id} OFFLINE")


async def test_kill_reconnect_restore_flow_over_the_dashboard() -> None:
    async with ScenarioHarness() as h:
        client = await h.connect_ws()
        await _kill_and_wait_offline(h, client, "unit1")
        assert h.simulator.is_killed("unit1")

        reconnected = await send_control(h, client, {"type": "sim.reconnect_unit", "unit_id": "unit1"})
        assert reconnected["accepted"] and reconnected["reason_code"] == "ACCEPTED", reconnected
        assert not h.simulator.is_killed("unit1")
        # The first telemetry after the reconnect moves the Unit to AWAITING_RESTORE (10.6).
        await h.wait_until(
            lambda s: s.units["unit1"].status is UnitStatus.AWAITING_RESTORE, what="unit1 AWAITING_RESTORE"
        )

        restored = await send_control(
            h, client, {"type": "op.restore_unit", "unit_id": "unit1", "node": "A1"}
        )
        assert restored["accepted"], restored
        unit = h.snapshot().units["unit1"]
        assert (unit.node, unit.status) == ("A1", UnitStatus.IDLE)

        mark = len(telemetry_of(h, "unit1"))
        await h.wait_until(
            lambda _s: any(
                t.node == "A1" and t.status == "IDLE" for t in telemetry_of(h, "unit1")[mark:]
            ),
            what="next unit1 telemetry reports A1",
        )
        await client.close()


async def test_restore_at_another_node_moves_the_simulated_unit() -> None:
    async with ScenarioHarness() as h:
        controls: ControlService = h.engine.controls
        client = await h.connect_ws()
        await _kill_and_wait_offline(h, client, "unit2")

        assert (await controls.reconnect(Reconnect("unit2"), session="judge")).accepted
        await h.wait_until(
            lambda s: s.units["unit2"].status is UnitStatus.AWAITING_RESTORE, what="unit2 AWAITING_RESTORE"
        )

        out = await controls.apply(RestoreUnit("unit2", "B4"), session="judge", origin="JUDGE")
        assert out.accepted, out.message
        assert h.snapshot().units["unit2"].node == "B4"
        # Requirement 34.5: the simulated Unit now stands at the confirmed Node, not its old A4.
        assert h.simulator.unit("unit2").node == "B4"

        mark = len(telemetry_of(h, "unit2"))
        await h.wait_until(
            lambda _s: any(
                t.node == "B4" and t.status == "IDLE" for t in telemetry_of(h, "unit2")[mark:]
            ),
            what="next unit2 telemetry reports B4",
        )
        await client.close()


@pytest.mark.parametrize(
    ("message", "fragment"),
    [
        ({"type": "sim.reconnect_unit", "unit_id": "unit3"}, "unit_id"),
        ({"type": "sim.reconnect_unit"}, "unit_id"),
        ({"type": "sim.reconnect_unit", "unit_id": "unit2"}, "not killed"),
    ],
    ids=["unknown-unit", "missing-unit_id", "not-killed"],
)
async def test_bad_reconnect_arguments_change_nothing(message: dict[str, Any], fragment: str) -> None:
    async with ScenarioHarness() as h:
        client = await h.connect_ws()
        before = h.snapshot().units["unit2"]

        result = await send_control(h, client, message)

        assert not result["accepted"] and result["reason_code"] == "BAD_ARGUMENT", result
        assert fragment in result["message"]
        assert not h.simulator.is_killed("unit2")
        assert h.snapshot().units["unit2"].status is before.status
        await client.close()


async def test_service_rejects_missing_unknown_and_live_units_by_name() -> None:
    async with ScenarioHarness() as h:
        controls: ControlService = h.engine.controls
        for unit_id, fragment in (("", "missing"), ("unit9", "unit9"), ("unit1", "not killed")):
            out = await controls.reconnect(Reconnect(unit_id), session="judge")
            assert out.reason_code is ReasonCode.BAD_ARGUMENT, unit_id
            assert fragment in out.message, out.message
        assert not h.simulator.is_killed("unit1")


async def test_reconnect_is_sim_only_in_hardware() -> None:
    pipeline = ControlPipeline(
        run_mode=RunMode.HARDWARE,
        operator_token=SecretStr(TOKEN),
        limiter=SessionRateLimiter(100),
        clock=FakeClock(),
    )
    state = SessionState("s")
    frame = json.dumps({"type": "sim.reconnect_unit", "unit_id": "unit1"})

    unauthenticated = pipeline.screen(frame, state)
    assert unauthenticated.result is not None
    assert unauthenticated.result.reason_code is ReasonCode.SIM_DISABLED

    pipeline.screen(json.dumps({"type": "auth", "token": TOKEN}), state)
    assert state.authenticated
    authenticated = pipeline.screen(frame, state)
    assert authenticated.result is not None
    assert authenticated.result.reason_code is ReasonCode.SIM_DISABLED


async def test_reconnect_without_a_simulator_is_sim_disabled() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    controls = ControlService(world, clock, simulator=None)
    out = await controls.handle(
        SimReconnectUnitControl(unit_id="unit1"), ControlSession("s1", RunMode.HARDWARE, True)
    )
    assert out.reason_code is ReasonCode.SIM_DISABLED
    out = await controls.reconnect(Reconnect("unit1"), session="s1")
    assert out.reason_code is ReasonCode.SIM_DISABLED


class _KilledSimulator:
    """A simulator whose Unit is killed. Records any placement, which must not happen."""

    def __init__(self) -> None:
        self.placed: list[tuple[str, str]] = []

    def is_killed(self, unit_id: str) -> bool:
        return True

    def place_unit(self, unit_id: str, node: str) -> None:
        self.placed.append((unit_id, node))


async def test_restore_refuses_a_unit_the_simulator_still_reports_killed() -> None:
    clock = FakeClock()
    snap = initial_snapshot([])
    units = dict(snap.units)
    units["unit2"] = units["unit2"].model_copy(update={"status": UnitStatus.AWAITING_RESTORE})
    world = WorldStateGraph(clock, [], initial=snap.model_copy(update={"units": units}))
    sim = _KilledSimulator()
    controls = ControlService(world, clock, simulator=sim)  # type: ignore[arg-type]
    before = world.current()

    out = await controls.apply(RestoreUnit("unit2", "B4"), session="s1", origin="JUDGE")

    assert out.reason_code is ReasonCode.BAD_ARGUMENT and "reconnect it first" in out.message
    assert world.current() is before, "a refused Restore_Unit commits nothing"
    assert sim.placed == []
    await world.aclose()
