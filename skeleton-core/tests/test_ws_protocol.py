"""Unit tests for the Dashboard WebSocket protocol models (task 10.1; 11.7, 12.4, 25.8)."""

from __future__ import annotations

import json

import pytest
from pydantic import TypeAdapter, ValidationError

from core_engine.actions.models import ReasonCode
from core_engine.agent.fallback import AgentMode, EngineStatus, ModeReason
from core_engine.agent.graph import TraceItem
from core_engine.settings import RunMode
from ui_components.protocol import (
    CONTROL_ALLOW_LIST,
    CONTROL_TYPES,
    E_STOP_CONTROLS,
    OPERATOR_CONTROLS,
    SIM_CONTROLS,
    AuthMessage,
    ControlArgumentError,
    ControlResultMessage,
    EngineStatusPayload,
    HaltTraceData,
    HelloMessage,
    IncidentCancelControl,
    ServerMessage,
    SimSetBatteryControl,
    TraceMessage,
    UnitHaltControl,
    is_allowed,
    message_type,
    parse_control,
    trace_entry_from_item,
)

HARDWARE_ALLOWED = {
    "op.clear_obstacle",
    "op.restore_unit",
    "incident.retry",
    "incident.cancel",
    "unit.halt",
    "fleet.halt_all",
    "unit.recover",
    "unit.release",
    "fleet.release_all",
}
SIM_ONLY = {
    "sim.trigger_alert",
    "sim.place_obstacle",
    "sim.kill_unit",
    "sim.reconnect_unit",
    "sim.set_battery",
    "sim.reset",
    "sim.run_scenario",
    "sim.cancel_scenario",
}


def test_allow_list_per_run_mode() -> None:
    assert CONTROL_ALLOW_LIST[RunMode.HARDWARE] == HARDWARE_ALLOWED
    assert CONTROL_ALLOW_LIST[RunMode.SIM] == HARDWARE_ALLOWED | SIM_ONLY
    assert SIM_CONTROLS == SIM_ONLY
    assert OPERATOR_CONTROLS == HARDWARE_ALLOWED
    assert E_STOP_CONTROLS == {"unit.halt", "fleet.halt_all"}
    assert CONTROL_TYPES == HARDWARE_ALLOWED | SIM_ONLY
    assert "auth" not in CONTROL_TYPES
    assert not is_allowed("sim.reset", RunMode.HARDWARE)
    assert is_allowed("unit.halt", RunMode.HARDWARE)
    assert not is_allowed("nope", RunMode.SIM)


@pytest.mark.parametrize("raw", [None, 3, "x", [], {}, {"type": 7}, {"kind": "unit.halt"}])
def test_message_type_requires_string_type(raw: object) -> None:
    assert message_type(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "op.clear_obstacle", "edge_id": "B2_C2"},
        {"type": "op.restore_unit", "unit_id": "unit1", "node": "A2"},
        {"type": "sim.trigger_alert", "trigger": "LONG"},
        {"type": "sim.place_obstacle", "edge_id": "A1_A2"},
        {"type": "sim.kill_unit", "unit_id": "unit2"},
        {"type": "sim.reconnect_unit", "unit_id": "unit2"},
        {"type": "sim.set_battery", "unit_id": "unit1", "level": 0},
        {"type": "sim.set_battery", "unit_id": "unit1", "level": 100},
        {"type": "sim.reset"},
        {"type": "incident.retry", "incident_id": "INC-r1-1"},
        {"type": "incident.cancel", "incident_id": "INC-r1-1", "reason": "x" * 200},
        {"type": "unit.halt", "unit_id": "unit1"},
        {"type": "fleet.halt_all"},
        {"type": "unit.recover", "unit_id": "unit2"},
        {"type": "unit.release", "unit_id": "unit2"},
        {"type": "fleet.release_all"},
    ],
)
def test_valid_controls_parse(raw: dict) -> None:
    parsed = parse_control(raw)
    assert not isinstance(parsed, ControlArgumentError)
    assert parsed.model_dump(mode="json") == raw


@pytest.mark.parametrize(
    ("raw", "argument"),
    [
        ({"type": "op.clear_obstacle", "edge_id": "A1_C1"}, "edge_id"),
        ({"type": "op.restore_unit", "unit_id": "unit1", "node": "E1"}, "node"),
        ({"type": "sim.trigger_alert", "trigger": "MEDIUM"}, "trigger"),
        ({"type": "sim.kill_unit", "unit_id": "unit3"}, "unit_id"),
        ({"type": "sim.reconnect_unit", "unit_id": "unit3"}, "unit_id"),
        ({"type": "sim.reconnect_unit"}, "unit_id"),
        ({"type": "sim.set_battery", "unit_id": "unit1", "level": 101}, "level"),
        ({"type": "sim.set_battery", "unit_id": "unit1", "level": -1}, "level"),
        ({"type": "sim.set_battery", "unit_id": "unit1", "level": 50.0}, "level"),
        ({"type": "sim.set_battery", "unit_id": "unit1", "level": "50"}, "level"),
        ({"type": "sim.set_battery", "unit_id": "unit1", "level": True}, "level"),
        ({"type": "incident.retry"}, "incident_id"),
        ({"type": "incident.cancel", "incident_id": "I", "reason": ""}, "reason"),
        ({"type": "incident.cancel", "incident_id": "I", "reason": "   "}, "reason"),
        ({"type": "incident.cancel", "incident_id": "I", "reason": "x" * 201}, "reason"),
        ({"type": "unit.halt"}, "unit_id"),
        ({"type": "unit.release", "unit_id": 1}, "unit_id"),
        ({"type": "fleet.halt_all", "unit_id": "unit1"}, "unit_id"),
    ],
)
def test_bad_arguments_name_the_argument(raw: dict, argument: str) -> None:
    result = parse_control(raw)
    assert isinstance(result, ControlArgumentError)
    assert result.reason_code is ReasonCode.BAD_ARGUMENT
    assert result.argument == argument
    assert argument in result.message


@pytest.mark.parametrize("raw", [{"type": "nope"}, {"type": "auth", "token": "t"}, {}])
def test_unknown_types_are_not_parsed_as_controls(raw: dict) -> None:
    with pytest.raises(ValueError):
        parse_control(raw)


def test_controls_are_frozen() -> None:
    c = UnitHaltControl(unit_id="unit1")
    with pytest.raises(ValidationError):
        c.unit_id = "unit2"  # type: ignore[misc]
    assert SimSetBatteryControl(unit_id="unit1", level=5).type == "sim.set_battery"
    assert IncidentCancelControl(incident_id="I", reason=" ok ").reason == " ok "
    assert AuthMessage(token="secret").type == "auth"


def test_server_messages_round_trip_through_json() -> None:
    adapter = TypeAdapter(ServerMessage)
    status = EngineStatusPayload.from_status(
        EngineStatus(AgentMode.SCRIPTED_FALLBACK, ModeReason.NO_LLM_CONFIGURED, at=0.0)
    )
    hello = HelloMessage(
        app="Drone_DFR_UTM",
        run_mode=RunMode.SIM,
        aliases={"unit1": "DFR-Scout-01", "unit2": "DFR-Relief-02"},
        theme_url="/app/theme.css",
        panels=("/app/panels.js",),
        engine_status=status,
        control_labels={"sim.place_obstacle": "Inject DAA conflict"},
    )
    result = ControlResultMessage(
        accepted=False,
        control={"type": "unit.release", "unit_id": "unit1"},
        reason_code=ReasonCode.BAD_ARGUMENT,
        message="unit1 has no Halt_Latch set",
    )
    for msg in (hello, result):
        wire = msg.model_dump_json()
        assert json.loads(wire)["type"] == msg.type
        assert adapter.validate_json(wire) == msg
    assert json.loads(hello.model_dump_json())["control_labels"] == {
        "sim.place_obstacle": "Inject DAA conflict"
    }
    assert HelloMessage(
        app="A", run_mode=RunMode.SIM, aliases={}, theme_url=None, engine_status=status
    ).control_labels == {}
    # Fallback mode names no LLM, so the provider and model are null on the wire (30.4).
    assert json.loads(hello.model_dump_json())["engine_status"] == {
        "agent_mode": "SCRIPTED_FALLBACK",
        "reason": "NO_LLM_CONFIGURED",
        "llm_provider": None,
        "llm_model": None,
    }


def test_trace_entries_from_items_and_halt_entries() -> None:
    item = TraceItem(
        kind="validation_result",
        at=12.5,
        incident_id="INC-r1-1",
        data={"approved": False, "reason_code": ReasonCode.EDGE_LOCKED, "message": "locked"},
    )
    entry = trace_entry_from_item(item, seq=3)
    assert entry.data == {"approved": False, "reason_code": "EDGE_LOCKED", "message": "locked"}
    wire = TraceMessage(entry=entry).model_dump_json()
    assert TypeAdapter(ServerMessage).validate_json(wire).entry == entry

    halt = HaltTraceData(unit_id="unit2", session="s-1", command_id="r1-000040")
    assert halt.model_dump() == {"unit_id": "unit2", "session": "s-1", "command_id": "r1-000040"}
