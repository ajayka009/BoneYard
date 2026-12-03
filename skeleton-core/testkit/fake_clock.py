"""FakeClock: a deterministic `core_engine.clock.Clock` for tests.

Time only moves when the test calls `advance()`. Sleepers are resolved in deadline order
(ties in the order they started sleeping), and `now()` reads each sleeper's deadline at the
moment it is woken, so code that chains sleeps across one `advance()` sees consistent times.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools

__all__ = ["FakeClock"]


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)
        self._seq = itertools.count()
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self._now

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)  # yield once, like asyncio.sleep(0)
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self._now + seconds, next(self._seq), fut))
        await fut

    def advance(self, seconds: float) -> None:
        """Move time forward by `seconds`, waking every sleeper whose deadline is reached.

        Woken coroutines resume when the event loop next runs; use `advance_and_settle`
        to let them run before continuing.
        """
        if seconds < 0:
            raise ValueError("FakeClock cannot move backwards")
        target = self._now + seconds
        while self._sleepers and self._sleepers[0][0] <= target:
            deadline, _, fut = heapq.heappop(self._sleepers)
            self._now = max(self._now, deadline)
            if not fut.done():
                fut.set_result(None)
        self._now = target

    async def advance_and_settle(self, seconds: float, *, step: float | None = None) -> None:
        """Advance time, yielding to the event loop after each wake so woken tasks run.

        With `step`, time moves in increments of at most `step`, letting tasks that start a
        new sleep after waking be woken again within the same call.
        """
        if seconds < 0:
            raise ValueError("FakeClock cannot move backwards")
        if step is not None and step <= 0:
            raise ValueError("step must be positive")
        target = self._now + seconds
        while True:
            await _settle()
            due = self._sleepers[0][0] if self._sleepers else None
            nxt = target if due is None else min(due, target)
            if step is not None:
                nxt = min(nxt, self._now + step)
            self.advance(max(0.0, nxt - self._now))
            if self._now >= target and not (self._sleepers and self._sleepers[0][0] <= target):
                await _settle()
                return

    @property
    def pending_sleepers(self) -> int:
        """Number of sleepers not yet woken or cancelled."""
        return sum(1 for _, _, f in self._sleepers if not f.done())


async def _settle(rounds: int = 5) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)
