"""Typed MQTT messages for the five topic kinds (Requirement 2, design "MQTT topics and schemas").

The JSON Schemas in `contracts/schemas/` are the language-neutral contract. These Pydantic v2
models mirror them so the rest of the Core_Engine works with typed, immutable objects. The
Message_Codec (`contracts.codec`) always validates against the JSON Schema first and only then
builds a model, so the schema stays the single source of truth for what is on the wire.

Every model is frozen and rejects unknown fields. The wire field `schema` is held as
`schema_id` because `schema` shadows a `BaseModel` attribute; it is read and written under the
alias `schema`.
"""
from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# --- shared value types (defs.v1.json) ---------------------------------------

NodeName = Literal[
    "A1", "A2", "A3", "A4",
    "B1", "B2", "B3", "B4",
    "C1", "C2", "C3", "C4",
    "D1", "D2", "D3", "D4",
]
EdgeId = Literal[
    "A1_A2", "A1_B1", "A2_A3", "A2_B2", "A3_A4", "A3_B3", "A4_B4",
    "B1_B2", "B1_C1", "B2_B3", "B2_C2", "B3_B4", "B3_C3", "B4_C4",
    "C1_C2", "C1_D1", "C2_C3", "C2_D2", "C3_C4", "C3_D3", "C4_D4",
    "D1_D2", "D2_D3", "D3_D4",
]
EdgeIdOrEmpty = EdgeId | Literal[""]
# FAULT_OBSTACLE may name an empty or unknown Edge; the World_State_Graph still faults the
# Unit and adds no lock (1.10), so the codec must let such reports through.
ReportedEdgeId = Annotated[str, StringConstraints(max_length=16, pattern=r"^[A-Za-z0-9_]*$")]
UnitId = Literal["unit1", "unit2"]
FlightLevel = Annotated[int, Field(ge=0, le=10_000)] | None
CommandId = Annotated[
    str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$")
]
Seq = Annotated[int, Field(ge=0)]
TsMs = Annotated[int, Field(ge=0)]
BatteryPct = Annotated[int, Field(ge=0, le=100)]
DeviceUnitStatus = Literal["IDLE", "MOVING", "FAULTED"]

TELEMETRY_V1: Final = "boneyard/telemetry/v1"
EVENT_V1: Final = "boneyard/event/v1"
UNIT_CMD_V1: Final = "boneyard/unit-cmd/v1"
SECTOR_ALERT_V1: Final = "boneyard/sector-alert/v1"
SECTOR_CMD_V1: Final = "boneyard/sector-cmd/v1"


class _Message(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_by_alias=True,
        validate_by_name=True,
        serialize_by_alias=True,
    )


# --- telemetry: fleet/units/{id}/telemetry ------------------------------------


class Telemetry(_Message):
    schema_id: Literal["boneyard/telemetry/v1"] = Field(default=TELEMETRY_V1, alias="schema")
    unit_id: UnitId
    seq: Seq
    ts_ms: TsMs
    node: NodeName
    edge_id: EdgeIdOrEmpty
    status: DeviceUnitStatus
    battery_pct: BatteryPct
    flight_level_ft: FlightLevel


# --- events: fleet/units/{id}/event ------------------------------------------


class _Event(_Message):
    schema_id: Literal["boneyard/event/v1"] = Field(default=EVENT_V1, alias="schema")
    unit_id: UnitId
    seq: Seq
    ts_ms: TsMs


class NodeReached(_Event):
    type: Literal["NODE_REACHED"] = "NODE_REACHED"
    node: NodeName


class RouteComplete(_Event):
    type: Literal["ROUTE_COMPLETE"] = "ROUTE_COMPLETE"
    command_id: CommandId
    node: NodeName


FaultCause = Literal[
    "TOF_OBSTACLE", "TOF_ERROR", "LINE_LOST", "SIM_OBSTACLE", "MAV_COLLISION", "MAV_DISTANCE"
]


class FaultObstacle(_Event):
    type: Literal["FAULT_OBSTACLE"] = "FAULT_OBSTACLE"
    edge_id: ReportedEdgeId
    node: NodeName
    flight_level_ft: FlightLevel
    cause: FaultCause


CmdRejectedReason = Literal[
    "SCHEMA", "NOT_AT_START", "NOT_ADJACENT", "BUSY", "UNIT_FAULTED", "NOT_FAULTED",
    "UNSUPPORTED_PATTERN", "NO_FLIGHT_LEVEL", "POSITION_LOST", "MAV_NACK",
]


class CmdRejected(_Event):
    type: Literal["CMD_REJECTED"] = "CMD_REJECTED"
    command_id: CommandId
    reason: CmdRejectedReason


class Recovered(_Event):
    type: Literal["RECOVERED"] = "RECOVERED"
    node: NodeName


class Halted(_Event):
    """Answer to a HALT (7.14). `edge_id` is empty when stopped at a Node; no `cause` (7.16)."""

    type: Literal["HALTED"] = "HALTED"
    command_id: CommandId
    node: NodeName
    edge_id: EdgeIdOrEmpty
    flight_level_ft: FlightLevel


class AuxDone(_Event):
    type: Literal["AUX_DONE"] = "AUX_DONE"
    command_id: CommandId


class PositionLost(_Event):
    type: Literal["POSITION_LOST"] = "POSITION_LOST"


class StatusOffline(_Message):
    """Last Will (`lwt=True`) or bridge heartbeat loss (`lwt=False`). No sequence number (1.3)."""

    schema_id: Literal["boneyard/event/v1"] = Field(default=EVENT_V1, alias="schema")
    unit_id: UnitId
    seq: None = None
    ts_ms: None = None
    type: Literal["STATUS_OFFLINE"] = "STATUS_OFFLINE"
    lwt: bool


Event = Annotated[
    NodeReached | RouteComplete | FaultObstacle | CmdRejected | Recovered | Halted | AuxDone
    | PositionLost | StatusOffline,
    Field(discriminator="type"),
]


# --- unit commands: fleet/units/{id}/cmd -------------------------------------


class _UnitCmd(_Message):
    schema_id: Literal["boneyard/unit-cmd/v1"] = Field(default=UNIT_CMD_V1, alias="schema")
    unit_id: UnitId
    command_id: CommandId


class RouteCmd(_UnitCmd):
    """`flight_level_ft` None means a ground Route; `end_action` defaults to HOLD (2.11)."""

    cmd: Literal["ROUTE"] = "ROUTE"
    waypoints: Annotated[tuple[NodeName, ...], Field(min_length=1, max_length=16)]
    flight_level_ft: FlightLevel = None
    end_action: Literal["HOLD", "LAND"] = "HOLD"


class HaltCmd(_UnitCmd):
    cmd: Literal["HALT"] = "HALT"


class RecoverCmd(_UnitCmd):
    cmd: Literal["RECOVER"] = "RECOVER"


class AuxActionCmd(_UnitCmd):
    cmd: Literal["AUX_ACTION"] = "AUX_ACTION"
    pattern: Literal["BEACON", "STROBE", "SOS"]


UnitCommand = Annotated[
    RouteCmd | HaltCmd | RecoverCmd | AuxActionCmd, Field(discriminator="cmd")
]


# --- sector alerts: fleet/sectors/{zone}/alert --------------------------------


class SectorAlert(_Message):
    schema_id: Literal["boneyard/sector-alert/v1"] = Field(default=SECTOR_ALERT_V1, alias="schema")
    sector: Literal["D2"]
    trigger: Literal["SHORT", "LONG"]
    ts_ms: TsMs


# --- sector commands: fleet/sectors/{zone}/cmd --------------------------------


class _SectorCmd(_Message):
    schema_id: Literal["boneyard/sector-cmd/v1"] = Field(default=SECTOR_CMD_V1, alias="schema")
    command_id: CommandId


class CompleteCmd(_SectorCmd):
    """Turns the D2 wayside LED green (8.4). Valid only for D2."""

    sector: Literal["D2"] = "D2"
    cmd: Literal["COMPLETE"] = "COMPLETE"


class PadStateCmd(_SectorCmd):
    """Vertiport_Pad LED state (8.8). Valid only for A1 and A4."""

    sector: Literal["A1", "A4"]
    cmd: Literal["PAD_STATE"] = "PAD_STATE"
    state: Literal["CLEAR", "INBOUND", "OCCUPIED"]


SectorCommand = Annotated[CompleteCmd | PadStateCmd, Field(discriminator="cmd")]

EventMessage = (
    NodeReached | RouteComplete | FaultObstacle | CmdRejected | Recovered | Halted | AuxDone
    | PositionLost | StatusOffline
)
UnitCommandMessage = RouteCmd | HaltCmd | RecoverCmd | AuxActionCmd
SectorCommandMessage = CompleteCmd | PadStateCmd
TypedMessage = (
    Telemetry | EventMessage | UnitCommandMessage | SectorAlert | SectorCommandMessage
)

__all__ = [
    "EVENT_V1",
    "SECTOR_ALERT_V1",
    "SECTOR_CMD_V1",
    "TELEMETRY_V1",
    "UNIT_CMD_V1",
    "AuxActionCmd",
    "AuxDone",
    "BatteryPct",
    "CmdRejected",
    "CmdRejectedReason",
    "CommandId",
    "CompleteCmd",
    "DeviceUnitStatus",
    "EdgeId",
    "EdgeIdOrEmpty",
    "Event",
    "EventMessage",
    "FaultCause",
    "FaultObstacle",
    "FlightLevel",
    "HaltCmd",
    "Halted",
    "NodeName",
    "NodeReached",
    "PadStateCmd",
    "PositionLost",
    "RecoverCmd",
    "Recovered",
    "ReportedEdgeId",
    "RouteCmd",
    "RouteComplete",
    "SectorAlert",
    "SectorCommand",
    "SectorCommandMessage",
    "Seq",
    "StatusOffline",
    "Telemetry",
    "TsMs",
    "TypedMessage",
    "UnitCommand",
    "UnitCommandMessage",
    "UnitId",
]
