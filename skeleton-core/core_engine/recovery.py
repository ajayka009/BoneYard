"""RecoveryCoordinator: automatic `RECOVER` after Clear_Obstacle and Recovery_Pending upkeep
(Requirements 10.3, 10.9-10.13, 10.15, 10.16; design "RecoveryCoordinator", D18 E).

Per Unit it runs the design's small state machine, fed by every committed World_State_Graph
change:

- **None -> Armed.** A `ClearObstacle` commit removed the halted Edge of a `FAULTED` Unit. The
  decision is taken inside that mutation (`WorldStateGraph._recovery_decision`) against the
  snapshot that removed the lock: a blocked Unit already carries a Recovery_Pending (and, for a
  blocked far Node, a `RECOVERY_BLOCKED` trigger was raised, 10.9; a latch alone raises none,
  10.15). A Unit with a Recovery_Pending is always armed.
- **Armed/Pending -> Submit.** While armed, each change recomputes the block with the shared
  `recovery_block` predicate. With no cause left (far Node free of Vertical_Conflict Units and no
  Halt_Latch) the coordinator submits `__recover__(u)` through the SystemActionScheduler, so the
  gate and Command_Publisher decide (10.3). It never submits while a cause holds (10.10, 10.15).
- **Pending upkeep.** While a cause holds and a record exists, the record's blocker, blocker
  status (kept equal to the blocker's current Unit_Status, 10.10), and causes are kept current
  with `UpsertRecoveryPending`. A blocker that arrives after the decision does not create a
  record (design Open Item 18): the coordinator just waits.
- **Submit -> None.** An approved `RECOVER` removes the record in its approval transaction
  (`__recover__` effects, 10.12) and the Unit is disarmed. A rejected or unpublished `RECOVER`
  keeps the Unit armed (and any record) and is retried on the next change of the Unit or the
  Locked_Edges.
- **Timeout.** A record not yet timed out gets a timer on the Clock; after the
  Recovery_Wait_Timeout since the record's `since`, `MarkRecoveryTimeout` marks it
  `RECOVERY_TIMEOUT` and logs it, and the coordinator keeps waiting (10.11).
- **End.** A Unit that is no longer `FAULTED` on the same halted Edge (for example `OFFLINE`)
  loses its record (`RemoveRecoveryPending`, 10.12) and is disarmed; a `Reset` clears everything
  (the canonical snapshot has no record). A `CMD_REJECTED` for a `RECOVER` (recorded as
  `last_recover_rejection` by the `__recover__` compensation) ends automatic recovery for the
  current fault (10.13); Unit_Recover stays available to the Operator.

A Unit made `FAULTED` by a `HALT` on an Edge has no Locked_Edge, so Clear_Obstacle never arms it;
it is recovered only by Unit_Recover (D18 B).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import structlog

from core_engine.actions.builtins import RECOVER
from core_engine.actions.models import ReasonCode
from core_engine.clock import Clock
from core_engine.world_state.graph import (
    Change,
    ClearObstacle,
    MarkRecoveryTimeout,
    Mutation,
    MutationResult,
    RemoveRecoveryPending,
    Reset,
    Subscription,
    UpsertRecoveryPending,
)
from core_engine.world_state.models import UnitStatus, WorldSnapshot
from core_engine.world_state.recovery import recovery_block

__all__ = ["DEFAULT_RECOVERY_WAIT_TIMEOUT_S", "RecoveryCoordinator"]

_log = structlog.get_logger(__name__)

DEFAULT_RECOVERY_WAIT_TIMEOUT_S = 60.0


class _World(Protocol):
    def current(self) -> WorldSnapshot: ...

    async def submit(self, m: Mutation) -> MutationResult: ...

    def subscribe_changes(self) -> Subscription[Change]: ...


class _Outcome(Protocol):
    @property
    def reason_code(self) -> ReasonCode: ...

    @property
    def message(self) -> str: ...


class _SystemActions(Protocol):
    async def submit(
        self,
        tool: str,
        args: Mapping[str, Any],
        *,
        incident_id: str | None = None,
        session: str | None = None,
    ) -> _Outcome: ...


@dataclass(frozen=True)
class _Arm:
    halted_edge: str
    attempt_key: tuple[Any, ...] | None = None  # state at the last failed RECOVER submission


class RecoveryCoordinator:
    def __init__(
        self,
        world: _World,
        system: _SystemActions,
        clock: Clock,
        *,
        recovery_wait_timeout_s: float = DEFAULT_RECOVERY_WAIT_TIMEOUT_S,
        vertical_conflict_band_ft: int = 0,
    ) -> None:
        if isinstance(recovery_wait_timeout_s, bool) or not isinstance(recovery_wait_timeout_s, (int, float)):
            raise TypeError("recovery_wait_timeout_s must be a number")
        if not 10.0 <= float(recovery_wait_timeout_s) <= 600.0:
            raise ValueError("recovery_wait_timeout_s must be 10..600 s (10.14)")
        if not 0 <= vertical_conflict_band_ft <= 1_000:
            raise ValueError("vertical_conflict_band_ft must be 0..1000")
        self._world = world
        self._system = system
        self._clock = clock
        self._timeout = float(recovery_wait_timeout_s)
        self._band = vertical_conflict_band_ft
        self._armed: dict[str, _Arm] = {}
        self._disarmed: dict[str, str] = {}  # unit -> halted Edge whose RECOVER was CMD_REJECTED
        self._timers: dict[str, tuple[float, asyncio.Task[None]]] = {}
        self._rejections: dict[str, str | None] = {
            uid: u.last_recover_rejection for uid, u in world.current().units.items()
        }
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    # --- introspection -------------------------------------------------------------

    @property
    def armed_units(self) -> frozenset[str]:
        """Units waiting for an automatic `RECOVER` (Armed or Pending)."""
        return frozenset(self._armed)

    @property
    def recovery_wait_timeout_s(self) -> float:
        return self._timeout

    # --- lifecycle -------------------------------------------------------------------

    def start(self) -> asyncio.Task[None]:
        if self._task is None:
            changes = self._world.subscribe_changes()
            self._task = asyncio.get_running_loop().create_task(self._run(changes), name="recovery-coordinator")
        return self._task

    async def aclose(self) -> None:
        task, self._task = self._task, None
        for _, timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _run(self, changes: Subscription[Change]) -> None:
        try:
            await self._safe(None)  # records present at start (for example an initial snapshot)
            async for change in changes:
                await self._safe(change)
        finally:
            changes.close()

    async def _safe(self, change: Change | None) -> None:
        try:
            await self.on_change(change)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("recovery_coordinator_failed")

    # --- the state machine -------------------------------------------------------------

    async def on_change(self, change: Change | None) -> None:
        """Process one committed change (or, with None, the current snapshot)."""
        async with self._lock:
            await self._process(change)

    async def _process(self, change: Change | None) -> None:
        mutation = change.mutation if change is not None else None
        if isinstance(mutation, Reset):
            self._armed.clear()
            self._disarmed.clear()
            self._cancel_all_timers()
        snap = change.snapshot if change is not None else self._world.current()

        # A RECOVER answered with CMD_REJECTED ends automatic recovery for the fault (10.13).
        for uid, u in snap.units.items():
            prev = self._rejections.get(uid)
            self._rejections[uid] = u.last_recover_rejection
            if u.last_recover_rejection is not None and u.last_recover_rejection != prev:
                if u.halted_edge is not None:
                    self._disarmed[uid] = u.halted_edge
                if self._armed.pop(uid, None) is not None:
                    _log.info("recovery_disarmed_cmd_rejected", unit_id=uid, command_id=u.last_recover_rejection)

        # Forget disarms of faults that ended.
        for uid in list(self._disarmed):
            u = snap.units.get(uid)
            if u is None or u.status is not UnitStatus.FAULTED or u.halted_edge != self._disarmed[uid]:
                del self._disarmed[uid]

        # Arm: Units whose halted Edge this ClearObstacle removed, and Units with a record.
        cleared = mutation.edge_id if isinstance(mutation, ClearObstacle) else None
        for uid, u in snap.units.items():
            if u.status is not UnitStatus.FAULTED or u.halted_edge is None or uid in self._armed:
                continue
            if self._disarmed.get(uid) == u.halted_edge:
                continue
            if (cleared is not None and u.halted_edge == cleared) or u.recovery_pending is not None:
                self._armed[uid] = _Arm(u.halted_edge)
                _log.info("recovery_armed", unit_id=uid, halted_edge=u.halted_edge)

        # Records of Units no longer faulted on the same Edge are removed (10.12: OFFLINE).
        for uid, u in snap.units.items():
            if u.recovery_pending is None:
                continue
            arm = self._armed.get(uid)
            if u.status is not UnitStatus.FAULTED or u.halted_edge is None or (
                arm is not None and arm.halted_edge != u.halted_edge
            ):
                self._armed.pop(uid, None)
                await self._world.submit(RemoveRecoveryPending(uid, reason=f"unit {u.status}"))  # type: ignore[arg-type]

        for uid in sorted(self._armed):
            await self._step(uid, snap)

        self._sync_timers(self._world.current())

    async def _step(self, uid: str, snap: WorldSnapshot) -> None:
        arm = self._armed[uid]
        u = snap.units.get(uid)
        if u is None or u.status is not UnitStatus.FAULTED or u.halted_edge != arm.halted_edge:
            del self._armed[uid]
            return
        if u.halted_edge in snap.locked_edges:
            return  # relocked: wait for the next Clear_Obstacle (5.2)
        block = recovery_block(snap.units, uid, self._band)
        if block is None:
            del self._armed[uid]
            return
        if block.blocked:
            rp = u.recovery_pending
            if rp is not None and (
                rp.far_node != block.far_node
                or rp.blocking_unit != block.blocking_unit
                or rp.blocking_status != block.blocking_status
                or rp.causes != block.causes
            ):
                await self._world.submit(
                    UpsertRecoveryPending(
                        uid,  # type: ignore[arg-type]
                        block.far_node,  # type: ignore[arg-type]
                        block.causes,
                        block.blocking_unit,  # type: ignore[arg-type]
                        block.blocking_status,
                    )
                )
            return
        key = (u, snap.locked_edges)
        if arm.attempt_key is not None and arm.attempt_key == key:
            return  # the last attempt on this exact state failed; wait for a change
        out = await self._system.submit(RECOVER, {"unit_id": uid})
        if out.reason_code is ReasonCode.APPROVED:
            self._armed.pop(uid, None)
            _log.info("recovery_submitted", unit_id=uid)
        else:
            if uid in self._armed:
                self._armed[uid] = _Arm(arm.halted_edge, key)
            _log.info(
                "recovery_not_submitted",
                unit_id=uid,
                reason_code=str(out.reason_code),
                message=out.message,
            )

    # --- RECOVERY_TIMEOUT timers (10.11) ------------------------------------------------

    def _sync_timers(self, snap: WorldSnapshot) -> None:
        for uid, u in snap.units.items():
            rp = u.recovery_pending
            current = self._timers.get(uid)
            if rp is None or rp.timed_out:
                if current is not None:
                    current[1].cancel()
                    del self._timers[uid]
                continue
            if current is not None and current[0] == rp.since and not current[1].done():
                continue
            if current is not None:
                current[1].cancel()
            delay = max(0.0, rp.since + self._timeout - self._clock.now())
            task = asyncio.get_running_loop().create_task(
                self._timeout_after(uid, rp.since, delay), name=f"recovery-timeout-{uid}"
            )
            self._timers[uid] = (rp.since, task)

    async def _timeout_after(self, uid: str, since: float, delay: float) -> None:
        await self._clock.sleep(delay)
        r = await self._world.submit(MarkRecoveryTimeout(uid, since))  # type: ignore[arg-type]
        if not r.ok:
            _log.info("recovery_timeout_skipped", unit_id=uid, error=r.error)

    def _cancel_all_timers(self) -> None:
        for _, timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
