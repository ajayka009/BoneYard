"""Action pipeline models (design "Action pipeline", "Actions and results", "Reason codes").

A `ToolCall` is what the Foreman_Agent (or the Core_Engine, for system actions) proposes. The
`ActionResolver` turns it into a `ProposedAction`: parsed arguments, the derived device commands,
and one command identifier per command. The Policy_Gate validates the `ProposedAction` and returns
a `ValidationResult` that carries the action's digest, so the Command_Publisher can refuse an
action whose tool, arguments, commands, or command identifiers changed after validation (6.1).

Command models are internal and deliberately permissive (`str` Unit IDs and waypoints): the gate,
not the model, rejects unknown Units, non-Grid waypoints, and non-adjacent Routes with
`INVALID_ACTION` (5.6), so property tests can present such actions to the gate. The wire format
(`contracts.messages`) stays strict.
"""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Any, Literal, Mapping, Union

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

__all__ = [
    "AuxCommand",
    "Command",
    "HaltCommand",
    "Origin",
    "ProposedAction",
    "ReasonCode",
    "RecoverCommand",
    "RouteCommand",
    "SectorCommand",
    "ToolCall",
    "ValidationResult",
    "canonical_json",
    "is_unit_command",
]

Origin = Literal["AGENT", "SYSTEM"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ReasonCode(StrEnum):
    """Every reason code of the design's reason-code table."""

    # gate
    APPROVED = "APPROVED"
    # core gate rules (5), in the 5.10 order, plus GATE_ERROR (5.11)
    INVALID_ACTION = "INVALID_ACTION"
    HALT_LATCHED = "HALT_LATCHED"  # also the Command_Publisher refusal (6.8)
    UNIT_UNAVAILABLE = "UNIT_UNAVAILABLE"
    BATTERY_LOW = "BATTERY_LOW"
    EDGE_LOCKED = "EDGE_LOCKED"
    EDGE_CONFLICT = "EDGE_CONFLICT"
    GATE_ERROR = "GATE_ERROR"
    # Core_Engine resolver (3.4)
    NO_ROUTE = "NO_ROUTE"
    # PTC_Gate (14, 15)
    ALREADY_ASSIGNED = "ALREADY_ASSIGNED"
    HANDOFF_NOT_PERMITTED = "HANDOFF_NOT_PERMITTED"
    NOT_AT_DOCK = "NOT_AT_DOCK"
    BLOCK_RESERVED = "BLOCK_RESERVED"
    BATTERY_HEAVY_MIN = "BATTERY_HEAVY_MIN"
    # UTM_Gate (16-18)
    ROUTE_INVALID = "ROUTE_INVALID"
    FLIGHT_PLAN_REQUIRED = "FLIGHT_PLAN_REQUIRED"
    ALTITUDE_CONFLICT = "ALTITUDE_CONFLICT"
    TFR_ACTIVE = "TFR_ACTIVE"
    BINGO_FUEL = "BINGO_FUEL"
    RELIEF_NOT_ON_STATION = "RELIEF_NOT_ON_STATION"
    # Command_Publisher (6)
    UNGATED_ACTION = "UNGATED_ACTION"
    PUBLISH_FAILED = "PUBLISH_FAILED"
    # Dashboard control handling and ControlService
    SIM_DISABLED = "SIM_DISABLED"
    UNAUTHORIZED = "UNAUTHORIZED"
    NOT_ALLOWED = "NOT_ALLOWED"
    BAD_ARGUMENT = "BAD_ARGUMENT"
    RATE_LIMITED = "RATE_LIMITED"
    ACCEPTED = "ACCEPTED"
    # Agent_Timeout_Causes (4.6, 4.12, 26.4, 26.7)
    LLM_ERROR = "LLM_ERROR"
    LLM_TIMEOUT = "LLM_TIMEOUT"
    TOKEN_CAP = "TOKEN_CAP"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    NO_LLM_CONFIGURED = "NO_LLM_CONFIGURED"
    # RecoveryCoordinator and release triggers (10.9, 10.11, 25.10)
    RECOVERY_BLOCKED = "RECOVERY_BLOCKED"
    RECOVERY_TIMEOUT = "RECOVERY_TIMEOUT"
    UNIT_RELEASED = "UNIT_RELEASED"


# --- Tool calls --------------------------------------------------------------


class ToolCall(_Frozen):
    """A tool name plus arguments, as proposed by the Foreman_Agent or the Core_Engine."""

    call_id: str
    tool: str
    args: Mapping[str, JsonValue] = Field(default_factory=dict)
    origin: Origin = "AGENT"


# --- Commands ----------------------------------------------------------------


class RouteCommand(_Frozen):
    cmd: Literal["ROUTE"] = "ROUTE"
    unit_id: str
    waypoints: tuple[str, ...] = Field(min_length=1)
    flight_level_ft: int | None = None
    end_action: Literal["HOLD", "LAND"] = "HOLD"


class RecoverCommand(_Frozen):
    cmd: Literal["RECOVER"] = "RECOVER"
    unit_id: str


class HaltCommand(_Frozen):
    cmd: Literal["HALT"] = "HALT"
    unit_id: str


class AuxCommand(_Frozen):
    cmd: Literal["AUX_ACTION"] = "AUX_ACTION"
    unit_id: str
    pattern: str


class SectorCommand(_Frozen):
    cmd: Literal["COMPLETE", "PAD_STATE"]
    sector: Literal["D2", "A1", "A4"]
    state: Literal["CLEAR", "INBOUND", "OCCUPIED"] | None = None


Command = Annotated[
    Union[RouteCommand, RecoverCommand, HaltCommand, AuxCommand, SectorCommand],
    Field(discriminator="cmd"),
]

UnitCommand = RouteCommand | RecoverCommand | HaltCommand | AuxCommand


def is_unit_command(c: object) -> bool:
    """True for commands published to `fleet/units/{id}/cmd`."""
    return isinstance(c, (RouteCommand, RecoverCommand, HaltCommand, AuxCommand))


# --- Proposed action and result ---------------------------------------------


def canonical_json(value: Any) -> str:
    """Compact JSON with sorted keys, used for digests."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class ProposedAction(_Frozen):
    """The validated Tool_Call of the requirements (the `tool_call` argument of `validate_action`).

    `parsed_args` is None when the arguments fail the tool's schema, the tool is unregistered, or
    a system tool was proposed without `origin=SYSTEM`; such actions derive no commands and the
    gate rejects them with `INVALID_ACTION`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    action_id: str = Field(min_length=1)
    call_id: str = ""  # the ToolCall this action was resolved from
    tool: str
    args: Mapping[str, JsonValue] = Field(default_factory=dict)
    parsed_args: BaseModel | None = None
    commands: tuple[Command, ...] = ()
    command_ids: tuple[str, ...] = ()
    origin: Origin = "AGENT"
    incident_id: str | None = None  # Concerned_Incident (streak, CMD_REJECTED mapping)
    session: str | None = None  # Operator session (E-Stop, Unit_Recover, cancel COMPLETE)

    @model_validator(mode="after")
    def _one_id_per_command(self) -> ProposedAction:
        if len(self.command_ids) != len(self.commands):
            raise ValueError(
                f"{len(self.commands)} commands but {len(self.command_ids)} command ids"
            )
        if len(set(self.command_ids)) != len(self.command_ids):
            raise ValueError("command ids must be distinct")
        return self

    def digest(self) -> str:
        """sha256 over canonical JSON of (tool, args, commands, command_ids) (6.1)."""
        payload = {
            "tool": self.tool,
            "args": dict(self.args),
            "commands": [c.model_dump(mode="json") for c in self.commands],
            "command_ids": list(self.command_ids),
        }
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class ValidationResult(_Frozen):
    """The Policy_Gate output (5.1): one reason code, `APPROVED` exactly when approved."""

    approved: bool
    reason_code: ReasonCode
    message: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    action_digest: str = Field(min_length=1)

    @model_validator(mode="after")
    def _approved_iff_code(self) -> ValidationResult:
        if self.approved != (self.reason_code is ReasonCode.APPROVED):
            raise ValueError("reason_code must be APPROVED exactly when approved is true")
        return self
