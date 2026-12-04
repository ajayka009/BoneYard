"""Dashboard WebSocket protocol models (design "Dashboard server and ui_components").

Every WebSocket message is a JSON object with a string ``type`` field.

Server -> client: ``hello``, ``snapshot``, ``delta``, ``trace``, ``trace_reset``,
``control_result``, ``engine_status``, ``scenario_status``, ``tick``.

Client -> server: the ``auth`` handshake (HARDWARE only, first message) and the controls of the
design's control table, each with a Pydantic argument model. ``CONTROL_ALLOW_LIST`` maps each
Run_Mode to its Control_Allow_List (11.7): the Operator_Actions are allowed in both modes, the
``sim.*`` Judge_Control_Bar controls only in SIM.

This module only defines message shapes and the static allow-list. The staged handling
(rate limit, allow-list, authentication, argument parsing) lives in the server, and the
state-dependent validation (unknown Incident, unlatched Unit, ...) in ``ControlService``.
The scenario controls ``sim.run_scenario`` and ``sim.cancel_scenario`` are ``sim.*`` controls:
SIM only (``SIM_DISABLED`` in HARDWARE, 11.5) and counted by the rate limit like every other
non-E_Stop control. ``hello`` and ``snapshot`` carry the Demo_Scenario_Spec catalogue and the
current Scenario_Status (22.13).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictInt,
    StrictStr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from contracts.messages import EdgeId, NodeName, UnitId
from core_engine.actions.models import ReasonCode
from core_engine.agent.fallback import AgentMode, EngineStatus, ModeReason
from core_engine.agent.graph import TraceItem
from core_engine.settings import RunMode

__all__ = [
    "AUTH_TYPE",
    "CONTROL_ALLOW_LIST",
    "CONTROL_MODELS",
    "CONTROL_TYPES",
    "E_STOP_CONTROLS",
    "OPERATOR_CONTROLS",
    "SIM_CONTROLS",
    "AuthMessage",
    "ClearObstacleControl",
    "ClientControl",
    "ControlArgumentError",
    "ControlResultMessage",
    "DeltaChange",
    "DeltaMessage",
    "EngineStatusMessage",
    "EngineStatusPayload",
    "FleetHaltAllControl",
    "FleetReleaseAllControl",
    "HaltTraceData",
    "HelloMessage",
    "IncidentCancelControl",
    "IncidentRetryControl",
    "RecoveryPendingTraceData",
    "IDLE_SCENARIO_STATUS",
    "RestoreUnitControl",
    "ScenarioCatalogueEntry",
    "ScenarioStatusMessage",
    "ScenarioStatusPayload",
    "ServerMessage",
    "SimCancelScenarioControl",
    "SimKillUnitControl",
    "SimReconnectUnitControl",
    "SimRunScenarioControl",
    "SimPlaceObstacleControl",
    "SimResetControl",
    "SimSetBatteryControl",
    "SimTriggerAlertControl",
    "SnapshotMessage",
    "TickMessage",
    "TraceEntry",
    "TraceMessage",
    "TraceResetMessage",
    "UnitHaltControl",
    "UnitRecoverControl",
    "UnitReleaseControl",
    "is_allowed",
    "message_type",
    "parse_control",
    "trace_entry_from_item",
]


class _Msg(BaseModel):
    """Base for every protocol message: frozen, unknown fields rejected (fail closed)."""

    model_config = ConfigDict(frozen=True, extra="forbid")


# --- Client -> server --------------------------------------------------------

AUTH_TYPE: Final = "auth"


class AuthMessage(_Msg):
    """HARDWARE-mode handshake carrying the operator token (11.6). Not a control."""

    type: Literal["auth"] = "auth"
    token: StrictStr


class ClearObstacleControl(_Msg):
    type: Literal["op.clear_obstacle"] = "op.clear_obstacle"
    edge_id: EdgeId


class RestoreUnitControl(_Msg):
    type: Literal["op.restore_unit"] = "op.restore_unit"
    unit_id: UnitId
    node: NodeName


class SimTriggerAlertControl(_Msg):
    type: Literal["sim.trigger_alert"] = "sim.trigger_alert"
    trigger: Literal["SHORT", "LONG"]


class SimPlaceObstacleControl(_Msg):
    type: Literal["sim.place_obstacle"] = "sim.place_obstacle"
    edge_id: EdgeId


class SimKillUnitControl(_Msg):
    type: Literal["sim.kill_unit"] = "sim.kill_unit"
    unit_id: UnitId


class SimReconnectUnitControl(_Msg):
    """Boot a killed simulated Unit again, stopped at its last Node (Requirement 34.1). SIM only;
    it is a Judge control, not a Scenario_Action."""

    type: Literal["sim.reconnect_unit"] = "sim.reconnect_unit"
    unit_id: UnitId


class SimSetBatteryControl(_Msg):
    type: Literal["sim.set_battery"] = "sim.set_battery"
    unit_id: UnitId
    level: Annotated[StrictInt, Field(ge=0, le=100)]  # integer 0..100, no bool/float/str (12.8)


class SimResetControl(_Msg):
    type: Literal["sim.reset"] = "sim.reset"


class SimRunScenarioControl(_Msg):
    """Start a registered Demo_Scenario_Spec (22.3). ``scenario_id`` is accepted as any JSON
    value here so that a missing, non-string, or unregistered id is answered by the runner with
    one `BAD_ARGUMENT` message naming the id (22.4)."""

    type: Literal["sim.run_scenario"] = "sim.run_scenario"
    scenario_id: JsonValue = None


class SimCancelScenarioControl(_Msg):
    """Stop the running scenario; a no-op returning the current status when none runs (22.12)."""

    type: Literal["sim.cancel_scenario"] = "sim.cancel_scenario"


class IncidentRetryControl(_Msg):
    type: Literal["incident.retry"] = "incident.retry"
    incident_id: Annotated[StrictStr, Field(min_length=1)]


class IncidentCancelControl(_Msg):
    type: Literal["incident.cancel"] = "incident.cancel"
    incident_id: Annotated[StrictStr, Field(min_length=1)]
    reason: Annotated[StrictStr, Field(min_length=1, max_length=200)]

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("reason must not be only whitespace")
        return v


class UnitHaltControl(_Msg):
    type: Literal["unit.halt"] = "unit.halt"
    unit_id: UnitId


class FleetHaltAllControl(_Msg):
    type: Literal["fleet.halt_all"] = "fleet.halt_all"


class UnitRecoverControl(_Msg):
    type: Literal["unit.recover"] = "unit.recover"
    unit_id: UnitId


class UnitReleaseControl(_Msg):
    type: Literal["unit.release"] = "unit.release"
    unit_id: UnitId


class FleetReleaseAllControl(_Msg):
    type: Literal["fleet.release_all"] = "fleet.release_all"


ClientControl = Annotated[
    ClearObstacleControl
    | RestoreUnitControl
    | SimTriggerAlertControl
    | SimPlaceObstacleControl
    | SimKillUnitControl
    | SimReconnectUnitControl
    | SimSetBatteryControl
    | SimResetControl
    | SimRunScenarioControl
    | SimCancelScenarioControl
    | IncidentRetryControl
    | IncidentCancelControl
    | UnitHaltControl
    | FleetHaltAllControl
    | UnitRecoverControl
    | UnitReleaseControl
    | FleetReleaseAllControl,
    Field(discriminator="type"),
]

CONTROL_MODELS: Final[Mapping[str, type[_Msg]]] = {
    m.model_fields["type"].default: m
    for m in (
        ClearObstacleControl,
        RestoreUnitControl,
        SimTriggerAlertControl,
        SimPlaceObstacleControl,
        SimKillUnitControl,
        SimReconnectUnitControl,
        SimSetBatteryControl,
        SimResetControl,
        SimRunScenarioControl,
        SimCancelScenarioControl,
        IncidentRetryControl,
        IncidentCancelControl,
        UnitHaltControl,
        FleetHaltAllControl,
        UnitRecoverControl,
        UnitReleaseControl,
        FleetReleaseAllControl,
    )
}
CONTROL_TYPES: Final[frozenset[str]] = frozenset(CONTROL_MODELS)

#: Judge_Control_Bar simulator controls; rejected `SIM_DISABLED` in HARDWARE (11.5).
SIM_CONTROLS: Final[frozenset[str]] = frozenset(t for t in CONTROL_TYPES if t.startswith("sim."))

#: Operator_Actions, allowed in both Run_Modes (11.7); token required in HARDWARE.
OPERATOR_CONTROLS: Final[frozenset[str]] = frozenset(
    {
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
)

#: E_Stop controls: exempt from the Control_Rate_Limit (26.13), still authenticated in HARDWARE.
E_STOP_CONTROLS: Final[frozenset[str]] = frozenset({"unit.halt", "fleet.halt_all"})

#: Control_Allow_List per Run_Mode (11.7).
CONTROL_ALLOW_LIST: Final[Mapping[RunMode, frozenset[str]]] = {
    RunMode.SIM: SIM_CONTROLS | OPERATOR_CONTROLS,
    RunMode.HARDWARE: OPERATOR_CONTROLS,
}

assert SIM_CONTROLS | OPERATOR_CONTROLS == CONTROL_TYPES
assert not SIM_CONTROLS & OPERATOR_CONTROLS


def message_type(raw: Any) -> str | None:
    """The string ``type`` of a decoded client message, or None if it has none."""
    if isinstance(raw, Mapping):
        t = raw.get("type")
        if isinstance(t, str):
            return t
    return None


def is_allowed(control_type: str, run_mode: RunMode) -> bool:
    """True if ``control_type`` is on the Control_Allow_List for ``run_mode``."""
    return control_type in CONTROL_ALLOW_LIST[run_mode]


@dataclass(frozen=True)
class ControlArgumentError:
    """A known control whose arguments failed its model; maps to `BAD_ARGUMENT`."""

    control_type: str
    argument: str  # the offending field name, or "" when no field applies
    message: str

    reason_code: ReasonCode = ReasonCode.BAD_ARGUMENT


_CONTROL_ADAPTER: Final = TypeAdapter(ClientControl)


def parse_control(raw: Mapping[str, Any]) -> _Msg | ControlArgumentError:
    """Parse the arguments of a known control (``raw["type"]`` in `CONTROL_TYPES`).

    Unknown or missing types are the server's stage-1 `NOT_ALLOWED` case and raise
    `ValueError` here; argument failures return a `ControlArgumentError` naming the argument.
    """
    t = message_type(raw)
    if t not in CONTROL_MODELS:
        raise ValueError(f"not a known control type: {t!r}")
    try:
        return _CONTROL_ADAPTER.validate_python(dict(raw))
    except ValidationError as exc:
        err = exc.errors()[0]
        loc = [p for p in err.get("loc", ()) if p != t]
        argument = str(loc[0]) if loc else ""
        detail = err.get("msg", "invalid")
        text = f"{t}: {argument} {detail}" if argument else f"{t}: {detail}"
        return ControlArgumentError(control_type=t, argument=argument, message=text)


# --- Server -> client --------------------------------------------------------


class EngineStatusPayload(_Msg):
    agent_mode: AgentMode
    reason: ModeReason
    # Set only in LLM mode with a chat model (30.4); no credential is ever carried here.
    llm_provider: str | None = None
    llm_model: str | None = None

    @classmethod
    def from_status(cls, status: EngineStatus) -> EngineStatusPayload:
        return cls(
            agent_mode=status.agent_mode,
            reason=status.reason,
            llm_provider=status.llm_provider,
            llm_model=status.llm_model,
        )


class ScenarioCatalogueEntry(_Msg):
    """One registered Demo_Scenario_Spec as listed in `hello` and `snapshot` (22.13)."""

    id: str
    title: str
    description: str

    @classmethod
    def from_spec(cls, spec: Any) -> ScenarioCatalogueEntry:
        return cls(id=spec.id, title=spec.title, description=spec.description)


class ScenarioStatusPayload(_Msg):
    """Scenario_Status fields (22.14). ``error`` is serialized only when ``status`` is FAILED;
    when IDLE, ``scenario_id`` and ``title`` are null and the step fields are 0 / empty."""

    scenario_id: str | None = None
    title: str | None = None
    status: Literal["IDLE", "RUNNING", "COMPLETED", "CANCELLED", "FAILED"] = "IDLE"
    step_index: Annotated[int, Field(ge=0)] = 0
    total_steps: Annotated[int, Field(ge=0)] = 0
    step_label: str = ""
    error: str | None = None

    @model_validator(mode="after")
    def _error_iff_failed(self) -> ScenarioStatusPayload:
        if (self.error is not None) != (self.status == "FAILED"):
            raise ValueError("error is present exactly when status is FAILED")
        return self

    @model_serializer(mode="wrap")
    def _drop_absent_error(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict) and data.get("error") is None:
            data.pop("error", None)
        return data

    @classmethod
    def from_status(cls, status: Any) -> ScenarioStatusPayload:
        """From a `core_engine.scenarios.spec.ScenarioStatus` (or anything with `to_dict()`)."""
        return cls.model_validate(status.to_dict())


IDLE_SCENARIO_STATUS: Final = ScenarioStatusPayload()


class ScenarioStatusMessage(_Msg):
    """Sent to every session on each Scenario_Status change or step start (22.14)."""

    type: Literal["scenario_status"] = "scenario_status"
    scenario_status: ScenarioStatusPayload


class HelloMessage(_Msg):
    """First message on every connect and reconnect (13.4, 13.7). Carries the Demo_Scenario_Spec
    catalogue in registration order and the current Scenario_Status in both Run_Modes (22.13);
    the browser shows the Demo Scenarios area only in SIM."""

    type: Literal["hello"] = "hello"
    app: str
    run_mode: RunMode
    aliases: Mapping[UnitId, str]
    theme_url: str | None
    panels: tuple[str, ...] = ()  # panel module URLs
    engine_status: EngineStatusPayload
    # App-supplied labels for core controls, keyed by control type (for example App 2 labels
    # `sim.place_obstacle` "Inject DAA conflict", 12.4). The Judge_Control_Bar falls back to
    # its own generic label for a type that is absent.
    control_labels: Mapping[str, str] = {}
    demo_scenarios: tuple[ScenarioCatalogueEntry, ...] = ()
    scenario_status: ScenarioStatusPayload = IDLE_SCENARIO_STATUS


class SnapshotMessage(_Msg):
    """Full view model; replaces every displayed map value (13.7). Repeats the catalogue and
    the current Scenario_Status (22.13)."""

    type: Literal["snapshot"] = "snapshot"
    version: int
    view: Mapping[str, JsonValue]
    engine_status: EngineStatusPayload
    demo_scenarios: tuple[ScenarioCatalogueEntry, ...] = ()
    scenario_status: ScenarioStatusPayload = IDLE_SCENARIO_STATUS


class DeltaChange(_Msg):
    path: tuple[str | int, ...]  # path into the view model
    value: JsonValue  # None removes the value


class DeltaMessage(_Msg):
    type: Literal["delta"] = "delta"
    version: int
    changes: tuple[DeltaChange, ...]


TraceEntryKind = Literal[
    "model_text",
    "tool_call",
    "validation_result",
    "tool_result",
    "cycle_end",
    "halt",  # HALT published: Unit, Operator session, command id (25.8)
    "recovery_pending",  # Recovery_Pending created, changed, timed out, or removed (10.10)
    "recover_rejected",  # CMD_REJECTED for a RECOVER (10.13)
]


class HaltTraceData(_Msg):
    unit_id: UnitId
    session: str | None
    command_id: str


class RecoveryPendingTraceData(_Msg):
    unit_id: UnitId
    change: Literal["CREATED", "UPDATED", "TIMED_OUT", "REMOVED"]
    far_node: NodeName | None = None
    blocking_unit: UnitId | None = None
    blocking_status: str | None = None
    causes: tuple[str, ...] = ()


class TraceEntry(_Msg):
    """One trace pane entry (13.3). Tool_Call entries carry ``tool`` and ``args`` in ``data``;
    Validation_Result entries carry ``approved``, ``reason_code``, and ``message``."""

    seq: int  # emission order
    kind: TraceEntryKind
    at: float  # Core Clock seconds
    incident_id: str | None = None
    data: Mapping[str, JsonValue]


def trace_entry_from_item(item: TraceItem, seq: int) -> TraceEntry:
    """Convert a Foreman `TraceItem` into its wire form."""
    return TraceEntry(
        seq=seq,
        kind=item.kind,
        at=item.at,
        incident_id=item.incident_id,
        data=_jsonable(item.data),
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [_jsonable(v) for v in items]
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, str):  # includes StrEnum
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


class TraceMessage(_Msg):
    type: Literal["trace"] = "trace"
    entry: TraceEntry


class TraceResetMessage(_Msg):
    """The trace history was cleared (12.7): clients drop every trace entry they hold.

    The hub's sequence counter is not reset, so entries emitted after the reset keep
    increasing ``seq`` values.
    """

    type: Literal["trace_reset"] = "trace_reset"


class ControlResultMessage(_Msg):
    """Answer to one control, sent to the sending session only (13.9). ``control`` echoes the
    received message as is, even when it was malformed."""

    type: Literal["control_result"] = "control_result"
    accepted: bool
    control: JsonValue
    reason_code: ReasonCode
    message: str = Field(min_length=1)
    # Present only when the control reports a Scenario_Status (`sim.cancel_scenario`, 22.12).
    scenario_status: ScenarioStatusPayload | None = None

    @model_serializer(mode="wrap")
    def _drop_absent_status(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict) and data.get("scenario_status") is None:
            data.pop("scenario_status", None)
        return data


class EngineStatusMessage(_Msg):
    """Broadcast to every session on each agent-mode change (26.11)."""

    type: Literal["engine_status"] = "engine_status"
    engine_status: EngineStatusPayload


class TickMessage(_Msg):
    """1 Hz Core Clock tick for stopwatches (19.4)."""

    type: Literal["tick"] = "tick"
    now: float
    values: Mapping[str, JsonValue] = Field(default_factory=dict)


ServerMessage = Annotated[
    HelloMessage
    | SnapshotMessage
    | DeltaMessage
    | TraceMessage
    | TraceResetMessage
    | ControlResultMessage
    | EngineStatusMessage
    | ScenarioStatusMessage
    | TickMessage,
    Field(discriminator="type"),
]
