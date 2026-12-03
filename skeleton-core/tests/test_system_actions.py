"""Tests for pad state derivation and the SystemActionScheduler (task 11.2, Requirements 6.7, 8.9).

Full SIM stack on an InMemoryBroker and a FakeClock; no LLM, no network, no credentials.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from boneyard_testkit.scenario import ScenarioHarness
from core_engine.actions.models import ReasonCode
from core_engine.pads import pad_state, pad_states
from core_engine.world_state.models import ActiveRoute, UnitStatus, WorldSnapshot, initial_snapshot


def _with(snap: WorldSnapshot, unit_id: str, **changes: Any) -> WorldSnapshot:
    u = snap.units[unit_id].model_copy(update=changes)  # type: ignore[index]
    return snap.model_copy(update={"units": {**snap.units, unit_id: u}})


def _away(snap: WorldSnapshot) -> WorldSnapshot:
    """Both Units parked away from the pads."""
    return _with(_with(snap, "unit1", node="B2"), "unit2", node="C3")


# --- pad_state (pure) --------------------------------------------------------------------


def test_initial_state_both_pads_occupied() -> None:
    assert pad_states(initial_snapshot(), {"A1", "A4"}) == {"A1": "OCCUPIED", "A4": "OCCUPIED"}


def test_clear_when_no_unit_and_no_landing_route() -> None:
    assert pad_state(_away(initial_snapshot()), "A1") == "CLEAR"


def test_airborne_unit_over_pad_does_not_occupy_it() -> None:
    s = _with(_away(initial_snapshot()), "unit1", node="A1", flight_level_ft=150)
    assert pad_state(s, "A1") == "CLEAR"


def test_moving_or_on_edge_unit_does_not_occupy_pad() -> None:
    base = _away(initial_snapshot())
    assert pad_state(_with(base, "unit1", node="A1", status=UnitStatus.MOVING), "A1") == "CLEAR"
    assert pad_state(_with(base, "unit1", node="A1", edge="A1_A2"), "A1") == "CLEAR"


def test_offline_unit_stopped_on_pad_occupies_it() -> None:
    s = _with(_away(initial_snapshot()), "unit2", node="A4", status=UnitStatus.OFFLINE)
    assert pad_state(s, "A4") == "OCCUPIED"


def test_inbound_for_incomplete_land_route_to_pad() -> None:
    land = ActiveRoute(command_id="r-000001", waypoints=("B2", "A2", "A1"), flight_level_ft=150, end_action="LAND")
    s = _with(_away(initial_snapshot()), "unit1", status=UnitStatus.MOVING, flight_level_ft=150, active_route=land)
    assert pad_state(s, "A1") == "INBOUND"
    assert pad_state(s, "A4") == "CLEAR"
    hold = land.model_copy(update={"end_action": "HOLD"})
    assert pad_state(_with(s, "unit1", active_route=hold), "A1") == "CLEAR"


def test_occupied_wins_over_inbound() -> None:
    land = ActiveRoute(command_id="r-000001", waypoints=("B4", "A4"), flight_level_ft=300, end_action="LAND")
    s = _with(initial_snapshot(), "unit1", node="B4", status=UnitStatus.MOVING, flight_level_ft=300, active_route=land)
    assert pad_state(s, "A4") == "OCCUPIED"  # unit2 is landed at A4


def test_non_pad_node_is_refused() -> None:
    with pytest.raises(ValueError):
        pad_state(initial_snapshot(), "D2")


# --- SystemActionScheduler (full stack) -----------------------------------------------------


def _pad_cmds(h: ScenarioHarness, pad: str) -> list[dict[str, Any]]:
    out = []
    for m in h.cmd_messages(f"fleet/sectors/{pad}/cmd"):
        payload = getattr(m, "payload", m)
        out.append(json.loads(payload) if isinstance(payload, (bytes, str)) else payload)
    return out


async def test_startup_pad_state_published_through_gate() -> None:
    async with ScenarioHarness(settings={"VERTIPORT_PADS": "A1,A4"}) as h:
        await h.advance(0.5)
        assert h.engine.system_actions.sent_pad_states == {"A1": "OCCUPIED", "A4": "OCCUPIED"}
        for pad in ("A1", "A4"):
            cmds = _pad_cmds(h, pad)
            assert [c["state"] for c in cmds] == ["OCCUPIED"]
            assert h.simulator.pads[pad].led == "RED"
        assert h.ungated_entries() == []


async def test_pad_state_follows_departure_and_is_sent_only_on_change() -> None:
    async with ScenarioHarness(settings={"VERTIPORT_PADS": "A1,A4"}) as h:
        await h.advance(0.5)
        assert await h.simulator.trigger_alert("SHORT")  # the test plugin dispatches unit1 to D2
        await h.wait_until(lambda s: s.units["unit1"].node == "D2", what="unit1 at D2")
        await h.advance(0.5)
        assert [c["state"] for c in _pad_cmds(h, "A1")] == ["OCCUPIED", "CLEAR"]
        assert h.simulator.pads["A1"].led == "GREEN"
        assert [c["state"] for c in _pad_cmds(h, "A4")] == ["OCCUPIED"]  # unchanged: not resent
        assert h.ungated_entries() == []


async def test_no_pads_configured_publishes_no_pad_state() -> None:
    async with ScenarioHarness() as h:
        await h.advance(0.5)
        assert h.engine.system_actions.pads == ()
        assert _pad_cmds(h, "A1") == [] and _pad_cmds(h, "A4") == []


async def test_sector_complete_on_request() -> None:
    async with ScenarioHarness() as h:
        out = await h.engine.system_actions.request_sector_complete("D2")
        assert out.published and len(out.command_ids) == 1
        cmds = _pad_cmds(h, "D2")
        assert len(cmds) == 1 and cmds[0]["cmd"] == "COMPLETE"
        assert cmds[0]["command_id"] == out.command_ids[0]


async def test_rejected_system_action_publishes_nothing() -> None:
    async with ScenarioHarness() as h:
        out = await h.engine.system_actions.submit("__pad_state__", {"pad": "D2", "state": "CLEAR"})
        assert not out.published and out.reason_code is ReasonCode.INVALID_ACTION
        out = await h.engine.system_actions.submit("__sector_complete__", {"sector": "A1"})
        assert out.reason_code is ReasonCode.INVALID_ACTION
        assert h.cmd_messages("fleet/sectors/+/cmd") == []
