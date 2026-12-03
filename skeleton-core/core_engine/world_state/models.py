"""World_State_Graph snapshot models (Requirement 1, design "Data Models").

Every model is a frozen Pydantic v2 model, so a `WorldSnapshot` can be shared across asyncio
tasks without copying and serialized for the round-trip property (2.9). Only the
World_State_Graph actor (task 4.4) produces new snapshots; everything else reads them.

App extension state lives in `WorldSnapshot.ext`, keyed by `WorldStateExtension.key`
(`app1.*` / `app2.*`). Each value is the extension's own Pydantic model. Because the concrete
model class is known only to the extension, `WorldSnapshot.from_json` takes a mapping from
extension key to model class (see `extension_models`).
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, Final, Iterable, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, SerializeAsAny
from pydantic_core import to_jsonable_python

from core_engine.grid import HOME, EdgeId, NodeName, UnitId

if TYPE_CHECKING:
    from core_engine.actions.models import RouteCommand
    from core_engine.world_state.draft import WorldDraft
    from core_engine.world_state.graph import Compensation

__all__ = [
    "ActiveRoute",
    "AgentTimeoutCause",
    "Cancellation",
    "Incident",
    "IncidentStatus",
    "LockReason",
    "RecoveryCause",
    "RecoveryPending",
    "RouteCompletion",
    "StreakEntry",
    "TERMINAL",
    "UnitState",
    "UnitStatus",
    "WorldSnapshot",
    "WorldStateExtension",
    "extension_models",
    "initial_snapshot",
]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- enums -------------------------------------------------------------------


class UnitStatus(StrEnum):
    IDLE = "IDLE"
    MOVING = "MOVING"
    FAULTED = "FAULTED"
    OFFLINE = "OFFLINE"
    AWAITING_RESTORE = "AWAITING_RESTORE"


class LockReason(StrEnum):
    """Reason recorded with a Locked_Edge. The first reason wins; only Clear_Obstacle unlocks."""

    FAULT_OBSTACLE = "FAULT_OBSTACLE"
    LOCK_CORRIDOR = "lock_corridor_edge"
    TFR = "TFR"


class RecoveryCause(StrEnum):
    BLOCKED_FAR_NODE = "BLOCKED_FAR_NODE"
    HALT_LATCHED = "HALT_LATCHED"


class IncidentStatus(StrEnum):
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    WAITING_FOR_UNIT = "WAITING_FOR_UNIT"
    NEEDS_OPERATOR = "NEEDS_OPERATOR"
    AGENT_TIMEOUT = "AGENT_TIMEOUT"
    COMPLETE = "COMPLETE"
    CANCELLED = "CANCELLED"


TERMINAL: Final[frozenset[IncidentStatus]] = frozenset(
    {IncidentStatus.COMPLETE, IncidentStatus.CANCELLED}
)
"""Terminal Incident statuses (1.13). An Open_Incident has any other status."""


class AgentTimeoutCause(StrEnum):
    """Recorded with `AGENT_TIMEOUT` in the same update (4.12)."""

    LLM_ERROR = "LLM_ERROR"
    LLM_TIMEOUT = "LLM_TIMEOUT"
    TOKEN_CAP = "TOKEN_CAP"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    NO_LLM_CONFIGURED = "NO_LLM_CONFIGURED"


# --- Units -------------------------------------------------------------------


class RouteCompletion(_Frozen):
    """The last `ROUTE_COMPLETE` a Unit published (App 1 `NOT_AT_DOCK`, 14.8)."""

    command_id: str
    node: NodeName


class ActiveRoute(_Frozen):
    """An approved, published `ROUTE` that is not complete yet (pad state `INBOUND`, 8.9)."""

    command_id: str
    waypoints: tuple[NodeName, ...] = Field(min_length=1, max_length=16)
    flight_level_ft: int | None = Field(default=None, ge=0, le=10_000)
    end_action: Literal["HOLD", "LAND"] = "HOLD"


class RecoveryPending(_Frozen):
    """A blocked automatic recovery (10.9-10.17)."""

    far_node: NodeName
    blocking_unit: UnitId | None = None  # None when only HALT_LATCHED applies
    blocking_status: UnitStatus | None = None  # kept equal to the blocker's status (10.10)
    causes: frozenset[RecoveryCause]
    since: float  # Clock time of the Clear_Obstacle
    timed_out: bool = False  # RECOVERY_TIMEOUT (10.11)


class UnitState(_Frozen):
    unit_id: UnitId
    node: NodeName  # last Node reached
    edge: EdgeId | None = None  # current Edge; None when stopped at a Node
    status: UnitStatus = UnitStatus.IDLE
    stale: bool = False
    battery_pct: int = Field(default=100, ge=0, le=100)
    flight_level_ft: int | None = Field(default=None, ge=0, le=10_000)
    last_seq: int | None = None
    last_telemetry_at: float | None = None  # Core Clock seconds
    halted_edge: EdgeId | None = None  # set by FAULT_OBSTACLE or HALTED on an Edge
    far_node: NodeName | None = None  # endpoint of halted_edge other than node
    last_route_complete: RouteCompletion | None = None
    active_route: ActiveRoute | None = None
    halt_latch: bool = False  # set by E-Stop; cleared only by Unit_Release or reset (1.14)
    recovery_pending: RecoveryPending | None = None
    last_recover_rejection: str | None = None  # command id of a rejected RECOVER (10.13)


# --- Incidents ---------------------------------------------------------------


class StreakEntry(_Frozen):
    """One Rejection_Streak ledger entry (4.5). The ledger logic is `core_engine.agent.streak`."""

    kind: Literal["APPROVAL", "REJECTION", "RETRY"]
    action_id: str | None = None  # APPROVAL: the approved action; REJECTION: the action it answers
    has_commands: bool = False  # APPROVAL only: the approved action derived commands
    source: Literal["GATE", "CMD_REJECTED"] | None = None  # REJECTION only
    answered: bool = False  # APPROVAL whose command got CMD_REJECTED
    at: float


class Cancellation(_Frozen):
    """Recorded with a `CANCELLED` Incident (24.3)."""

    reason: str = Field(min_length=1, max_length=200)
    session: str
    at: float


class Incident(_Frozen):
    incident_id: str  # "INC-{run_id}-{n}"
    sector: Literal["D2"]
    trigger: Literal["SHORT", "LONG"]
    created_at: float  # Core Clock receipt time
    status: IncidentStatus = IncidentStatus.OPEN
    timeout_cause: AgentTimeoutCause | None = None
    streak_log: tuple[StreakEntry, ...] = ()
    cancellation: Cancellation | None = None


# --- snapshot ----------------------------------------------------------------


def _sort_sets(value: Any) -> Any:
    """Recursively replace sets with lists sorted by their canonical JSON form."""
    if isinstance(value, (set, frozenset)):
        items = [_sort_sets(v) for v in value]
        return sorted(
            items, key=lambda v: json.dumps(to_jsonable_python(v), sort_keys=True)
        )
    if isinstance(value, Mapping):
        return {k: _sort_sets(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sort_sets(v) for v in value]
    return value


class WorldSnapshot(_Frozen):
    version: int = Field(default=0, ge=0)  # increments on every commit
    units: Mapping[UnitId, UnitState]
    locked_edges: Mapping[EdgeId, LockReason] = Field(default_factory=dict)
    incidents: Mapping[str, Incident] = Field(default_factory=dict)
    ext: Mapping[str, SerializeAsAny[BaseModel]] = Field(default_factory=dict)

    def to_json(self) -> str:
        """Serialize to compact JSON with sorted keys (deterministic output).

        Set and frozenset members are sorted too, so the output does not depend on
        `PYTHONHASHSEED` iteration order.
        """
        data = _sort_sets(self.model_dump(mode="python"))
        return json.dumps(to_jsonable_python(data), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(
        cls, s: str | bytes, ext_models: Mapping[str, type[BaseModel]] | None = None
    ) -> WorldSnapshot:
        """Parse a snapshot produced by `to_json`.

        `ext_models` maps each extension key to its Pydantic model class. An `ext` entry whose
        key has no model raises `ValueError`, so extension state is never silently dropped.
        """
        data: dict[str, Any] = json.loads(s)
        raw_ext: dict[str, Any] = data.pop("ext", {}) or {}
        models = ext_models or {}
        missing = sorted(k for k in raw_ext if k not in models)
        if missing:
            raise ValueError(f"no extension model registered for ext keys: {missing}")
        ext = {k: models[k].model_validate(v) for k, v in raw_ext.items()}
        return cls.model_validate({**data, "ext": ext})


# --- app extensions ----------------------------------------------------------


class WorldStateExtension(ABC):
    """Base class for app world-state extensions (design "AppPlugin registration interface").

    Hooks receive a mutable draft only inside a World_State_Graph transaction (task 4.4). The
    draft exposes the extension's state and the core snapshot fields; hooks never see it outside
    the transaction. Extension state must be the `state_model` Pydantic model so the snapshot
    round trip (2.9) covers it. Hooks default to no-ops; `on_reset` defaults to restoring
    `initial()`, which the actor performs.
    """

    key: ClassVar[str]
    state_model: ClassVar[type[BaseModel]]

    @abstractmethod
    def initial(self) -> BaseModel:
        """Return the extension state of the canonical initial / reset world."""

    def on_unit_event(self, draft: WorldDraft, event: Any) -> None:
        """Called for every applied Unit event, after the core reducer."""

    def on_unit_status(
        self, draft: WorldDraft, unit_id: UnitId, old: UnitState, new: UnitState
    ) -> None:
        """Called when a Unit's status or Stale flag changes; `old`/`new` are its states
        before and after the mutation."""

    def on_reset(self, draft: WorldDraft) -> None:
        """Called on simulation reset, after the actor restored `initial()`."""

    def on_obstacle_cleared(
        self, draft: WorldDraft, edge_id: EdgeId, reason: LockReason, session: str
    ) -> None:
        """Called in the Operator Clear_Obstacle update, after the Edge was removed from the
        Locked_Edges (for example App 2 closes the Edge's TFR in the same update, 17.5)."""

    def on_incident_cancel(self, draft: WorldDraft, incident_id: str) -> None:
        """Called in the Incident_Cancel update (24.4, 24.5)."""

    def on_route_approved(self, draft: WorldDraft, command_id: str, command: RouteCommand) -> None:
        """Called in the approval transaction for each `ROUTE` an approved action derives,
        after the tool's own `apply_effects`. A built-in Route tool such as `dispatch_unit`
        has no app effects and cannot be re-registered by an app, so apps attach route-level
        state here (Reserved_Edges 15.2, Manifest_Route_Command 14.10). `command_id` is the id
        the Command_Publisher sends."""

    def on_route_compensated(
        self,
        draft: WorldDraft,
        command_id: str,
        command: RouteCommand,
        compensation: Compensation,
    ) -> None:
        """Called in a compensation commit (publish failure, `HALT_LATCHED` refusal, or
        `CMD_REJECTED`) for each `ROUTE` of the compensated action whose command id is being
        rolled back, after the tool's own `compensate` hook. `compensation.before` and
        `compensation.approved` hold the snapshots from before and after the approval."""

    def on_tick(self, draft: WorldDraft, now: float) -> None:
        """Called for an `AppTick` mutation addressed to this extension's key (for example the
        App 2 overwatch accumulation ticker)."""


def extension_models(extensions: Iterable[WorldStateExtension]) -> dict[str, type[BaseModel]]:
    """Map each extension key to its state model, for `WorldSnapshot.from_json`."""
    out: dict[str, type[BaseModel]] = {}
    for e in extensions:
        if e.key in out:
            raise ValueError(f"duplicate world-state extension key {e.key!r}")
        out[e.key] = e.state_model
    return out


def initial_snapshot(extensions: Iterable[WorldStateExtension] = ()) -> WorldSnapshot:
    """The startup state of 1.1: Units at their Home_Nodes, IDLE, battery 100, null Flight_Levels,
    no Halt_Latch, no Locked_Edges, no Incidents, and each extension's `initial()` state."""
    exts = list(extensions)
    extension_models(exts)  # rejects duplicate keys
    return WorldSnapshot(
        version=0,
        units={u: UnitState(unit_id=u, node=n) for u, n in HOME.items()},
        locked_edges={},
        incidents={},
        ext={e.key: e.initial() for e in exts},
    )
