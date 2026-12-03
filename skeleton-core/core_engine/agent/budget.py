"""LLM token limits and the cycle rate limit (design "CycleRunner limits and agent mode";
Requirements 4.12, 12.7, 26.3, 26.4, 26.5, 26.10).

- `TokenBudget` holds the Cycle_Token_Cap and the Run_Token_Budget with the running cycle's and
  the run's token totals. Totals live here, outside the World_State_Graph snapshot, so a
  simulation reset leaves them unchanged (12.7).
- `reserve(prompt_upper_bound, max_output)` is the pre-send check of 26.4 and 26.5. Provider
  token counts are only known after the reply, so the check uses an upper bound of the prompt
  (`prompt_upper_bound`) plus the request's maximum output tokens. `TOKEN_CAP` is checked first,
  then `BUDGET_EXHAUSTED`.
- `settle(input_tokens, output_tokens)` adds the provider-reported counts to both totals (26.3).
  If a provider reports more than was reserved, the actual count is still added and
  `TOKEN_ESTIMATE_EXCEEDED` is logged (design Open Item 16).
- `prompt_upper_bound(messages, tools)`: UTF-8 byte length of the serialized messages and tool
  schemas plus 16 per message. A byte-level BPE token covers at least one byte, so this bounds
  the provider's prompt count.
- `CycleRateLimiter` keeps the Clock start times of LLM_Driven_Cycles in the last 60 s and
  answers the earliest time the next one may start (26.10).
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

import structlog
from langchain_core.messages import BaseMessage

__all__ = [
    "MESSAGE_OVERHEAD_TOKENS",
    "RATE_WINDOW_S",
    "CycleRateLimiter",
    "Reservation",
    "ReserveOutcome",
    "TokenBudget",
    "limits_from_settings",
    "prompt_upper_bound",
    "usage_counts",
]

_log = structlog.get_logger(__name__)

MESSAGE_OVERHEAD_TOKENS: Final = 16
RATE_WINDOW_S: Final = 60.0

ReserveOutcome = Literal["OK", "TOKEN_CAP", "BUDGET_EXHAUSTED"]


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _serialize(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)


def prompt_upper_bound(messages: Sequence[BaseMessage], tools: Sequence[Any] = ()) -> int:
    """Upper bound of the prompt tokens of a request: UTF-8 bytes of every serialized message
    (content, tool calls, tool-call ids) and tool schema, plus 16 per message."""
    total = 0
    for msg in messages:
        content = msg.content
        total += _utf8_len(content if isinstance(content, str) else _serialize(content))
        tool_calls = getattr(msg, "tool_calls", None)
        if tool_calls:
            total += _utf8_len(_serialize(list(tool_calls)))
        call_id = getattr(msg, "tool_call_id", None)
        if call_id:
            total += _utf8_len(str(call_id))
        name = getattr(msg, "name", None)
        if name:
            total += _utf8_len(str(name))
        total += MESSAGE_OVERHEAD_TOKENS
    for tool in tools:
        total += _utf8_len(_serialize(tool))
    return total


def usage_counts(reply: Any) -> tuple[int, int] | None:
    """The provider-reported `(input_tokens, output_tokens)` of a reply, or None when the
    reply carries no `usage_metadata`."""
    usage = getattr(reply, "usage_metadata", None)
    if not isinstance(usage, Mapping):
        return None
    try:
        return max(0, int(usage.get("input_tokens", 0))), max(0, int(usage.get("output_tokens", 0)))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Reservation:
    """The bound reserved for one request (prompt upper bound + maximum output)."""

    prompt_upper_bound: int
    max_output: int

    @property
    def total(self) -> int:
        return self.prompt_upper_bound + self.max_output


class TokenBudget:
    """Per-cycle token cap and per-run token budget (26.3-26.5)."""

    def __init__(self, cycle_cap: int, run_budget: int) -> None:
        if cycle_cap < 1:
            raise ValueError("cycle_cap must be a positive integer")
        if run_budget < cycle_cap:
            raise ValueError("run_budget must be at least cycle_cap")
        self.cycle_cap = cycle_cap
        self.run_budget = run_budget
        self.cycle_used = 0
        self.run_used = 0
        self._pending: Reservation | None = None

    @classmethod
    def from_settings(cls, settings: Any) -> TokenBudget:
        return cls(int(settings.CYCLE_TOKEN_CAP), int(settings.RUN_TOKEN_BUDGET))

    def begin_cycle(self) -> None:
        """Start a new reasoning cycle: the cycle total restarts at 0, the run total is kept."""
        self.cycle_used = 0
        self._pending = None

    @property
    def run_exhausted(self) -> bool:
        return self.run_used >= self.run_budget

    def reserve(self, prompt_upper_bound: int, max_output: int) -> ReserveOutcome:
        """Decide whether the next request may be sent. Refusals send nothing and change no
        total. `TOKEN_CAP` is checked before `BUDGET_EXHAUSTED`."""
        need = max(0, prompt_upper_bound) + max(0, max_output)
        if self.cycle_used + need > self.cycle_cap:
            return "TOKEN_CAP"
        if self.run_used + need > self.run_budget:
            return "BUDGET_EXHAUSTED"
        self._pending = Reservation(max(0, prompt_upper_bound), max(0, max_output))
        return "OK"

    def settle(self, input_tokens: int, output_tokens: int) -> None:
        """Add the provider-reported counts of the answered request to both totals (26.3)."""
        actual = max(0, int(input_tokens)) + max(0, int(output_tokens))
        reserved = self._pending
        self._pending = None
        if reserved is not None and actual > reserved.total:
            _log.warning(
                "TOKEN_ESTIMATE_EXCEEDED",
                reserved=reserved.total,
                reported=actual,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        self.cycle_used += actual
        self.run_used += actual
        _log.info("llm_tokens_settled", cycle_used=self.cycle_used, run_used=self.run_used, added=actual)

    def settle_unreported(self) -> None:
        """A reply arrived with no `usage_metadata`: add the reservation so the limits stay
        conservative."""
        reserved = self._pending
        if reserved is None:
            return
        _log.warning("llm_usage_missing", charged=reserved.total)
        self.settle(reserved.prompt_upper_bound, reserved.max_output)

    def release(self) -> None:
        """The request was not answered (error, timeout, cancel): nothing is added."""
        self._pending = None


class CycleRateLimiter:
    """At most `limit` LLM_Driven_Cycle starts in any 60 s window on the Clock (26.10).

    A start at time `t` counts against every later time `u` with `u - t < 60`."""

    def __init__(self, limit: int, window_s: float = RATE_WINDOW_S) -> None:
        if limit < 1:
            raise ValueError("limit must be a positive integer")
        self.limit = limit
        self.window_s = window_s
        self.starts: deque[float] = deque()

    def _prune(self, now: float) -> None:
        while self.starts and now - self.starts[0] >= self.window_s:
            self.starts.popleft()

    def earliest_start(self, now: float) -> float:
        """The earliest time at or after `now` at which one more start keeps the count within
        the limit."""
        self._prune(now)
        if len(self.starts) < self.limit:
            return now
        return max(now, self.starts[-self.limit] + self.window_s)

    def record_start(self, now: float) -> None:
        self._prune(now)
        self.starts.append(now)

    def count_in_window(self, now: float) -> int:
        self._prune(now)
        return len(self.starts)


def limits_from_settings(settings: Any) -> tuple[TokenBudget, CycleRateLimiter]:
    """The run's `TokenBudget` and `CycleRateLimiter` from `BoneyardSettings` (26.1)."""
    return TokenBudget.from_settings(settings), CycleRateLimiter(int(settings.CYCLE_RATE_LIMIT))
