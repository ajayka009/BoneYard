"""WorldStateGraph: the single-writer World_State_Graph actor (design "WorldStateGraph").

The actor is the only writer of world state. It processes an inbox of `Mutation` items one at
a time; each mutation runs in a copy-on-write `WorldDraft` transaction (core reducer first, then
the extension hooks on the same draft) and commits at most one new immutable `WorldSnapshot`
with `version + 1`. Readers call `current()` (O(1), immutable) or subscribe:

- `subscribe_changes()` gives each subscriber its own unbounded queue, so every commit is
  delivered in order and none is coalesced (the Demo_Scenario_Runner relies on this, 22.5).
- `subscribe_triggers()` delivers the Foreman trigger events raised by each commit (4.1).

Both register the subscriber when called, so a caller can subscribe and then read `current()`
without missing a commit in between.

Mutations implemented here: `ApplyUnitMessage`, `ApplySectorAlert`, `MarkStale`, `AppTick`,
`SetIncidentStatus`, `RecordStreak` (Rejection_Streak ledger entry and escalation, 4.5),
`Reset`, and the gated action transactions (task 6.4):

- `ApplyApprovedAction(proposed, gate)` validates the action against the *current* snapshot and,
  when approved, applies `ToolSpec.apply_effects` and records the commanded Unit's
  `active_route` for each `ROUTE` in the same transaction. No telemetry, event, or other action
  can change state between `validate_action` and the effects (design "Core_Engine concurrency
  model"). An exception in an effect aborts the transaction and the result becomes `GATE_ERROR`.
- `CompensatePublishFailure(action_id)`, `CompensateCmdRejected(unit_id, command_id)`, and
  `CompensateHaltLatched(action_id)` call the owning `ToolSpec.compensate` hook with a
  `Compensation` record (cause plus the pre-approval snapshot) in one commit, so apps can release
  Reserved_Edges or roll back Flight_Plan, station, and status (6.8, 15.10, 16.13, 16.14).

Operator control mutations (task 11.1): `ClearObstacle(edge_id, session)`, the only mutation
that unlocks an Edge (10.1, 3.9), and `RestoreUnit(unit_id, node, session)` (10.7). Both log the
Operator session.

Incident resolution mutations (task 11.5): `IncidentRetry(incident_id, session, holding_unit)`
(24.1) and `IncidentCancel(incident_id, reason, session)` (24.3-24.5), the only path that sets
`CANCELLED`.

Halt_Latch mutations (task 11.6): `SetHaltLatch(unit_ids, session)` (E-Stop, committed before
its `HALT` is published, 25.9) and `ReleaseHaltLatch(unit_ids, session)` (Unit_Release, 25.10,
25.11, which also drops the `HALT_LATCHED` Recovery_Pending cause, 10.16, and raises one
`UNIT_RELEASED` trigger per released Unit). With `Reset` they are the only mutations that touch a
Halt_Latch (1.14, 25.17).

Recovery_Pending (task 11.7, 10.9-10.17): `ClearObstacle` decides, inside its own update and
against the snapshot that removed the lock, whether each `FAULTED` Unit halted on that Edge is
blocked (far Node Occupied by a Unit in Vertical_Conflict, or Halt_Latch set). A blocked Unit gets
a Recovery_Pending and, for a blocked far Node, a `RECOVERY_BLOCKED` trigger (10.9, 10.15).
`UpsertRecoveryPending`, `RemoveRecoveryPending`, and `MarkRecoveryTimeout` are submitted by the
RecoveryCoordinator (`core_engine.recovery`) to keep the record current (10.10), remove it (10.12),
and mark `RECOVERY_TIMEOUT` (10.11).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Container, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, Literal, Protocol, TypeVar, get_args

import structlog
from contracts.messages import SectorAlert, Telemetry, TypedMessage

from core_engine.actions.models import (
    ProposedAction,
    ReasonCode,
    RouteCommand,
    ValidationResult,
)
from core_engine.actions.tools import ToolRegistry, ToolSpec
from core_engine.agent import streak
from core_engine.clock import Clock
from core_engine.grid import EdgeId, NodeName, UnitId, is_node
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.predicates import occupied
from core_engine.world_state.recovery import recovery_block
from core_engine.world_state.models import (
    TERMINAL,
    ActiveRoute,
    AgentTimeoutCause,
    Cancellation,
    IncidentStatus,
    RecoveryCause,
    RecoveryPending,
    UnitState,
    UnitStatus,
    WorldSnapshot,
    WorldStateExtension,
    extension_models,
    initial_snapshot,
)
from core_engine.world_state.reducer import (
    ReducerLog,
    ReducerMessage,
    Trigger,
    reduce,
)

if TYPE_CHECKING:
    from core_engine.gate.base_policy_gate import BasePolicyGate

__all__ = [
    "AppTick",
    "ApplyApprovedAction",
    "ApplySectorAlert",
    "ApplyUnitMessage",
    "Change",
    "ClearObstacle",
    "CompensateCmdRejected",
    "CompensateHaltLatched",
    "CompensatePublishFailure",
    "Compensation",
    "CompensationCause",
    "EventHandlerLike",
    "HoldingUnitOf",
    "IncidentCancel",
    "IncidentRetry",
    "MAX_CANCEL_REASON",
    "MarkRecoveryTimeout",
    "MarkStale",
    "RemoveRecoveryPending",
    "UpsertRecoveryPending",
    "cancel_reason_error",
    "Mutation",
    "MutationResult",
    "RecordStreak",
    "ReleaseHaltLatch",
    "Reset",
    "RestoreUnit",
    "SetHaltLatch",
    "SetIncidentStatus",
    "Subscription",
    "WorldStateGraph",
]

_log = structlog.get_logger(__name__)

CommandIndex = Callable[[], Container[str]]
"""Returns the command ids of approved, published actions (the Command_Publisher's
`command_id -> (action_id, incident_id)` record, task 6.5)."""


class EventHandlerLike(Protocol):
    """An app event handler (`core_engine.plugin.EventHandler`): run on the draft, in the same
    transaction, for each applied Unit event and each trigger whose type it handles."""

    name: str

    def handles(self, event_type: str) -> bool: ...

    def handle(self, draft: WorldDraft, event: Any) -> None: ...


# --- mutations ---------------------------------------------------------------


@dataclass(frozen=True)
class Mutation:
    """Base class of every World_State_Graph inbox item."""


@dataclass(frozen=True)
class ApplyUnitMessage(Mutation):
    """A parsed telemetry or event message and its Core_Engine receipt time."""

    msg: ReducerMessage
    received_at: float


@dataclass(frozen=True)
class ApplySectorAlert(Mutation):
    msg: SectorAlert
    received_at: float


@dataclass(frozen=True)
class MarkStale(Mutation):
    """Mark a Unit Stale (1.4). `observed_telemetry_at` is the `last_telemetry_at` the
    StalenessMonitor saw; if telemetry was applied since, the mutation does nothing."""

    unit_id: UnitId
    observed_telemetry_at: float | None


@dataclass(frozen=True)
class AppTick(Mutation):
    """Call `on_tick(draft, now)` on the extension registered under `key`."""

    key: str
    now: float


@dataclass(frozen=True)
class SetIncidentStatus(Mutation):
    """Set a non-terminal status on an Open_Incident.

    Refuses to change a `COMPLETE` or `CANCELLED` Incident (1.13) and never sets a terminal
    status (completion and cancellation have their own mutations, 24.8). `AGENT_TIMEOUT`
    requires its Agent_Timeout_Cause, recorded in the same update (4.12).
    """

    incident_id: str
    status: IncidentStatus
    cause: AgentTimeoutCause | None = None


@dataclass(frozen=True)
class RecordStreak(Mutation):
    """Append one Rejection_Streak ledger entry to an Open_Incident (4.5, `core_engine.agent.streak`).

    - `kind="APPROVAL"`: an approved Tool_Call `action_id` (`has_commands` when it derived
      commands).
    - `kind="REJECTION"`: a rejection from `source`; for `CMD_REJECTED`, `action_id` names the
      approved action whose command was rejected, and its APPROVAL is marked answered.

    When a REJECTION brings the streak to 3, the same update sets the Incident to
    `NEEDS_OPERATOR` (clearing any Agent_Timeout_Cause). A `COMPLETE` or `CANCELLED` Incident is
    left unchanged (1.13) and nothing is committed.
    """

    incident_id: str
    kind: Literal["APPROVAL", "REJECTION"]
    action_id: str | None = None
    has_commands: bool = False
    source: Literal["GATE", "CMD_REJECTED"] = "GATE"


@dataclass(frozen=True)
class ClearObstacle(Mutation):
    """Operator Clear_Obstacle (10.1): remove `edge_id` from the Locked_Edges whatever its lock
    reason, log the Operator session, Edge_ID, and Clock time, and run every extension's
    `on_obstacle_cleared` hook in the same update (App 2 closes the TFR, 17.5). Refused when
    the Edge is not locked. This is the only mutation that unlocks an Edge (3.9)."""

    edge_id: EdgeId
    session: str


@dataclass(frozen=True)
class RestoreUnit(Mutation):
    """Operator Restore_Unit (10.7): confirm the Node of a Unit in `AWAITING_RESTORE`; the Unit
    is set to that Node, no Edge, and `IDLE`. Refused when the Unit is not `AWAITING_RESTORE`
    or another Unit Occupies the Node (10.8). The Halt_Latch is left unchanged (1.14)."""

    unit_id: UnitId
    node: NodeName
    session: str


@dataclass(frozen=True)
class SetHaltLatch(Mutation):
    """E-Stop (25.9): set the Halt_Latch of every Unit in `unit_ids`, or keep it set, in one
    update committed before the `HALT` commands are published. Logs the Operator session.
    Refused when a Unit ID is unknown. With every latch already set nothing is committed."""

    unit_ids: tuple[UnitId, ...]
    session: str | None = None


@dataclass(frozen=True)
class ReleaseHaltLatch(Mutation):
    """Unit_Release (25.10, 25.11): clear the Halt_Latch of every latched Unit in `unit_ids`
    in one update, remove `HALT_LATCHED` from each released Unit's Recovery_Pending causes
    (10.16), and raise one `UNIT_RELEASED` trigger per released Unit. Publishes nothing. Units
    that are not latched are skipped; with none latched nothing is committed and no trigger is
    raised. Refused when a Unit ID is unknown."""

    unit_ids: tuple[UnitId, ...]
    session: str | None = None


@dataclass(frozen=True)
class UpsertRecoveryPending(Mutation):
    """Create or update the Recovery_Pending of a `FAULTED` Unit (10.9, 10.10, 10.15).

    An existing record keeps its `since` and `timed_out`; only the far Node, blocker, blocker
    status, and causes are replaced. A new record starts at the mutation's Clock time. Refused
    when the Unit is unknown or not `FAULTED`. With nothing changed nothing is committed."""

    unit_id: UnitId
    far_node: NodeName
    causes: frozenset[RecoveryCause]
    blocking_unit: UnitId | None = None
    blocking_status: UnitStatus | None = None


@dataclass(frozen=True)
class RemoveRecoveryPending(Mutation):
    """Remove a Unit's Recovery_Pending (10.12). Nothing is committed when there is none."""

    unit_id: UnitId
    reason: str = ""


@dataclass(frozen=True)
class MarkRecoveryTimeout(Mutation):
    """Mark a Recovery_Pending `RECOVERY_TIMEOUT` after the Recovery_Wait_Timeout (10.11) and log
    the faulted Unit, blocking Unit, and far Node. `since` must match the record, so a timer for
    an older record does nothing. Refused when there is no matching record."""

    unit_id: UnitId
    since: float


HoldingUnitOf = Callable[[WorldSnapshot, Any], "str | None"]
"""Returns the Holding_Unit of an Incident in a snapshot, or None (app-provided)."""


@dataclass(frozen=True)
class IncidentRetry(Mutation):
    """Operator Incident_Retry (24.1): allowed only from `NEEDS_OPERATOR` or `AGENT_TIMEOUT`.

    In one update the Incident becomes `IN_PROGRESS` when it has a Holding_Unit (per
    `holding_unit`, app state) and `OPEN` otherwise, its Agent_Timeout_Cause is cleared, and a
    `RETRY` ledger entry restarts the Rejection_Streak at 0. Logs the Operator session, the
    Incident id, the previous status, and the Clock time. Refused for any other status (24.2).
    """

    incident_id: str
    session: str
    holding_unit: HoldingUnitOf | None = None


@dataclass(frozen=True)
class IncidentCancel(Mutation):
    """Operator Incident_Cancel (24.3): allowed only for an Open_Incident with a reason of 1-200
    characters that is not only whitespace.

    In one update every extension's `on_incident_cancel` hook runs (App 1 cancels the Manifest,
    App 2 vacates the Overwatch_Station, 24.4, 24.5) and the Incident becomes `CANCELLED` with
    its `Cancellation` record (reason, session, Clock time). No Unit state is touched (24.6).
    """

    incident_id: str
    reason: str
    session: str


MAX_CANCEL_REASON: int = 200


def cancel_reason_error(reason: object) -> str | None:
    """Why `reason` is not a valid Incident_Cancel reason (24.7), or None when it is valid."""
    if not isinstance(reason, str):
        return "reason must be a string"
    if not reason.strip():
        return "reason must not be empty or only whitespace"
    if len(reason) > MAX_CANCEL_REASON:
        return f"reason must be at most {MAX_CANCEL_REASON} characters (got {len(reason)})"
    return None


@dataclass(frozen=True)
class Reset(Mutation):
    """Restore the canonical state of 12.7: Units at their Home_Nodes, no Halt_Latch, no
    Recovery_Pending, no Locked_Edges, no Incidents (open or terminal), extension state reset.

    `seq_floor` maps a Unit id to the last sequence number that Unit published before the reset
    (Requirements 33.1, 33.2). After the reset that Unit's `last_seq` is the floor, so a message
    with a sequence at or below it is discarded under 1.3. Units not listed keep the canonical
    `last_seq` of None. An unknown Unit id or a sequence that is not a non-negative integer
    refuses the mutation, and nothing is committed.
    """

    seq_floor: Mapping[str, int] | None = None


@dataclass(frozen=True)
class ApplyApprovedAction(Mutation):
    """Validate `proposed` with `gate` against the current snapshot and, if approved, apply the
    tool's effects in the same transaction (design "Action pipeline").

    The result's `validation` is the Validation_Result to hand to the Command_Publisher. It is
    the gate's result, except that an exception raised by an effect handler aborts the
    transaction and turns it into a rejected `GATE_ERROR` result (5.11).
    """

    proposed: ProposedAction
    gate: BasePolicyGate


CompensationCause = Literal["PUBLISH_FAILED", "CMD_REJECTED", "HALT_LATCHED"]


@dataclass(frozen=True)
class Compensation:
    """The `before` argument passed to `ToolSpec.compensate(draft, action, before)`.

    `before` is the committed snapshot the approval transaction started from, so a hook can read
    the pre-approval values (Reserved_Edges, Flight_Plan, station assignment, Incident status).
    `cause` tells the hook which rollback applies: a publish failure restores all pre-approval
    values (16.13); a `CMD_REJECTED` rolls back only values that still hold what the approval set
    (16.14); a `HALT_LATCHED` publish refusal is handled like a publish failure (6.8).
    `command_id` and `unit_id` name the rejected command for `CMD_REJECTED`.
    """

    cause: CompensationCause
    before: WorldSnapshot
    approved: WorldSnapshot
    command_id: str | None = None
    unit_id: UnitId | None = None


@dataclass(frozen=True)
class CompensatePublishFailure(Mutation):
    """The approved action's commands were discarded because the Broker was down (6.6)."""

    action_id: str


@dataclass(frozen=True)
class CompensateCmdRejected(Mutation):
    """`unit_id` answered `command_id` of an approved action with `CMD_REJECTED` (15.10, 16.14)."""

    unit_id: UnitId
    command_id: str


@dataclass(frozen=True)
class CompensateHaltLatched(Mutation):
    """The Command_Publisher refused the approved action because the target Unit's Halt_Latch
    was set after approval (6.8)."""

    action_id: str


@dataclass(frozen=True)
class MutationResult:
    """Outcome of one mutation. `committed` is true when a new snapshot version was committed;
    `error` is set when the mutation was refused or failed (nothing committed).

    For `ApplyApprovedAction`, `validation` holds the Validation_Result (approved or rejected);
    `error` stays None for a rejection, which is a normal outcome.
    """

    snapshot: WorldSnapshot
    committed: bool
    triggers: tuple[Trigger, ...] = ()
    logs: tuple[ReducerLog, ...] = ()
    error: str | None = None
    validation: ValidationResult | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def version(self) -> int:
        return self.snapshot.version


@dataclass(frozen=True)
class Change:
    """One committed snapshot, delivered to every change subscriber in commit order."""

    snapshot: WorldSnapshot
    version: int
    mutation: Mutation


class _Refused(Exception):
    """A mutation that is not allowed in the current state; nothing is committed."""


class _Rejected(Exception):
    """An `ApplyApprovedAction` that ends with a rejected Validation_Result; nothing is
    committed, and the result carries `validation`."""

    def __init__(self, validation: ValidationResult) -> None:
        super().__init__(validation.message)
        self.validation = validation


@dataclass(frozen=True)
class _ApprovalRecord:
    """What the actor remembers about a committed approval, for later compensation."""

    action: ProposedAction
    spec: ToolSpec
    before: WorldSnapshot
    approved: WorldSnapshot


_MAX_APPROVAL_RECORDS = 4096


# --- subscriptions -----------------------------------------------------------

T = TypeVar("T")
_CLOSED = object()


class Subscription(Generic[T]):
    """An async iterator over items published after the subscription was created.

    Iteration ends when the subscription or the graph is closed.
    """

    def __init__(self, registry: list[Subscription[T]]) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._registry = registry
        self._closed = False
        registry.append(self)

    def _put(self, item: T) -> None:
        if not self._closed:
            self._queue.put_nowait(item)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self in self._registry:
            self._registry.remove(self)
        self._queue.put_nowait(_CLOSED)

    def pending(self) -> int:
        """Items received and not yet consumed."""
        return self._queue.qsize()

    def __aiter__(self) -> Subscription[T]:
        return self

    async def __anext__(self) -> T:
        item = await self._queue.get()
        if item is _CLOSED:
            self._queue.put_nowait(_CLOSED)  # later calls also stop
            raise StopAsyncIteration
        return item  # type: ignore[no-any-return]

    async def aclose(self) -> None:
        self.close()

    def __enter__(self) -> Subscription[T]:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# --- the actor ---------------------------------------------------------------


class WorldStateGraph:
    def __init__(
        self,
        clock: Clock,
        extensions: Iterable[WorldStateExtension] = (),
        *,
        run_id: str = "local",
        command_index: CommandIndex | None = None,
        initial: WorldSnapshot | None = None,
        tools: ToolRegistry | None = None,
        event_handlers: Iterable[EventHandlerLike] = (),
        vertical_conflict_band_ft: int = 0,
    ) -> None:
        if isinstance(vertical_conflict_band_ft, bool) or not isinstance(vertical_conflict_band_ft, int):
            raise TypeError("vertical_conflict_band_ft must be an integer")
        if not 0 <= vertical_conflict_band_ft <= 1_000:
            raise ValueError("vertical_conflict_band_ft must be 0..1000")
        self._band = vertical_conflict_band_ft  # Recovery_Pending decision at Clear_Obstacle
        self._tools = tools
        self._event_handlers = list(event_handlers)
        # action_id -> approval record; command_id -> action_id (bounded, oldest dropped first)
        self._approvals: OrderedDict[str, _ApprovalRecord] = OrderedDict()
        self._approval_by_command: dict[str, str] = {}
        self._clock = clock
        self._extensions = list(extensions)
        self._ext_models = extension_models(self._extensions)  # rejects duplicate keys
        self._by_key = {e.key: e for e in self._extensions}
        self._run_id = run_id
        self._command_index = command_index
        self._snapshot = initial if initial is not None else initial_snapshot(self._extensions)
        self._incident_seq = 0  # per run, not reset, so Incident ids stay unique (1.7)
        self._reset_count = 0
        self._inbox: asyncio.Queue[tuple[Mutation, asyncio.Future[MutationResult]]] | None = None
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._change_subs: list[Subscription[Change]] = []
        self._trigger_subs: list[Subscription[Trigger]] = []

    # --- reads -------------------------------------------------------------

    def current(self) -> WorldSnapshot:
        return self._snapshot

    @property
    def extension_models(self) -> dict[str, type]:
        return dict(self._ext_models)

    @property
    def vertical_conflict_band_ft(self) -> int:
        return self._band

    @property
    def reset_count(self) -> int:
        """Number of committed `Reset` mutations (the StalenessMonitor restarts its
        never-heard-from baselines when it changes)."""
        return self._reset_count

    def subscribe_changes(self) -> Subscription[Change]:
        return Subscription(self._change_subs)

    def subscribe_triggers(self) -> Subscription[Trigger]:
        return Subscription(self._trigger_subs)

    # --- lifecycle ---------------------------------------------------------

    def start(self) -> asyncio.Task[None]:
        if self._closed:
            raise RuntimeError("WorldStateGraph is closed")
        if self._task is None:
            self._inbox = asyncio.Queue()
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name="world-state-graph"
            )
        return self._task

    async def aclose(self) -> None:
        self._closed = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._inbox is not None:
            while not self._inbox.empty():
                _, fut = self._inbox.get_nowait()
                if not fut.done():
                    fut.cancel()
        for sub in list(self._change_subs) + list(self._trigger_subs):
            sub.close()

    async def submit(self, m: Mutation) -> MutationResult:
        """Queue `m` and wait until the actor has processed it."""
        if self._closed:
            raise RuntimeError("WorldStateGraph is closed")
        if self._task is None or self._inbox is None:
            self.start()
        assert self._inbox is not None
        fut: asyncio.Future[MutationResult] = asyncio.get_running_loop().create_future()
        self._inbox.put_nowait((m, fut))
        return await fut

    async def ingest(self, msg: TypedMessage, received_at: float) -> None:
        """`MqttIngress` sink: wrap a parsed message as a mutation and submit it."""
        if isinstance(msg, SectorAlert):
            await self.submit(ApplySectorAlert(msg, received_at))
        elif _is_unit_message(msg):
            await self.submit(ApplyUnitMessage(msg, received_at))  # type: ignore[arg-type]
        else:
            _log.warning("ingress_message_ignored", message=type(msg).__name__)

    async def _run(self) -> None:
        assert self._inbox is not None
        while True:
            m, fut = await self._inbox.get()
            if fut.cancelled():
                continue
            result = self._process(m)
            if not fut.done():
                fut.set_result(result)

    # --- transaction -------------------------------------------------------

    def _process(self, m: Mutation) -> MutationResult:
        base = self._snapshot
        now = getattr(m, "received_at", None)
        if now is None:
            now = m.now if isinstance(m, AppTick) else self._clock.now()
        draft = WorldDraft(base, now, self._ext_models)
        force = False
        validation: ValidationResult | None = None
        approval: _ApprovalRecord | None = None
        try:
            if isinstance(m, ApplyUnitMessage) or isinstance(m, ApplySectorAlert):
                self._apply_message(draft, m.msg, now)
            elif isinstance(m, MarkStale):
                self._mark_stale(draft, m)
            elif isinstance(m, AppTick):
                self._app_tick(draft, m)
            elif isinstance(m, SetIncidentStatus):
                self._set_incident_status(draft, m)
            elif isinstance(m, RecordStreak):
                self._record_streak(draft, m)
            elif isinstance(m, ClearObstacle):
                self._clear_obstacle(draft, m)
            elif isinstance(m, RestoreUnit):
                self._restore_unit(draft, m)
            elif isinstance(m, IncidentRetry):
                self._incident_retry(draft, m)
            elif isinstance(m, IncidentCancel):
                self._incident_cancel(draft, m)
            elif isinstance(m, SetHaltLatch):
                self._set_halt_latch(draft, m)
            elif isinstance(m, ReleaseHaltLatch):
                self._release_halt_latch(draft, m)
            elif isinstance(m, UpsertRecoveryPending):
                self._upsert_recovery_pending(draft, m)
            elif isinstance(m, RemoveRecoveryPending):
                self._remove_recovery_pending(draft, m)
            elif isinstance(m, MarkRecoveryTimeout):
                self._mark_recovery_timeout(draft, m)
            elif isinstance(m, Reset):
                self._reset(draft, m)
                force = True
            elif isinstance(m, ApplyApprovedAction):
                validation, spec = self._apply_approved(draft, m)
                if m.proposed.commands:
                    approval = _ApprovalRecord(m.proposed, spec, base, base)
            elif isinstance(m, CompensatePublishFailure):
                self._compensate(draft, self._record(m.action_id), "PUBLISH_FAILED")
            elif isinstance(m, CompensateHaltLatched):
                self._compensate(draft, self._record(m.action_id), "HALT_LATCHED")
            elif isinstance(m, CompensateCmdRejected):
                self._compensate_cmd_rejected(draft, m)
            else:
                raise _Refused(f"unsupported mutation {type(m).__name__}")
        except _Rejected as rej:
            logs = tuple(draft.logs)
            _emit_logs(logs)
            return MutationResult(base, False, (), logs, None, rej.validation)
        except _Refused as exc:
            return self._finish_without_commit(base, m, draft, str(exc), "MUTATION_REFUSED")
        except Exception as exc:  # abort the whole transaction
            _log.exception("mutation_failed", mutation=type(m).__name__)
            return self._finish_without_commit(
                base, m, draft, f"{type(exc).__name__}: {exc}", "MUTATION_FAILED"
            )
        result = self._commit(base, m, draft, force)
        if validation is not None:
            result = MutationResult(
                result.snapshot,
                result.committed,
                result.triggers,
                result.logs,
                result.error,
                validation,
            )
        if approval is not None:
            self._remember(
                _ApprovalRecord(approval.action, approval.spec, base, result.snapshot)
            )
        if isinstance(m, Reset):
            # Effects of earlier approvals are gone; compensating them would corrupt the
            # canonical state.
            self._approvals.clear()
            self._approval_by_command.clear()
        return result

    def _finish_without_commit(
        self, base: WorldSnapshot, m: Mutation, draft: WorldDraft, error: str, event: str
    ) -> MutationResult:
        log = ReducerLog(event, {"mutation": type(m).__name__, "error": error})
        _emit_logs([*draft.logs, log])
        return MutationResult(base, False, (), (*draft.logs, log), error)

    def _commit(
        self, base: WorldSnapshot, m: Mutation, draft: WorldDraft, force: bool
    ) -> MutationResult:
        logs = tuple(draft.logs)
        triggers = tuple(draft.triggers)
        _emit_logs(logs)
        if not (draft.changed or force):
            return MutationResult(base, False, triggers, logs)
        new = draft.snapshot().model_copy(update={"version": base.version + 1})
        self._snapshot = new
        change = Change(new, new.version, m)
        for sub in list(self._change_subs):
            sub._put(change)
        for t in triggers:
            for tsub in list(self._trigger_subs):
                tsub._put(t)
        return MutationResult(new, True, triggers, logs)

    def _run_hook(self, draft: WorldDraft, ext: WorldStateExtension, hook: str, *args: Any) -> None:
        """Run one extension hook in a savepoint; a failing hook is rolled back and logged,
        leaving the core change and the other hooks' changes in place."""
        sp = draft.savepoint()
        try:
            getattr(ext, hook)(draft, *args)
        except Exception as exc:
            draft.rollback(sp)
            _log.exception("extension_hook_failed", key=ext.key, hook=hook)
            draft.log(
                "EXTENSION_HOOK_FAILED",
                key=ext.key,
                hook=hook,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _status_hooks(self, draft: WorldDraft, before: dict[str, UnitState]) -> None:
        for unit_id, old in before.items():
            new = draft.units.get(unit_id)
            if new is None:
                continue
            if new.status != old.status or new.stale != old.stale:
                for ext in self._extensions:
                    self._run_hook(draft, ext, "on_unit_status", unit_id, old, new)

    def _apply_message(self, draft: WorldDraft, msg: ReducerMessage, now: float) -> None:
        base = draft.snapshot()
        known: Container[str] = self._command_index() if self._command_index else frozenset()
        reduced, triggers, logs = reduce(
            base,
            msg,
            now,
            run_id=self._run_id,
            incident_seq=self._incident_seq + 1,
            known_commands=known,
        )
        draft.load(reduced)
        draft.triggers.extend(triggers)
        draft.logs.extend(logs)
        if any(t.kind == "NEW_INCIDENT" for t in triggers):
            self._incident_seq += 1
        applied = reduced is not base
        event_type: str | None = None
        if applied and not isinstance(msg, (Telemetry, SectorAlert)):
            event_type = getattr(msg, "type", None)
            for ext in self._extensions:
                self._run_hook(draft, ext, "on_unit_event", msg)
        self._status_hooks(draft, dict(base.units))
        if applied:
            if event_type is not None:
                self._dispatch_handlers(draft, event_type, msg)
            for t in triggers:
                if t.kind != event_type:  # an event's own trigger is not dispatched twice
                    self._dispatch_handlers(draft, t.kind, t)

    def _dispatch_handlers(self, draft: WorldDraft, event_type: str, event: Any) -> None:
        """Run the app event handlers for `event_type`, each in a savepoint: a failing handler
        is rolled back and logged, leaving the core change and the other handlers in place."""
        for handler in self._event_handlers:
            if not handler.handles(event_type):
                continue
            sp = draft.savepoint()
            try:
                handler.handle(draft, event)
            except Exception as exc:
                draft.rollback(sp)
                _log.exception("event_handler_failed", handler=handler.name, event_type=event_type)
                draft.log(
                    "EVENT_HANDLER_FAILED",
                    handler=handler.name,
                    event_type=event_type,
                    error=f"{type(exc).__name__}: {exc}",
                )

    def _mark_stale(self, draft: WorldDraft, m: MarkStale) -> None:
        unit = draft.units.get(m.unit_id)
        if unit is None:
            raise _Refused(f"unknown unit {m.unit_id!r}")
        if unit.stale or unit.last_telemetry_at != m.observed_telemetry_at:
            draft.log("MARK_STALE_SKIPPED", unit_id=m.unit_id, stale=unit.stale)
            return
        before = dict(draft.units)
        draft.update_unit(m.unit_id, stale=True)  # 1.4: Unit_Status unchanged
        stale = Trigger("STALE", draft.now, unit_id=m.unit_id)
        draft.emit(stale)
        draft.log("UNIT_STALE", unit_id=m.unit_id, last_telemetry_at=unit.last_telemetry_at)
        self._status_hooks(draft, before)
        self._dispatch_handlers(draft, "STALE", stale)

    def _app_tick(self, draft: WorldDraft, m: AppTick) -> None:
        ext = self._by_key.get(m.key)
        if ext is None:
            raise _Refused(f"no world-state extension registered under {m.key!r}")
        ext.on_tick(draft, m.now)  # an exception aborts the tick

    def _set_incident_status(self, draft: WorldDraft, m: SetIncidentStatus) -> None:
        incident = draft.incidents.get(m.incident_id)
        if incident is None:
            raise _Refused(f"unknown incident {m.incident_id!r}")
        if incident.status in TERMINAL:
            raise _Refused(f"incident {m.incident_id} is {incident.status} and cannot change")
        if m.status in TERMINAL:
            raise _Refused(f"SetIncidentStatus cannot set {m.status}")
        if m.status is IncidentStatus.AGENT_TIMEOUT and m.cause is None:
            raise _Refused("AGENT_TIMEOUT requires an Agent_Timeout_Cause")
        if m.status is not IncidentStatus.AGENT_TIMEOUT and m.cause is not None:
            raise _Refused(
                f"an Agent_Timeout_Cause is only recorded with AGENT_TIMEOUT, not {m.status}"
            )
        if incident.status == m.status and incident.timeout_cause == m.cause:
            return
        draft.update_incident(m.incident_id, status=m.status, timeout_cause=m.cause)
        draft.log(
            "INCIDENT_STATUS",
            incident_id=m.incident_id,
            previous=str(incident.status),
            status=str(m.status),
            cause=None if m.cause is None else str(m.cause),
        )

    def _record_streak(self, draft: WorldDraft, m: RecordStreak) -> None:
        incident = draft.incidents.get(m.incident_id)
        if incident is None:
            raise _Refused(f"unknown incident {m.incident_id!r}")
        if incident.status in TERMINAL:
            draft.log(
                "STREAK_IGNORED_TERMINAL",
                incident_id=m.incident_id,
                status=str(incident.status),
                kind=m.kind,
                source=m.source,
            )
            return
        if m.kind == "APPROVAL":
            if m.action_id is None:
                raise _Refused("an APPROVAL entry needs an action_id")
            log = streak.add_approval(incident.streak_log, m.action_id, m.has_commands, draft.now)
            draft.update_incident(m.incident_id, streak_log=log)
            return
        answers = m.action_id if m.source == "CMD_REJECTED" else None
        log = streak.add_rejection(incident.streak_log, m.source, draft.now, answers=answers)
        count = streak.rejection_streak(log)
        changes: dict[str, Any] = {"streak_log": log}
        escalate = count >= streak.ESCALATION_STREAK and incident.status is not IncidentStatus.NEEDS_OPERATOR
        if escalate:
            changes.update(status=IncidentStatus.NEEDS_OPERATOR, timeout_cause=None)
        draft.update_incident(m.incident_id, **changes)
        draft.log(
            "STREAK_REJECTION",
            incident_id=m.incident_id,
            source=m.source,
            action_id=m.action_id,
            streak=count,
        )
        if escalate:
            draft.log(
                "INCIDENT_STATUS",
                incident_id=m.incident_id,
                previous=str(incident.status),
                status=str(IncidentStatus.NEEDS_OPERATOR),
                cause=None,
                reason=f"Rejection_Streak reached {streak.ESCALATION_STREAK}",
            )

    # --- Operator controls (task 11.1) ---------------------------------------

    def _clear_obstacle(self, draft: WorldDraft, m: ClearObstacle) -> None:
        reason = draft.unlock_edge(m.edge_id)
        if reason is None:
            raise _Refused(f"{m.edge_id} is not a Locked_Edge")
        draft.log(
            "OBSTACLE_CLEARED",
            edge_id=m.edge_id,
            lock_reason=str(reason),
            session=m.session,
            at=draft.now,
        )
        for ext in self._extensions:
            self._run_hook(draft, ext, "on_obstacle_cleared", m.edge_id, reason, m.session)
        self._recovery_decision(draft, m.edge_id)

    def _recovery_decision(self, draft: WorldDraft, edge_id: EdgeId) -> None:
        """10.3, 10.9, 10.15: for each `FAULTED` Unit halted on the cleared Edge, decide against
        this snapshot whether its automatic `RECOVER` is blocked. Blocked -> Recovery_Pending
        (plus `RECOVERY_BLOCKED` for a blocked far Node); free -> nothing here, the
        RecoveryCoordinator submits the `RECOVER`."""
        for uid in sorted(draft.units):
            u = draft.units[uid]
            if u.halted_edge != edge_id:
                continue
            block = recovery_block(draft.units, uid, self._band)
            if block is None or not block.blocked:
                continue
            draft.update_unit(
                uid,
                recovery_pending=RecoveryPending(
                    far_node=block.far_node,  # type: ignore[arg-type]
                    blocking_unit=block.blocking_unit,  # type: ignore[arg-type]
                    blocking_status=block.blocking_status,
                    causes=block.causes,
                    since=draft.now,
                ),
            )
            draft.log(
                "RECOVERY_PENDING",
                unit_id=uid,
                edge_id=edge_id,
                far_node=block.far_node,
                blocking_unit=block.blocking_unit,
                blocking_status=None if block.blocking_status is None else str(block.blocking_status),
                causes=sorted(str(c) for c in block.causes),
                at=draft.now,
            )
            if RecoveryCause.BLOCKED_FAR_NODE in block.causes:
                draft.emit(Trigger("RECOVERY_BLOCKED", draft.now, unit_id=uid, node=block.far_node))

    # --- Recovery_Pending (task 11.7) -----------------------------------------

    def _upsert_recovery_pending(self, draft: WorldDraft, m: UpsertRecoveryPending) -> None:
        u = draft.units.get(m.unit_id)
        if u is None:
            raise _Refused(f"unknown unit {m.unit_id!r}")
        if u.status is not UnitStatus.FAULTED:
            raise _Refused(f"{m.unit_id} is {u.status}, not FAULTED")
        old = u.recovery_pending
        if old is None:
            new = RecoveryPending(
                far_node=m.far_node,
                blocking_unit=m.blocking_unit,
                blocking_status=m.blocking_status,
                causes=frozenset(m.causes),
                since=draft.now,
            )
        else:
            new = old.model_copy(
                update={
                    "far_node": m.far_node,
                    "blocking_unit": m.blocking_unit,
                    "blocking_status": m.blocking_status,
                    "causes": frozenset(m.causes),
                }
            )
            if new == old:
                return
        draft.update_unit(m.unit_id, recovery_pending=new)
        draft.log(
            "RECOVERY_PENDING_UPDATED" if old is not None else "RECOVERY_PENDING",
            unit_id=m.unit_id,
            far_node=m.far_node,
            blocking_unit=m.blocking_unit,
            blocking_status=None if m.blocking_status is None else str(m.blocking_status),
            causes=sorted(str(c) for c in m.causes),
        )

    def _remove_recovery_pending(self, draft: WorldDraft, m: RemoveRecoveryPending) -> None:
        u = draft.units.get(m.unit_id)
        if u is None:
            raise _Refused(f"unknown unit {m.unit_id!r}")
        if u.recovery_pending is None:
            return
        draft.update_unit(m.unit_id, recovery_pending=None)
        draft.log("RECOVERY_PENDING_REMOVED", unit_id=m.unit_id, reason=m.reason)

    def _mark_recovery_timeout(self, draft: WorldDraft, m: MarkRecoveryTimeout) -> None:
        u = draft.units.get(m.unit_id)
        if u is None:
            raise _Refused(f"unknown unit {m.unit_id!r}")
        rp = u.recovery_pending
        if rp is None or rp.since != m.since:
            raise _Refused(f"{m.unit_id} has no Recovery_Pending since {m.since}")
        if rp.timed_out:
            return
        draft.update_unit(m.unit_id, recovery_pending=rp.model_copy(update={"timed_out": True}))
        draft.log(
            "RECOVERY_TIMEOUT",
            unit_id=m.unit_id,
            blocking_unit=rp.blocking_unit,
            far_node=rp.far_node,
            causes=sorted(str(c) for c in rp.causes),
            since=rp.since,
            at=draft.now,
        )

    def _restore_unit(self, draft: WorldDraft, m: RestoreUnit) -> None:
        unit = draft.units.get(m.unit_id)
        if unit is None:
            raise _Refused(f"unknown unit {m.unit_id!r}")
        if not is_node(m.node):
            raise _Refused(f"{m.node!r} is not a Grid Node")
        if unit.status is not UnitStatus.AWAITING_RESTORE:
            raise _Refused(f"{m.unit_id} is {unit.status}, not AWAITING_RESTORE")
        for other in draft.units.values():
            if other.unit_id != m.unit_id and m.node in occupied(other):
                raise _Refused(f"{m.node} is Occupied by {other.unit_id}")
        before = dict(draft.units)
        draft.update_unit(
            m.unit_id,
            node=m.node,
            edge=None,
            status=UnitStatus.IDLE,
            halted_edge=None,
            far_node=None,
            active_route=None,
        )
        draft.log(
            "UNIT_RESTORED",
            unit_id=m.unit_id,
            node=m.node,
            previous_node=unit.node,
            session=m.session,
            at=draft.now,
        )
        self._status_hooks(draft, before)

    # --- Operator Incident resolution (task 11.5) ------------------------------

    def _incident_retry(self, draft: WorldDraft, m: IncidentRetry) -> None:
        incident = draft.incidents.get(m.incident_id)
        if incident is None:
            raise _Refused(f"incident_id {m.incident_id!r} is not a known Incident")
        if incident.status not in (IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT):
            raise _Refused(
                f"{m.incident_id} is {incident.status}; retry needs NEEDS_OPERATOR or AGENT_TIMEOUT"
            )
        holder = m.holding_unit(draft.base, incident) if m.holding_unit is not None else None
        status = IncidentStatus.IN_PROGRESS if holder is not None else IncidentStatus.OPEN
        draft.update_incident(
            m.incident_id,
            status=status,
            timeout_cause=None,
            streak_log=streak.add_retry(incident.streak_log, draft.now),
        )
        draft.log(
            "INCIDENT_RETRY",
            incident_id=m.incident_id,
            previous=str(incident.status),
            status=str(status),
            holding_unit=holder,
            session=m.session,
            at=draft.now,
        )

    def _incident_cancel(self, draft: WorldDraft, m: IncidentCancel) -> None:
        incident = draft.incidents.get(m.incident_id)
        if incident is None:
            raise _Refused(f"incident_id {m.incident_id!r} is not a known Incident")
        if incident.status in TERMINAL:
            raise _Refused(f"{m.incident_id} is {incident.status}; only an Open_Incident can be cancelled")
        problem = cancel_reason_error(m.reason)
        if problem is not None:
            raise _Refused(problem)
        # App effects first, while the Incident is still open, then the terminal status: one
        # update either way (24.3-24.5).
        for ext in self._extensions:
            self._run_hook(draft, ext, "on_incident_cancel", m.incident_id)
        draft.update_incident(
            m.incident_id,
            status=IncidentStatus.CANCELLED,
            timeout_cause=None,
            cancellation=Cancellation(reason=m.reason, session=m.session, at=draft.now),
        )
        draft.log(
            "INCIDENT_CANCELLED",
            incident_id=m.incident_id,
            previous=str(incident.status),
            reason=m.reason,
            session=m.session,
            at=draft.now,
        )

    # --- Halt_Latch (task 11.6) ------------------------------------------------
    # SetHaltLatch, ReleaseHaltLatch, and Reset are the only mutations that touch a Halt_Latch
    # (1.14, 25.17).

    def _known_units(self, draft: WorldDraft, unit_ids: tuple[UnitId, ...]) -> None:
        for uid in unit_ids:
            if uid not in draft.units:
                raise _Refused(f"unknown unit {uid!r}")

    def _set_halt_latch(self, draft: WorldDraft, m: SetHaltLatch) -> None:
        self._known_units(draft, m.unit_ids)
        newly = [uid for uid in dict.fromkeys(m.unit_ids) if not draft.units[uid].halt_latch]
        for uid in newly:
            draft._write_halt_latch(uid, True)
        draft.log(
            "HALT_LATCH_SET",
            unit_ids=list(m.unit_ids),
            newly_latched=newly,
            session=m.session,
            at=draft.now,
        )

    def _release_halt_latch(self, draft: WorldDraft, m: ReleaseHaltLatch) -> None:
        self._known_units(draft, m.unit_ids)
        released = [uid for uid in dict.fromkeys(m.unit_ids) if draft.units[uid].halt_latch]
        for uid in released:
            unit = draft._write_halt_latch(uid, False)
            pending = unit.recovery_pending
            if pending is not None and RecoveryCause.HALT_LATCHED in pending.causes:
                draft.update_unit(
                    uid,
                    recovery_pending=pending.model_copy(
                        update={"causes": pending.causes - {RecoveryCause.HALT_LATCHED}}
                    ),
                )
            draft.emit(Trigger("UNIT_RELEASED", draft.now, unit_id=uid))
        draft.log(
            "HALT_LATCH_RELEASED",
            unit_ids=released,
            session=m.session,
            at=draft.now,
        )

    # --- gated action transactions (task 6.4) --------------------------------

    @property
    def approved_command_ids(self) -> frozenset[str]:
        """Command ids of approvals the actor can still compensate."""
        return frozenset(self._approval_by_command)

    def _apply_approved(
        self, draft: WorldDraft, m: ApplyApprovedAction
    ) -> tuple[ValidationResult, ToolSpec]:
        action = m.proposed
        if action.action_id in self._approvals:
            raise _Rejected(
                _gate_error(action, f"action {action.action_id} was already applied")
            )
        result = m.gate.validate_action(action, draft.base)  # the current snapshot
        if not isinstance(result, ValidationResult):
            raise _Rejected(
                _gate_error(action, f"gate returned {type(result).__name__}, not ValidationResult")
            )
        if not result.approved:
            draft.log(
                "ACTION_REJECTED",
                action_id=action.action_id,
                tool=action.tool,
                reason_code=str(result.reason_code),
            )
            raise _Rejected(result)
        if result.action_id != action.action_id or result.action_digest != action.digest():
            raise _Rejected(_gate_error(action, "gate result does not match the action"))
        spec = self._tools.get(action.tool) if self._tools is not None else None
        if spec is None:
            raise _Rejected(
                _gate_error(action, f"tool {action.tool!r} is not registered with the graph")
            )
        try:
            for command, command_id in zip(action.commands, action.command_ids):
                if isinstance(command, RouteCommand):
                    draft.update_unit(
                        command.unit_id,  # type: ignore[arg-type]
                        active_route=ActiveRoute(
                            command_id=command_id,
                            waypoints=command.waypoints,  # type: ignore[arg-type]
                            flight_level_ft=command.flight_level_ft,
                            end_action=command.end_action,
                        ),
                    )
            spec.apply_effects(draft, action)
            # Route-level app state runs after the tool's own effects, so it sees their changes
            # (for example the custody a handoff just moved).
            for command, command_id in zip(action.commands, action.command_ids):
                if isinstance(command, RouteCommand):
                    for ext in self._extensions:
                        ext.on_route_approved(draft, command_id, command)
        except Exception as exc:  # 5.11: an effect error aborts the transaction
            _log.exception("action_effect_failed", action_id=action.action_id, tool=action.tool)
            raise _Rejected(
                _gate_error(action, f"effect failed: {type(exc).__name__}: {exc}")
            ) from exc
        draft.log(
            "ACTION_APPROVED",
            action_id=action.action_id,
            tool=action.tool,
            command_ids=list(action.command_ids),
        )
        return result, spec

    def _remember(self, record: _ApprovalRecord) -> None:
        self._approvals[record.action.action_id] = record
        for cid in record.action.command_ids:
            self._approval_by_command[cid] = record.action.action_id
        while len(self._approvals) > _MAX_APPROVAL_RECORDS:
            _, old = self._approvals.popitem(last=False)
            self._forget_commands(old)

    def _forget_commands(self, record: _ApprovalRecord) -> None:
        for cid in record.action.command_ids:
            if self._approval_by_command.get(cid) == record.action.action_id:
                del self._approval_by_command[cid]

    def _record(self, action_id: str) -> _ApprovalRecord:
        record = self._approvals.get(action_id)
        if record is None:
            raise _Refused(f"no approved action {action_id!r} to compensate")
        return record

    def _compensate(
        self,
        draft: WorldDraft,
        record: _ApprovalRecord,
        cause: CompensationCause,
        *,
        command_id: str | None = None,
        unit_id: UnitId | None = None,
    ) -> None:
        action = record.action
        # Clear the active_route of every ROUTE of this action that is still recorded; nothing
        # was delivered (publish failure, latch refusal) or the Unit refused it (CMD_REJECTED).
        ids = set(action.command_ids) if command_id is None else {command_id}
        for command, cid in zip(action.commands, action.command_ids):
            if cid not in ids or not isinstance(command, RouteCommand):
                continue
            unit = draft.units.get(command.unit_id)  # type: ignore[call-overload]
            if unit is not None and unit.active_route is not None:
                if unit.active_route.command_id == cid:
                    draft.update_unit(unit.unit_id, active_route=None)
        comp = Compensation(cause, record.before, record.approved, command_id, unit_id)
        record.spec.compensate(draft, action, comp)
        for command, cid in zip(action.commands, action.command_ids):
            if cid in ids and isinstance(command, RouteCommand):
                for ext in self._extensions:
                    ext.on_route_compensated(draft, cid, command, comp)
        del self._approvals[action.action_id]
        self._forget_commands(record)
        draft.log(
            "ACTION_COMPENSATED",
            action_id=action.action_id,
            tool=action.tool,
            cause=cause,
            command_id=command_id,
            unit_id=unit_id,
        )

    def _compensate_cmd_rejected(self, draft: WorldDraft, m: CompensateCmdRejected) -> None:
        action_id = self._approval_by_command.get(m.command_id)
        if action_id is None:
            raise _Refused(f"no approved action for command {m.command_id!r}")
        record = self._approvals[action_id]
        idx = record.action.command_ids.index(m.command_id)
        target = getattr(record.action.commands[idx], "unit_id", None)
        if target != m.unit_id:
            raise _Refused(f"command {m.command_id} was not sent to {m.unit_id}")
        self._compensate(
            draft, record, "CMD_REJECTED", command_id=m.command_id, unit_id=m.unit_id
        )

    def _reset(self, draft: WorldDraft, m: Reset) -> None:
        canonical = initial_snapshot(self._extensions)
        floors = _checked_seq_floor(m.seq_floor, canonical)
        draft.load(canonical)
        for key, state in canonical.ext.items():
            draft.set_ext(key, state)
        for unit_id, floor in floors.items():
            draft.update_unit(unit_id, last_seq=floor)  # 33.2: pre-reset messages are stale
        for ext in self._extensions:
            self._run_hook(draft, ext, "on_reset")
        self._reset_count += 1
        draft.log("WORLD_RESET", reset_count=self._reset_count, seq_floor=dict(floors))


def _checked_seq_floor(
    seq_floor: Mapping[str, int] | None, canonical: WorldSnapshot
) -> dict[str, int]:
    """Validate a `Reset.seq_floor` against the canonical snapshot (33.2); raises `_Refused`."""
    if seq_floor is None:
        return {}
    checked: dict[str, int] = {}
    for unit_id, floor in seq_floor.items():
        if unit_id not in canonical.units:
            raise _Refused(f"seq_floor names unknown Unit {unit_id!r}")
        if isinstance(floor, bool) or not isinstance(floor, int) or floor < 0:
            raise _Refused(
                f"seq_floor for {unit_id} must be a non-negative integer, got {floor!r}"
            )
        checked[unit_id] = floor
    return checked


_REDUCER_TYPES = get_args(ReducerMessage)


def _is_unit_message(msg: object) -> bool:
    return isinstance(msg, _REDUCER_TYPES) and not isinstance(msg, SectorAlert)


def _gate_error(action: ProposedAction, message: str) -> ValidationResult:
    """A rejected `GATE_ERROR` result for `action` (5.11); nothing is published for it."""
    try:
        digest = action.digest()
    except Exception:
        digest = "undigestable"
    return ValidationResult(
        approved=False,
        reason_code=ReasonCode.GATE_ERROR,
        message=message or "GATE_ERROR",
        action_id=action.action_id,
        action_digest=digest,
    )


def _emit_logs(logs: Iterable[ReducerLog]) -> None:
    for entry in logs:
        _log.info(entry.event.lower(), **dict(entry.fields))
