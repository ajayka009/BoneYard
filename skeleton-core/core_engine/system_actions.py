"""SystemActionScheduler: core-originated actions through the gate and publisher (Requirement
6.7, 8.9; design "Core_Engine concurrency model").

Every system action follows the same path as a Tool_Call (design "Action pipeline"):

1. `ActionResolver.resolve` with `origin="SYSTEM"` (the run's shared resolver, so command ids
   stay unique within the run, 6.4);
2. `ApplyApprovedAction(proposed, gate)`: the gate validates against the current snapshot;
3. `CommandPublisher.publish(proposed, validation)` only for an approved Validation_Result.

The scheduler submits:

- `__pad_state__(pad, state)` for every configured Vertiport_Pad once at `start()` and then
  whenever the derived state (`core_engine.pads.pad_state`) changes on a committed snapshot
  (8.9). A state is remembered as sent only when its command was published, so a rejected or
  failed publish is retried on the next commit.
- `__sector_complete__(sector)` on request (`request_sector_complete`) from Incident_Cancel
  (24.6).
- `__sector_complete__(sector)` for a `SECTOR_COMPLETE` trigger (App 2 completion, 18.8). An app
  raises that trigger in the transaction that sets its Incident to `COMPLETE`. The scheduler
  sends the command only when the Incident is `COMPLETE` on the current snapshot. An Incident
  cancelled by Incident_Cancel is `CANCELLED`, so this path never sends a second `COMPLETE` for
  it; Incident_Cancel already sent one through `request_sector_complete`.

The automatic `__recover__` belongs to the RecoveryCoordinator (task 11.7) and `__halt__` to the
E-Stop path (task 11.6); both may use `submit` as well.

Wayside COMPLETE retry (task 29.2, Requirement 32). When the Command_Publisher discards a wayside
`COMPLETE` because the Broker is down, `note_publish_failed` records a `PendingWaysideComplete` for
its Sector. A loop wakes every 0.5 s on the Clock and sends a new `__sector_complete__` when the
connection has just come back or the last attempt was at least 2 s ago. A record is removed when a
retry publishes, when the Sector has an Open_Incident, when a simulation reset has happened since
the record was made, or 300 s after its first failure. The Incident itself is never changed.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final, Protocol

import structlog

from core_engine.actions.builtins import PAD_STATE, SECTOR_COMPLETE
from core_engine.actions.models import (
    ProposedAction,
    ReasonCode,
    SectorCommand,
    ToolCall,
    ValidationResult,
)
from core_engine.actions.resolver import ActionResolver, NoRoute
from core_engine.clock import Clock
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.pads import PAD_NODES, PadState, pad_state
from core_engine.world_state.graph import ApplyApprovedAction, Change, Mutation, MutationResult, Subscription
from core_engine.world_state.models import TERMINAL, IncidentStatus, WorldSnapshot
from core_engine.world_state.reducer import Trigger

__all__ = [
    "PendingWaysideComplete",
    "SystemActionOutcome",
    "SystemActionScheduler",
    "WAYSIDE_RETRY_CAP_S",
    "WAYSIDE_RETRY_INTERVAL_S",
    "WAYSIDE_RETRY_TICK_S",
]

_log = structlog.get_logger(__name__)

SECTOR_COMPLETE_TRIGGER: Final = "SECTOR_COMPLETE"

WAYSIDE_RETRY_TICK_S: Final = 0.5  # how often the retry loop wakes on the Clock
WAYSIDE_RETRY_INTERVAL_S: Final = 2.0  # minimum gap between attempts while connected (32.2)
WAYSIDE_RETRY_CAP_S: Final = 300.0  # a record is dropped this long after its first failure (32.3)


@dataclass(frozen=True)
class PendingWaysideComplete:
    """A wayside `COMPLETE` for `sector` that the Command_Publisher discarded (Requirement 32.1).

    `created_at` is the Clock time of the first failure, and the 300 s cap counts from it, even
    after retries. `last_attempt_at` is the Clock time of the latest failed attempt. `reset_count`
    is the World_State_Graph reset count when the record was made."""

    sector: str
    incident_id: str | None
    created_at: float
    last_attempt_at: float
    reset_count: int


class _World(Protocol):
    def current(self) -> WorldSnapshot: ...

    async def submit(self, m: Mutation) -> MutationResult: ...

    def subscribe_changes(self) -> Subscription[Change]: ...

    def subscribe_triggers(self) -> Subscription[Trigger]: ...

    @property
    def reset_count(self) -> int: ...


class _PublishOutcome(Protocol):
    reason_code: ReasonCode
    message: str
    command_ids: tuple[str, ...]


class _Publisher(Protocol):
    async def publish(self, action: ProposedAction, result: ValidationResult) -> _PublishOutcome: ...


@dataclass(frozen=True)
class SystemActionOutcome:
    """Result of one system action. `published` is true only when the gate approved it and the
    Command_Publisher published every command."""

    tool: str
    reason_code: ReasonCode
    message: str
    action_id: str | None = None
    command_ids: tuple[str, ...] = ()

    @property
    def published(self) -> bool:
        return self.reason_code is ReasonCode.APPROVED


class SystemActionScheduler:
    def __init__(
        self,
        world: _World,
        resolver: ActionResolver,
        gate: BasePolicyGate,
        publisher: _Publisher,
        *,
        vertiport_pads: Collection[str] = frozenset(),
        clock: Clock | None = None,
        is_connected: Callable[[], bool] | None = None,
    ) -> None:
        """`clock` and `is_connected` enable the wayside COMPLETE retry (task 29.2). Without a
        clock, a discarded wayside COMPLETE is logged and not retried. Without `is_connected`,
        the link is treated as always up."""
        pads = frozenset(vertiport_pads)
        if not pads <= PAD_NODES:
            raise ValueError(f"Vertiport_Pads may be installed only at A1 or A4, got {sorted(pads)}")
        self._world = world
        self._resolver = resolver
        self._gate = gate
        self._publisher = publisher
        self._pads = tuple(sorted(pads))
        self._sent: dict[str, PadState] = {}
        self._task: asyncio.Task[None] | None = None
        self._sector_task: asyncio.Task[None] | None = None
        self._clock = clock
        self._is_connected: Callable[[], bool] = is_connected or (lambda: True)
        self._wayside: dict[str, PendingWaysideComplete] = {}
        self._retry_in_flight: str | None = None  # the Sector whose retry is being submitted
        self._retry_task: asyncio.Task[None] | None = None

    @property
    def pads(self) -> tuple[str, ...]:
        return self._pads

    @property
    def sent_pad_states(self) -> Mapping[str, PadState]:
        """The last `PAD_STATE` published per pad."""
        return dict(self._sent)

    @property
    def pending_wayside_completes(self) -> Mapping[str, PendingWaysideComplete]:
        """The wayside `COMPLETE`s still to retry, keyed by Sector."""
        return dict(self._wayside)

    # --- generic path ------------------------------------------------------------

    async def submit(
        self,
        tool: str,
        args: Mapping[str, Any],
        *,
        incident_id: str | None = None,
        session: str | None = None,
    ) -> SystemActionOutcome:
        """Resolve, gate, and publish one system action (6.7). Nothing is published unless the
        gate approves it."""
        call = ToolCall(call_id="sys-" + uuid.uuid4().hex[:12], tool=tool, args=dict(args), origin="SYSTEM")
        try:
            resolved = self._resolver.resolve(
                call, self._world.current(), incident_id=incident_id, session=session
            )
        except Exception as exc:
            _log.exception("system_action_resolve_failed", tool=tool)
            return SystemActionOutcome(tool, ReasonCode.GATE_ERROR, f"resolve failed: {type(exc).__name__}: {exc}")
        if isinstance(resolved, NoRoute):
            return SystemActionOutcome(tool, ReasonCode.NO_ROUTE, resolved.message)

        mr = await self._world.submit(ApplyApprovedAction(resolved, self._gate))
        validation = mr.validation
        if validation is None:
            return SystemActionOutcome(
                tool, ReasonCode.GATE_ERROR, mr.error or "no Validation_Result", resolved.action_id
            )
        if not validation.approved:
            _log.warning(
                "system_action_rejected",
                tool=tool,
                action_id=resolved.action_id,
                reason_code=str(validation.reason_code),
                message=validation.message,
            )
            return SystemActionOutcome(tool, validation.reason_code, validation.message, resolved.action_id)

        out = await self._publisher.publish(resolved, validation)
        if out.reason_code is not ReasonCode.APPROVED:
            _log.warning(
                "system_action_not_published",
                tool=tool,
                action_id=resolved.action_id,
                reason_code=str(out.reason_code),
            )
        return SystemActionOutcome(
            tool, out.reason_code, out.message, resolved.action_id, tuple(out.command_ids)
        )

    async def request_sector_complete(
        self, sector: str = "D2", *, incident_id: str | None = None, session: str | None = None
    ) -> SystemActionOutcome:
        """Submit `__sector_complete__(sector)` (18.8, 24.6)."""
        return await self.submit(SECTOR_COMPLETE, {"sector": sector}, incident_id=incident_id, session=session)

    # --- wayside COMPLETE retry (task 29.2, Requirement 32) ---------------------------------

    def note_publish_failed(self, action: ProposedAction) -> None:
        """Record a wayside `COMPLETE` that the Command_Publisher discarded (Requirement 32.1).

        Actions without a wayside `COMPLETE` are ignored. A failed retry keeps the record's
        `created_at` and `reset_count`, so the 300 s cap counts from the first failure. Any other
        failure for the Sector replaces the record, since it is the newer one."""
        command = next(
            (c for c in action.commands if isinstance(c, SectorCommand) and c.cmd == "COMPLETE"),
            None,
        )
        if command is None:
            return
        if self._clock is None:
            _log.error(
                "wayside_complete_not_recorded",
                sector=command.sector,
                action_id=action.action_id,
                detail="no clock configured, so the COMPLETE cannot be retried",
            )
            return
        now = self._clock.now()
        current = self._wayside.get(command.sector)
        if current is not None and self._retry_in_flight == command.sector:
            self._wayside[command.sector] = replace(current, last_attempt_at=now)
            return
        self._wayside[command.sector] = PendingWaysideComplete(
            sector=command.sector,
            incident_id=action.incident_id,
            created_at=now,
            last_attempt_at=now,
            reset_count=self._world.reset_count,
        )
        _log.warning(
            "wayside_complete_pending",
            sector=command.sector,
            incident_id=action.incident_id,
            action_id=action.action_id,
        )

    async def _run_wayside_retries(self, clock: Clock) -> None:
        """Wake every 0.5 s on the Clock and retry the pending wayside COMPLETEs (32.2)."""
        was_connected = self._is_connected()
        while True:
            await clock.sleep(WAYSIDE_RETRY_TICK_S)
            connected = self._is_connected()
            just_reconnected = connected and not was_connected
            was_connected = connected
            try:
                await self._retry_wayside_completes(
                    clock, connected=connected, just_reconnected=just_reconnected
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception("wayside_complete_retry_error")

    async def _retry_wayside_completes(
        self, clock: Clock, *, connected: bool, just_reconnected: bool
    ) -> None:
        for sector in list(self._wayside):
            record = self._wayside.get(sector)
            if record is None:
                continue  # removed or replaced while an earlier retry was awaited
            now = clock.now()
            reason = self._retirement_reason(record, now)
            if reason is not None:
                self._retire(record, reason)
                continue
            if not connected:
                continue  # no attempt while the Broker is down (32.2)
            due = now - record.last_attempt_at >= WAYSIDE_RETRY_INTERVAL_S
            if just_reconnected or due:
                await self._attempt_wayside_complete(clock, record)

    def _retirement_reason(self, record: PendingWaysideComplete, now: float) -> str | None:
        """Why a record must be dropped without a retry, or None (Requirement 32.3)."""
        if self._world.reset_count != record.reset_count:
            return "reset"
        incidents = self._world.current().incidents.values()
        if any(i.sector == record.sector and i.status not in TERMINAL for i in incidents):
            return "new_incident"
        if now - record.created_at >= WAYSIDE_RETRY_CAP_S:
            return "expired"
        return None

    async def _attempt_wayside_complete(self, clock: Clock, record: PendingWaysideComplete) -> None:
        sector = record.sector
        self._retry_in_flight = sector
        try:
            outcome = await self.request_sector_complete(sector, incident_id=record.incident_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("wayside_complete_retry_error", sector=sector)
            outcome = None
        finally:
            self._retry_in_flight = None

        if outcome is not None and outcome.published:
            self._retire(record, "published")
            return
        # A discarded publish already replaced the record (see note_publish_failed). Anything
        # else (a gate or serialization refusal) keeps the record, so only the timestamp moves.
        if self._wayside.get(sector) is record:
            self._wayside[sector] = replace(record, last_attempt_at=clock.now())
        _log.warning(
            "wayside_complete_retry_failed",
            sector=sector,
            incident_id=record.incident_id,
            reason_code=None if outcome is None else str(outcome.reason_code),
            message=None if outcome is None else outcome.message,
        )

    def _retire(self, record: PendingWaysideComplete, reason: str) -> None:
        if self._wayside.get(record.sector) is not record:
            return  # a newer record for the Sector is still pending
        del self._wayside[record.sector]
        _log.info(
            "wayside_complete_retry_done",
            sector=record.sector,
            reason=reason,
            incident_id=record.incident_id,
            created_at=record.created_at,
        )

    # --- pad state -----------------------------------------------------------------

    async def sync_pads(self) -> None:
        """Submit `__pad_state__` for every pad whose derived state differs from the last state
        published (all pads on the first call)."""
        snapshot = self._world.current()
        for pad in self._pads:
            state = pad_state(snapshot, pad)
            if self._sent.get(pad) == state:
                continue
            out = await self.submit(PAD_STATE, {"pad": pad, "state": state})
            if out.published:
                self._sent[pad] = state

    def start(self) -> asyncio.Task[None] | None:
        """Start the pad watcher (no pad task when no pad is configured) and the sector watcher
        that answers `SECTOR_COMPLETE` triggers. The first pad sync runs right away; later syncs
        follow each committed World_State_Graph change. Returns the pad task, or None."""
        loop = asyncio.get_running_loop()
        if self._sector_task is None:
            triggers = self._world.subscribe_triggers()  # before any commit this watcher must see
            self._sector_task = loop.create_task(self._run_sector_completes(triggers), name="system-actions-sector")
        if self._retry_task is None and self._clock is not None:
            self._retry_task = loop.create_task(
                self._run_wayside_retries(self._clock), name="system-actions-wayside-retry"
            )
        if self._task is None and self._pads:
            changes = self._world.subscribe_changes()  # before the first sync: no commit missed
            self._task = loop.create_task(self._run(changes), name="system-actions-pads")
        return self._task

    async def _run_sector_completes(self, triggers: Subscription[Trigger]) -> None:
        try:
            async for trigger in triggers:
                if trigger.kind != SECTOR_COMPLETE_TRIGGER:
                    continue
                try:
                    await self._complete_sector_for(trigger)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _log.exception("sector_complete_failed", incident_id=trigger.incident_id)
        finally:
            triggers.close()

    async def _complete_sector_for(self, trigger: Trigger) -> None:
        """Send the gated wayside `COMPLETE` for a completed Incident (18.8). Only a `COMPLETE`
        Incident qualifies: a cancelled Incident already had its COMPLETE from Incident_Cancel."""
        incident = self._world.current().incidents.get(trigger.incident_id or "")
        if incident is None or incident.status is not IncidentStatus.COMPLETE:
            _log.info(
                "sector_complete_skipped",
                incident_id=trigger.incident_id,
                status=None if incident is None else str(incident.status),
            )
            return
        out = await self.request_sector_complete(incident.sector, incident_id=incident.incident_id)
        if not out.published:
            _log.warning(
                "sector_complete_not_published",
                incident_id=incident.incident_id,
                sector=incident.sector,
                reason_code=str(out.reason_code),
                message=out.message,
            )

    async def _run(self, changes: Subscription[Change]) -> None:
        try:
            await self._safe_sync()
            async for _ in changes:
                if changes.pending():
                    continue  # pad_state reads the latest snapshot; skip intermediate commits
                await self._safe_sync()
        finally:
            changes.close()

    async def _safe_sync(self) -> None:
        try:
            await self.sync_pads()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("pad_state_sync_failed")

    async def aclose(self) -> None:
        for attr in ("_task", "_sector_task", "_retry_task"):
            task = getattr(self, attr)
            setattr(self, attr, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
