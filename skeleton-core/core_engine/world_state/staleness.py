"""StalenessMonitor: marks a Unit Stale after 3 s without telemetry (Requirement 1.4).

Every 250 ms on the injected Clock the monitor reads the current snapshot and submits a
`MarkStale` mutation for each Unit that is not Stale and whose last applied telemetry is more
than 3 s old. With a 250 ms period a Unit becomes Stale at most ~250 ms after the 3 s mark,
inside the 500 ms budget of 1.4. The Unit_Status is left unchanged; the next applied telemetry
clears the Stale flag (1.9, done by the reducer).

A Unit that has sent no telemetry since startup or since the last reset is measured from the
moment the monitor first saw it without telemetry, so a device that never reports also becomes
Stale (fail closed: a silent Unit is not an Available_Unit). The baselines restart after each
committed `Reset`, so a reset does not mark Units Stale before the simulator reconnects them.

`MarkStale` carries the `last_telemetry_at` the monitor observed; the actor skips it if
telemetry was applied in between.
"""

from __future__ import annotations

import asyncio

import structlog

from core_engine.clock import Clock
from core_engine.grid import UnitId
from core_engine.world_state.graph import MarkStale, WorldStateGraph

__all__ = ["CHECK_INTERVAL_S", "STALE_AFTER_S", "StalenessMonitor"]

_log = structlog.get_logger(__name__)

STALE_AFTER_S = 3.0
CHECK_INTERVAL_S = 0.25


class StalenessMonitor:
    def __init__(
        self,
        world: WorldStateGraph,
        clock: Clock,
        *,
        stale_after_s: float = STALE_AFTER_S,
        interval_s: float = CHECK_INTERVAL_S,
    ) -> None:
        if stale_after_s <= 0 or interval_s <= 0:
            raise ValueError("stale_after_s and interval_s must be positive")
        self._world = world
        self._clock = clock
        self._stale_after = stale_after_s
        self._interval = interval_s
        self._silent_since: dict[UnitId, float] = {}
        self._reset_count = world.reset_count
        self._task: asyncio.Task[None] | None = None

    async def run(self) -> None:
        """Check, then sleep one interval, until cancelled."""
        while True:
            try:
                await self.check()
            except asyncio.CancelledError:
                raise
            except Exception:  # keep monitoring after an unexpected error
                _log.exception("staleness_check_failed")
            await self._clock.sleep(self._interval)

    def start(self) -> asyncio.Task[None]:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(
                self.run(), name="staleness-monitor"
            )
        return self._task

    async def aclose(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def check(self) -> list[UnitId]:
        """Run one check; return the Units for which a `MarkStale` was committed."""
        if self._world.reset_count != self._reset_count:
            self._reset_count = self._world.reset_count
            self._silent_since.clear()
        now = self._clock.now()
        snapshot = self._world.current()
        marked: list[UnitId] = []
        for unit in snapshot.units.values():
            if unit.last_telemetry_at is None:
                since = self._silent_since.setdefault(unit.unit_id, now)
            else:
                self._silent_since.pop(unit.unit_id, None)
                since = unit.last_telemetry_at
            if unit.stale or now - since <= self._stale_after:
                continue
            result = await self._world.submit(MarkStale(unit.unit_id, unit.last_telemetry_at))
            if result.committed:
                marked.append(unit.unit_id)
        return marked
