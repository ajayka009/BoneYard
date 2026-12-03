"""Unit tests for the Message_Codec and typed messages (task 2.2).

The golden vectors in `contracts/vectors/` drive most cases. The round-trip and invalid-payload
property tests are tasks 2.3 and 2.4.
"""
from __future__ import annotations

import json
from importlib.resources import files
from typing import Any

import pytest
from contracts.codec import MAX_PAYLOAD_BYTES, CodecError, MessageCodec, parse_topic, topic_for
from contracts.messages import (
    CompleteCmd,
    FaultObstacle,
    HaltCmd,
    Halted,
    PadStateCmd,
    RouteCmd,
    SectorAlert,
    StatusOffline,
    Telemetry,
)
from pydantic import ValidationError

KINDS = ["telemetry", "event", "unit-cmd", "sector-alert", "sector-cmd"]
VECTORS_DIR = files("contracts") / "vectors"
codec = MessageCodec()


def _cases(validity: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for kind in KINDS:
        doc = json.loads((VECTORS_DIR / kind / f"{validity}.json").read_text(encoding="utf-8"))
        out.extend({**case, "kind": kind} for case in doc["cases"])
    return out


def _raw(case: dict[str, Any]) -> bytes:
    if "payload_raw" in case:
        return case["payload_raw"].encode("utf-8")
    return json.dumps(case["payload"]).encode("utf-8")


def _ids(case: dict[str, Any]) -> str:
    return f"{case['kind']}:{case['name']}"


# --- golden vectors -------------------------------------------------------------


@pytest.mark.parametrize("case", _cases("valid"), ids=_ids)
def test_valid_vector_parses_and_round_trips(case: dict[str, Any]) -> None:
    message = codec.parse(case["topic"], _raw(case))
    assert not isinstance(message, CodecError), str(message)
    assert topic_for(message) == case["topic"]
    payload = codec.serialize(case["topic"], message)
    assert isinstance(payload, bytes), str(payload)
    assert codec.parse(case["topic"], payload) == message


@pytest.mark.parametrize("case", _cases("invalid"), ids=_ids)
def test_invalid_vector_is_rejected_naming_the_field(case: dict[str, Any]) -> None:
    error = codec.parse(case["topic"], _raw(case))
    assert isinstance(error, CodecError), error
    assert error.topic == case["topic"]
    assert error.failure == case["failure"], str(error)
    assert error.field == case.get("field"), str(error)
    assert error.field_or_failure_type == case.get("field", case["failure"])


# --- parse pipeline -----------------------------------------------------------


def test_payload_at_size_limit_is_accepted_and_over_limit_rejected() -> None:
    body = json.dumps(
        {"schema": "boneyard/sector-alert/v1", "sector": "D2", "trigger": "SHORT", "ts_ms": 1}
    )
    padded = body[:-1] + " " * (MAX_PAYLOAD_BYTES - len(body)) + "}"
    assert len(padded.encode()) == MAX_PAYLOAD_BYTES
    assert isinstance(codec.parse("fleet/sectors/D2/alert", padded.encode()), SectorAlert)
    over = codec.parse("fleet/sectors/D2/alert", (padded + " ").encode())
    assert isinstance(over, CodecError)
    assert (over.failure, over.field_or_failure_type) == ("size", "size")


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff\xfe",  # not UTF-8
        b'{"ts_ms": NaN}',
        b'{"schema": "boneyard/sector-alert/v1", "schema": "boneyard/sector-alert/v1"}',
        b"42",
    ],
    ids=["not_utf8", "nan", "duplicate_key", "number"],
)
def test_non_object_or_non_standard_json_is_a_json_error(raw: bytes) -> None:
    error = codec.parse("fleet/sectors/D2/alert", raw)
    assert isinstance(error, CodecError)
    assert error.failure == "json"
    assert error.field is None


@pytest.mark.parametrize(
    "topic", ["fleet/units/unit1/status", "fleet/units/unit1/event/x", "devices/unit1/event", ""]
)
def test_unknown_topic_pattern_is_rejected(topic: str) -> None:
    error = parse_topic(topic)
    assert isinstance(error, CodecError)
    assert error.failure == "topic"


def test_missing_schema_field_is_a_version_error() -> None:
    error = codec.parse("fleet/sectors/D2/alert", b'{"sector":"D2","trigger":"SHORT","ts_ms":1}')
    assert isinstance(error, CodecError)
    assert (error.failure, error.field) == ("version", "schema")


def test_schema_of_another_topic_kind_is_a_version_error() -> None:
    payload = b'{"schema":"boneyard/telemetry/v1","sector":"D2","trigger":"SHORT","ts_ms":1}'
    error = codec.parse("fleet/sectors/D2/alert", payload)
    assert isinstance(error, CodecError)
    assert (error.failure, error.field) == ("version", "schema")


def test_fault_obstacle_with_unknown_edge_still_parses() -> None:
    # 1.10: the World_State_Graph needs the report to fault the Unit even without a valid Edge.
    message = codec.parse(
        "fleet/units/unit1/event",
        b'{"schema":"boneyard/event/v1","unit_id":"unit1","seq":1,"ts_ms":1,'
        b'"type":"FAULT_OBSTACLE","edge_id":"Z9_Z8","node":"A1","flight_level_ft":null,'
        b'"cause":"TOF_ERROR"}',
    )
    assert isinstance(message, FaultObstacle)
    assert message.edge_id == "Z9_Z8"


def test_route_defaults_apply_when_fields_absent() -> None:
    message = codec.parse(
        "fleet/units/unit1/cmd",
        b'{"schema":"boneyard/unit-cmd/v1","unit_id":"unit1","command_id":"c-1","cmd":"ROUTE",'
        b'"waypoints":["A1","A2"]}',
    )
    assert message == RouteCmd(unit_id="unit1", command_id="c-1", waypoints=("A1", "A2"))
    assert isinstance(message, RouteCmd)
    assert (message.flight_level_ft, message.end_action) == (None, "HOLD")


def test_parsed_message_types_follow_the_discriminator() -> None:
    halted = codec.parse(
        "fleet/units/unit2/event",
        b'{"schema":"boneyard/event/v1","unit_id":"unit2","seq":31,"ts_ms":96020,"type":"HALTED",'
        b'"command_id":"r-000040","node":"B3","edge_id":"B3_C3","flight_level_ft":300}',
    )
    assert isinstance(halted, Halted) and halted.edge_id == "B3_C3"
    pad = codec.parse(
        "fleet/sectors/A1/cmd",
        b'{"schema":"boneyard/sector-cmd/v1","sector":"A1","command_id":"c-2","cmd":"PAD_STATE",'
        b'"state":"INBOUND"}',
    )
    assert isinstance(pad, PadStateCmd) and pad.state == "INBOUND"


# --- serialize --------------------------------------------------------------------


def test_serialize_is_compact_sorted_and_declares_its_schema() -> None:
    payload = codec.serialize(
        "fleet/units/unit2/cmd", HaltCmd(unit_id="unit2", command_id="r7f3a91c2-000040")
    )
    assert payload == (
        b'{"cmd":"HALT","command_id":"r7f3a91c2-000040","schema":"boneyard/unit-cmd/v1",'
        b'"unit_id":"unit2"}'
    )


def test_serialize_last_will_keeps_null_sequence_fields() -> None:
    payload = codec.serialize("fleet/units/unit1/event", StatusOffline(unit_id="unit1", lwt=True))
    assert isinstance(payload, bytes)
    assert json.loads(payload) == {
        "schema": "boneyard/event/v1", "unit_id": "unit1", "seq": None, "ts_ms": None,
        "type": "STATUS_OFFLINE", "lwt": True,
    }


def test_serialize_rejects_a_message_that_violates_its_schema() -> None:
    bad = RouteCmd.model_construct(
        schema_id="boneyard/unit-cmd/v1", unit_id="unit1", command_id="c-1", cmd="ROUTE",
        waypoints=(), flight_level_ft=None, end_action="HOLD",
    )
    error = codec.serialize("fleet/units/unit1/cmd", bad)
    assert isinstance(error, CodecError)
    assert (error.failure, error.field) == ("schema", "waypoints")


def test_serialize_rejects_complete_for_a_pad() -> None:
    bad = CompleteCmd.model_construct(
        schema_id="boneyard/sector-cmd/v1", command_id="c-1", sector="A1", cmd="COMPLETE"
    )
    error = codec.serialize("fleet/sectors/A1/cmd", bad)
    assert isinstance(error, CodecError)
    assert (error.failure, error.field) == ("schema", "sector")


def test_serialize_rejects_wrong_topic_for_the_message() -> None:
    telemetry = Telemetry(
        unit_id="unit1", seq=1, ts_ms=1, node="A1", edge_id="", status="IDLE",
        battery_pct=90, flight_level_ft=None,
    )
    wrong_kind = codec.serialize("fleet/units/unit1/event", telemetry)
    assert isinstance(wrong_kind, CodecError) and wrong_kind.field == "schema"
    wrong_unit = codec.serialize("fleet/units/unit2/telemetry", telemetry)
    assert isinstance(wrong_unit, CodecError)
    assert (wrong_unit.failure, wrong_unit.field) == ("topic", "unit_id")


def test_messages_are_frozen_and_reject_unknown_fields() -> None:
    halt = HaltCmd(unit_id="unit1", command_id="c-1")
    with pytest.raises(ValidationError):
        halt.unit_id = "unit2"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        HaltCmd(unit_id="unit1", command_id="c-1", waypoints=["A1"])  # type: ignore[call-arg]
