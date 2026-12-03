"""Per-session control rate limit (design "Dashboard server", stage 0; Requirements 25.14,
26.12, 26.13).

`SessionRateLimiter.admit(session_id, control_type, now)` decides one received message:

- `unit.halt` and `fleet.halt_all` (the E_Stop controls) are always admitted and never counted
  (26.13).
- Every other message is counted in its session's sliding 1 s window, whether it is malformed,
  unauthorized, later rejected, an `auth` handshake, `unit.release`, `fleet.release_all`, or
  itself rate-limited (design Open Item 17). It is rejected when the session had already sent
  Control_Rate_Limit counted messages in the preceding 1 s, that is with Clock times
  `t > now - 1`.

Only the most recent Control_Rate_Limit times are kept per session: the window holds at least
`limit` messages exactly when the `limit`-th most recent time is inside it. Memory stays
bounded under a flood.
"""

from __future__ import annotations

from collections import deque
from typing import Final

from ui_components.protocol import E_STOP_CONTROLS

__all__ = ["WINDOW_S", "SessionRateLimiter"]

WINDOW_S: Final = 1.0


class SessionRateLimiter:
    def __init__(self, limit: int, *, window_s: float = WINDOW_S) -> None:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("Control_Rate_Limit must be an integer from 1 to 100")
        self._limit = limit
        self._window = window_s
        self._times: dict[str, deque[float]] = {}

    @property
    def limit(self) -> int:
        return self._limit

    @staticmethod
    def is_exempt(control_type: object) -> bool:
        """True for the E_Stop controls, matched on the exact `type` string."""
        return isinstance(control_type, str) and control_type in E_STOP_CONTROLS

    def admit(self, session_id: str, control_type: object, now: float) -> bool:
        """Count the message (unless exempt) and return False if it is `RATE_LIMITED`."""
        if self.is_exempt(control_type):
            return True
        times = self._times.get(session_id)
        if times is None:
            times = self._times[session_id] = deque(maxlen=self._limit)
        limited = len(times) == self._limit and times[0] > now - self._window
        times.append(now)
        return not limited

    def forget(self, session_id: str) -> None:
        """Drop a closed session's window."""
        self._times.pop(session_id, None)
