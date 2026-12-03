"""Injected time source (glossary: Clock).

The Policy_Gate, the App 1 SLA tracker, the App 2 timers, the staleness monitor, and the
Demo_Scenario_Runner read time only through a `Clock`, so tests can substitute
`boneyard_testkit.fake_clock.FakeClock`. Times are float seconds on a monotonic scale.
"""

from __future__ import annotations

import asyncio
import time
from typing import Protocol, runtime_checkable

__all__ = ["Clock", "SystemClock"]


@runtime_checkable
class Clock(Protocol):
    """Monotonic time source in seconds."""

    def now(self) -> float:
        """Current time in seconds."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Suspend the caller until `seconds` have elapsed on this Clock."""
        ...


class SystemClock:
    """Production Clock: the running event loop's monotonic time and `asyncio.sleep`."""

    def now(self) -> float:
        try:
            return asyncio.get_running_loop().time()
        except RuntimeError:
            # No running loop (for example during startup); the default loop clock is
            # time.monotonic(), so values stay on the same scale.
            return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))
