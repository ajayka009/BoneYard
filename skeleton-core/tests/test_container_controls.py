"""Composition-root wiring of the Operator controls (task 11.8; Requirements 10.3, 24.1, 25.1,
26.11, 26.12).

Full SIM stack through `ScenarioHarness` (InMemoryBroker, FakeClock, the test plugin's stub
Scripted_Fallback_Policy); every control goes through the real `/ws` handler. No LLM, no
network, no credentials.
"""

from __future__ import annotations

import json

from boneyard_testkit.scenario import ScenarioHarness
from core_engine.operator.controls import UNWIRED_CONTROLS
from core_engine.recovery import RecoveryCoordinator
from core_engine.world_state.models import UnitStatus


def _cmds(h: ScenarioHarness, unit_id: str) -> list[dict]:
    return [json.loads(m.payload) for m in h.cmd_messages(f"fleet/units/{unit_id}/cmd")]


async def test_recovery_coordinator_is_wired_with_settings() -> None:
    async with ScenarioHarness(settings={"RECOVERY_WAIT_TIMEOUT_S": "45"}) as h:
        assert isinstance(h.engine.recovery, RecoveryCoordinator)
        assert h.engine.recovery.recovery_wait_timeout_s == 45.0
        assert dict(UNWIRED_CONTROLS) == {}
        assert h.engine.dashboard.pipeline.limiter.limit == h.settings.CONTROL_RATE_LIMIT


async def test_obstacle_fault_clear_obstacle_sends_automatic_recover() -> None:
    async with ScenarioHarness() as h:
        ws = await h.connect_ws()
        await ws.wait_for(lambda m: m.get("type") == "snapshot")
        # The stub policy dispatches unit1 A1 -> A2 -> B2 -> C2 -> D2; the obstacle faults it on B2_C2.
        h.simulator.place_obstacle("B2_C2")
        assert await h.simulator.trigger_alert("SHORT")
        await h.wait_until(
            lambda s: s.units["unit1"].status is UnitStatus.FAULTED and "B2_C2" in s.locked_edges,
            what="unit1 faulted on B2_C2",
        )
        assert not [c for c in _cmds(h, "unit1") if c["cmd"] == "RECOVER"]

        ws.send({"type": "op.clear_obstacle", "edge_id": "B2_C2"})
        result = await ws.wait_for(
            lambda m: m.get("type") == "control_result" and m["control"]["type"] == "op.clear_obstacle"
        )
        assert result["accepted"] is True

        # Far Node C2 is free and no Halt_Latch is set: one automatic RECOVER through the gate (10.3).
        await h.wait_until(
            lambda s: s.units["unit1"].status is UnitStatus.IDLE and s.units["unit1"].node == "C2",
            what="unit1 recovered to C2",
        )
        recovers = [c for c in _cmds(h, "unit1") if c["cmd"] == "RECOVER"]
        assert len(recovers) == 1
        assert h.snapshot().units["unit1"].recovery_pending is None
        assert h.ungated_entries() == []


async def test_estop_and_release_all_through_the_dashboard() -> None:
    async with ScenarioHarness() as h:
        ws = await h.connect_ws()
        await ws.wait_for(lambda m: m.get("type") == "snapshot")
        ws.send({"type": "fleet.halt_all"})
        result = await ws.wait_for(
            lambda m: m.get("type") == "control_result" and m["control"]["type"] == "fleet.halt_all"
        )
        assert result["accepted"] is True
        snap = h.snapshot()
        assert snap.units["unit1"].halt_latch and snap.units["unit2"].halt_latch
        assert [c["cmd"] for c in _cmds(h, "unit1")] == ["HALT"]
        assert [c["cmd"] for c in _cmds(h, "unit2")] == ["HALT"]

        ws.send({"type": "fleet.release_all"})
        result = await ws.wait_for(
            lambda m: m.get("type") == "control_result" and m["control"]["type"] == "fleet.release_all"
        )
        assert result["accepted"] is True
        snap = h.snapshot()
        assert not snap.units["unit1"].halt_latch and not snap.units["unit2"].halt_latch
        # Release sends no command (25.11).
        assert len(_cmds(h, "unit1")) == 1 and len(_cmds(h, "unit2")) == 1


async def test_incident_retry_control_reaches_the_service() -> None:
    async with ScenarioHarness() as h:
        ws = await h.connect_ws()
        await ws.wait_for(lambda m: m.get("type") == "snapshot")
        ws.send({"type": "incident.retry", "incident_id": "INC-none"})
        result = await ws.wait_for(
            lambda m: m.get("type") == "control_result" and m["control"]["type"] == "incident.retry"
        )
        assert result["accepted"] is False and result["reason_code"] == "BAD_ARGUMENT"
